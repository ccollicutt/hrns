"""hrnsd: the per-user server that owns every project, PRD queue and agent on one subscription account."""

import asyncio
import contextlib
import json
import os
import shlex
import signal
import sqlite3
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .. import (
    backends,
    clock,
    pacing,
    store,
    usage,
)
from .. import config as configm
from ..agents import alive, exclude_from_git, kill, state_dir, wrapper
from ..backends import Backend
from ..config import ConfigError, ProjectSettings
from ..limits import (
    Hold,
    duration,
    worked,
)
from ..protocol import Message, Request
from ..store import AgentRow, PrdRow, ProjectRow
from . import allowance, checks, owner, runs
from .dispatch import dispatch
from .support import (
    AGENT_OPS,
    RESUMES,
    USAGE_HOLDS,
    PrdSettings,
    Refused,
    Subscriber,
    fit,
    names,
    started_at,
)


class Server:
    def __init__(self) -> None:
        self.home = store.data_dir()
        self.home.mkdir(parents=True, exist_ok=True)
        self.db = store.connect(self.home / "hrns.db")
        self.socket = store.socket_path()
        self.bin = wrapper(self.home / "bin").parent
        self.tasks: dict[int, asyncio.Task[None]] = {}
        self.subscribers: list[Subscriber] = []
        self.task_backend: dict[int, str] = {}  # the backend of each running agent's turn
        self.checks = checks.Checks(self)
        self.runs = runs.Runs(self)
        self.allowance = allowance.Allowance(self)
        self.stopping = False
        self.wake: asyncio.Event | None = None
        self.done: asyncio.Event | None = None

    # ----- small helpers -----

    def q(self, sql: str, params: Sequence[object] = ()) -> list[Any]:
        return self.db.execute(sql, params).fetchall()

    def one(self, sql: str, params: Sequence[object] = ()) -> Any:
        return self.db.execute(sql, params).fetchone()

    def running_prds(self) -> list[PrdRow]:
        return self.q("SELECT * FROM prds WHERE state='running' ORDER BY id")

    def find_prd(self, prd_id: int) -> PrdRow | None:
        return self.one("SELECT * FROM prds WHERE id=?", (prd_id,))

    def prd(self, prd_id: int) -> PrdRow:
        """A PRD known to exist."""
        return self.one("SELECT * FROM prds WHERE id=?", (prd_id,))

    def project(self, project_id: int) -> ProjectRow:
        return self.one("SELECT * FROM projects WHERE id=?", (project_id,))

    def project_named(self, name: str) -> ProjectRow:
        """A project by its name or by any prefix that only it has; an exact match always wins."""
        project = self.one("SELECT * FROM projects WHERE name=? AND removed=0", (name,))
        if project is not None:
            return project
        projects = self.q("SELECT * FROM projects WHERE removed=0 ORDER BY id")
        matches = [row for row in projects if row["name"].startswith(name)]
        if len(matches) == 1:
            return matches[0]
        if matches:
            raise Refused(
                f"`{name}` matches {len(matches)} projects: {names([fit(row['name'], 30) for row in matches])}"
            )
        known = names([row["name"] for row in projects]) or "none yet; add one with `hrns project add`"
        raise Refused(f"no project named {name}; projects: {known}")

    def find_agent(self, agent_id: int) -> AgentRow | None:
        return self.one("SELECT * FROM agents WHERE id=?", (agent_id,))

    def agent(self, agent_id: int) -> AgentRow:
        """An agent known to exist."""
        return self.one("SELECT * FROM agents WHERE id=?", (agent_id,))

    def set_agent(self, agent_id: int, **fields: object) -> None:
        store.update(self.db, "agents", agent_id, fields)

    def resume(self, agent_id: int, reason: str, **values: object) -> None:
        """Set the prompt that resumes an agent, with the reason it was waiting (PRD-07 section 1)."""
        self.set_agent(agent_id, pending_prompt=RESUMES[reason].format(**values), pending_reason=reason)

    def resume_prompt(self, agent: AgentRow) -> tuple[str, str | None]:
        """The prompt for this launch and its reason. A usage or pacing hold since the last turn names its length."""
        prompt, reason = agent["pending_prompt"] or RESUMES["no_done"], agent["pending_reason"]
        if not agent["session_id"] or reason not in ("no_done", "usage_hold", "error"):
            return prompt, reason
        last = self.one("SELECT max(ended_at) e FROM turns WHERE agent=?", (agent["id"],))["e"] or 0
        hold = self.one(
            f"""SELECT * FROM holds WHERE ended_at>? AND backend=?
            AND reason IN ('pace',{",".join("?" * len(USAGE_HOLDS))})
            ORDER BY ended_at DESC LIMIT 1""",  # noqa: S608  # only ? placeholders are interpolated
            (last, self.backend_for(self.prd(agent["prd"])).name, *USAGE_HOLDS),
        )
        if hold:
            reason = "pace_hold" if hold["reason"] == "pace" else "usage_hold"
            seconds = hold["ended_at"] - max(hold["started_at"], last)
        elif reason == "usage_hold":
            seconds = clock.now() - last
        else:
            return prompt, reason
        return RESUMES[reason].format(duration=duration(seconds)), reason

    def set_prd(self, prd_id: int, **fields: object) -> None:
        store.update(self.db, "prds", prd_id, fields)

    def settings(self, prd: PrdRow) -> PrdSettings:
        return json.loads(prd["settings"] or "{}")

    def project_settings(self, project: ProjectRow) -> ProjectSettings:
        """The project's settings in force now: its table in the file, or a bench project's own."""
        overrides = json.loads(project["overrides"]) if project["bench"] and project["overrides"] else None
        return configm.project(project["name"], overrides)

    # ----- the configuration file -----

    def load_config(self) -> None:
        """At start: write the file from the database the first time, then read it. Raises ConfigError."""
        file = configm.path()
        if not file.exists():
            account, projects = store.old_settings(self.db)
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(configm.first_text({**configm.BUILTIN["account"], **account}, projects))
        data = configm.load(file)
        store.drop_settings(self.db)
        self.apply_config(data)

    def apply_config(self, data: dict[str, Any]) -> None:
        """Make the projects match the file's tables, or raise ConfigError and change nothing."""
        names = set(data.get("projects") or {})
        rows = {row["name"]: row for row in self.q("SELECT * FROM projects WHERE removed=0 AND bench=0")}
        bench = {row["name"] for row in self.q("SELECT name FROM projects WHERE removed=0 AND bench=1")}
        for name in sorted(names & bench):
            raise ConfigError(f"[projects.{name}]: a bench project named {name} is running")
        for name in sorted(rows.keys() - names):
            running = self.one("SELECT id FROM prds WHERE project=? AND state='running'", (rows[name]["id"],))
            if running:
                raise ConfigError(
                    f"cannot remove project {name}: PRD {running['id']} is running. "
                    f"Stop it with `hrns prd stop {running['id']}`, or keep its table."
                )
        for name in rows.keys() - names:
            self.db.execute("UPDATE projects SET removed=1 WHERE id=?", (rows[name]["id"],))
        for name in sorted(names):
            repo = configm.resolve(data, name)["repo"][0]
            if name in rows:
                self.db.execute("UPDATE projects SET repo=? WHERE id=?", (repo, rows[name]["id"]))
            else:
                self.db.execute("INSERT INTO projects(name,repo,created_at) VALUES(?,?,?)", (name, repo, clock.now()))
                exclude_from_git(repo)
                self.notes_db({"repo": repo})
        configm.CURRENT = data
        self.poke()

    def reload_config(self) -> list[str]:
        data = configm.load()
        projects = self.q("SELECT * FROM projects WHERE removed=0 AND bench=0")
        previous = {project["id"]: self.project_settings(project) for project in projects}
        weekly_caps = {name: pacing.caps(name)[1] for name in backends.BACKENDS}
        self.apply_config(data)
        return self.requeue_allowance_failures(previous, weekly_caps)

    def requeue_allowance_failures(
        self, previous: dict[int, ProjectSettings], weekly_caps: dict[str, float]
    ) -> list[str]:
        messages: list[str] = []
        now = clock.now()
        for project in self.q("SELECT * FROM projects WHERE removed=0 AND bench=0"):
            current = self.project_settings(project)
            backend = backends.get(current["agent"])
            old = previous.get(project["id"])
            cap = pacing.caps(backend.name)[1]
            raised_cap = cap > weekly_caps.get(backend.name, cap)
            candidates = self.q(
                """SELECT * FROM prds AS p WHERE project=? AND outcome='out of allowance'
                AND NOT EXISTS (SELECT 1 FROM prds AS newer WHERE newer.project=p.project AND newer.id>p.id
                    AND (newer.title=p.title OR newer.retry_of=p.id))
                ORDER BY position DESC, id DESC""",
                (project["id"],),
            )
            hold = owner.live_hold(self, backend) if candidates else None
            for prd in candidates:
                changed_backend = backend.name != self.backend_for(prd).name
                hours = prd["hours"] if prd["hours"] is not None else current["hours"]
                ran_for = self.settings(prd)["hours"]
                longer = ran_for is not None and (hours == "none" or float(hours) > ran_for)
                if not (changed_backend or raised_cap or (old and old["hours"] != current["hours"] and longer)):
                    continue
                if (
                    hold
                    and hold["reason"] == "weekly"
                    and hours != "none"
                    and (hold["until"] is None or hold["until"] > now + 4 * float(hours) * 3600)
                ):
                    continue
                try:
                    result = owner.op_prd_retry(self, {"id": prd["id"]})
                    messages.append(result.get("text") or f"Requeued {owner.label(self, prd)}.")
                except (OSError, Refused) as error:
                    messages.append(f"Could not requeue {owner.label(self, prd)}: {error}")
        return messages

    def reload_signal(self) -> None:
        try:
            messages = self.reload_config()
            print(f"hrnsd: reloaded {configm.path()}", file=sys.stderr, flush=True)
            for message in messages:
                print(f"hrnsd: {message}", file=sys.stderr, flush=True)
        except ConfigError as error:
            print(f"hrnsd: reload rejected, the previous settings stay: {error}", file=sys.stderr, flush=True)

    def backend_for(self, prd: PrdRow) -> Backend:
        return backends.get(self.settings(prd).get("agent") or backends.DEFAULT)

    def in_use(self) -> list[Backend]:
        """The agents whose accounts are read, held and paced: the default agent, and every agent a project or a
        running PRD names."""
        names = [configm.resolve(configm.CURRENT or {}, table={})["agent"][0]]
        names += [self.project_settings(row)["agent"] for row in self.q("SELECT * FROM projects WHERE removed=0")]
        names += [self.settings(prd).get("agent") or backends.DEFAULT for prd in self.running_prds()]
        found: list[Backend] = []
        for name in names:
            backend = backends.BACKENDS.get(name)
            if backend is not None and backend not in found:
                found.append(backend)
        return found

    def metered(self) -> list[Backend]:
        """The accounts in use that have an allowance to read: the only ones read, paced and capped."""
        return [backend for backend in self.in_use() if backend.metered]

    def named(self, backend: Backend, text: str) -> str:
        """A line about one account, named when more than one agent is in use."""
        return f"{backend.name}: {text}" if len(self.in_use()) > 1 else text

    def prd_backend(self, prd_settings: str | None) -> str:
        return json.loads(prd_settings or "{}").get("agent") or backends.DEFAULT

    def notes_db(self, project: Mapping[str, Any]) -> Path:
        """The project's own database for its agents, made on first use and kept across PRDs."""
        path = state_dir(project["repo"]) / "notes.db"
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            notes = sqlite3.connect(str(path))
            notes.execute("PRAGMA journal_mode=WAL")
            notes.close()
        return path

    def poke(self) -> None:
        if self.wake is not None:
            self.wake.set()

    # ----- events and notices -----

    def emit(
        self,
        kind: str,
        text: str,
        prd: int | None = None,
        agent: int | None = None,
        data: dict[str, Any] | None = None,
        key: str | None = None,
    ) -> bool:
        project = None
        if prd is not None:
            project = self.prd(prd)["project"]
        cursor = self.db.execute(
            "INSERT OR IGNORE INTO events(project,prd,agent,kind,data,created_at,key) VALUES(?,?,?,?,?,?,?)",
            (project, prd, agent, kind, json.dumps({**(data or {}), "text": text}), clock.now(), key),
        )
        if cursor.rowcount == 0:
            return False
        name = self.project(project)["name"] if project else None
        message: Message = {
            "time": clock.now(),
            "kind": kind,
            "project": name,
            "prd": prd,
            "agent": agent,
            "text": text,
        }
        if data:
            message["data"] = data
        for subscriber in list(self.subscribers):
            if subscriber["project"] in (None, name) and (subscriber["prd"] in (None, prd)):
                subscriber["queue"].put_nowait(message)
        return True

    def notify(self, key: str, text: str, prd: int | None = None) -> None:
        if not self.emit("notice", text, prd=prd, key=f"notice:{key}"):
            return
        with open(self.home / "notices.log", "a") as log:
            log.write(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {text}\n")
        command_line = configm.account()["notify"]
        if command_line:
            with contextlib.suppress(OSError):
                subprocess.Popen(
                    [*shlex.split(command_line), text],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )

    # ----- the scheduler -----

    def next_wake(self, holds: dict[str, Hold | None]) -> float:
        now = clock.now()
        candidates = self.allowance.read_waits(now)
        for hold in holds.values():
            if hold and hold["until"]:
                candidates.append(hold["until"] - now)
            if hold and hold["reason"] == "signin":
                candidates.append(1.0)
        for prd in self.running_prds():
            hours = self.settings(prd)["hours"]
            if hours is None:
                continue
            candidates.append(started_at(prd) + 4 * hours * 3600 - now)
            if prd["work_since"]:
                candidates.append(hours * 3600 - worked(prd, now))
        return max(0.05, min(candidates)) if candidates else usage.interval()  # nothing due: only a poke wakes it

    async def scheduler(self) -> None:
        wake = self.wake
        if wake is None:
            return  # serve() sets it before it starts the scheduler
        while not self.stopping:
            try:
                await self.tick()
            except Exception as error:  # keep serving; record what went wrong
                print(f"hrnsd: scheduler error: {error!r}", file=sys.stderr, flush=True)
                import traceback

                traceback.print_exc()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(wake.wait(), clock.real(self.next_wake(dict(self.allowance.hold))))
            wake.clear()

    async def tick(self) -> None:
        await self.allowance.maybe_read_at_reset()
        holds = self.allowance.update_holds()
        if not self.stopping:
            self.runs.start_prds()
        await self.runs.enforce_limits(holds)
        if self.stopping:
            return
        await self.runs.launch_ready(holds)

    # ----- start and stop -----

    def recover(self) -> list[PrdRow]:
        """After a stop or crash: set every running agent to resume from its session, and rerun interrupted checks."""
        now = clock.now()
        resumed: list[Any] = []
        for agent in self.q("SELECT * FROM agents WHERE state='running'"):
            if agent["pid"] and alive(agent["pid"]):
                kill(agent["pid"])
            self.set_agent(agent["id"], state="waiting", resumed=1, pid=None)
            if agent["session_id"]:
                self.resume(agent["id"], "restart")
            resumed.append(agent)
        seen = {agent["id"] for agent in resumed}
        for agent in self.q("SELECT * FROM agents WHERE state='waiting' AND resumed=1"):
            if agent["id"] not in seen:
                resumed.append(agent)
        self.db.execute("UPDATE turns SET ended_at=?, exit_kind='interrupted' WHERE ended_at IS NULL", (now,))
        for prd in self.running_prds():
            self.set_prd(prd["id"], work_since=now)
        names: list[str] = []
        for agent in resumed:
            prd = self.prd(agent["prd"])
            if prd["state"] != "running":
                continue
            project = self.project(prd["project"])
            names.append(
                f"{project['name']} PRD {prd['id']} {agent['role']} {agent['id']}"
                + (f" (session {agent['session_id']})" if agent["session_id"] else "")
            )
        checking = [prd for prd in self.running_prds() if prd["phase"] in ("checking", "rechecking fixtures")]
        names += [f"checks of PRD {prd['id']}" for prd in checking]
        if names:
            self.notify(f"restart:{now}", "hrnsd restarted and resumed: " + "; ".join(names))
        return checking

    async def serve(self) -> None:
        loop = asyncio.get_running_loop()
        self.wake = asyncio.Event()
        self.done = asyncio.Event()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, lambda: asyncio.ensure_future(self.shutdown()))
        loop.add_signal_handler(signal.SIGHUP, self.reload_signal)
        self.socket.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(self.socket.parent, 0o700)
        if self.socket.exists():
            try:
                _reader, writer = await asyncio.open_unix_connection(str(self.socket))
                writer.close()
                raise SystemExit(f"hrnsd is already running on {self.socket}")
            except (ConnectionRefusedError, FileNotFoundError):
                self.socket.unlink()
        old = os.umask(0o177)
        try:
            server = await asyncio.start_unix_server(self.handle, path=str(self.socket), limit=1 << 24)
        finally:
            os.umask(old)
        os.chmod(self.socket, 0o600)
        for message in self.requeue_allowance_failures({}, {}):
            print(f"hrnsd: {message}", file=sys.stderr, flush=True)
        checking = self.recover()
        for prd in checking:
            if prd["id"] not in self.checks.check_tasks:
                self.checks.start_checks(prd["id"])
        await self.allowance.read_due()
        poller = asyncio.create_task(self.allowance.poll_usage())
        scheduler = asyncio.create_task(self.scheduler())
        print(f"hrnsd listening on {self.socket}", file=sys.stderr, flush=True)
        await self.done.wait()
        poller.cancel()
        scheduler.cancel()
        server.close()
        with contextlib.suppress(FileNotFoundError):
            self.socket.unlink()

    async def shutdown(self, grace: float | None = None) -> None:
        if self.stopping:
            return
        self.stopping = True
        grace = float(os.environ.get("HRNS_STOP_GRACE", 60)) if grace is None else grace
        deadline = time.time() + grace
        while self.tasks and time.time() < deadline:
            await asyncio.sleep(0.2)
        tasks = list(self.tasks.values()) + list(self.checks.check_tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if self.done is not None:  # serve() sets it; shutdown is only reached from there
            self.done.set()

    # ----- the socket -----

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            try:
                line = await reader.readline()
                if not line:
                    return
                request: Request = json.loads(line)
                op = request.get("op", "")
                args: dict[str, Any] = request.get("args") or {}
                agent: AgentRow | None = None
                token = request.get("agent")
                if token:
                    agent = self.one("SELECT * FROM agents WHERE token=?", (token,))
                    if agent is None:
                        raise Refused("unknown agent token")
                    if op not in AGENT_OPS[agent["role"]]:
                        raise Refused(
                            f"`hrns {op.replace('.', ' ')}` is not available to a {agent['role']} agent. "
                            "Agents can use only their own commands; this one is for the owner."
                        )
                    if self.prd(agent["prd"])["state"] != "running":
                        raise Refused("this agent's PRD has ended")
                if op in ("watch", "prd.wait"):
                    await self.stream(op, args, writer)
                    return
                result = await dispatch(self, op, args, agent)
                reply = {"ok": True, "result": result}
            except Refused as error:
                reply = {"ok": False, "error": str(error)}
            except Exception as error:
                reply = {"ok": False, "error": f"{type(error).__name__}: {error}"}
            try:
                writer.write((json.dumps(reply, default=str) + "\n").encode())
                await writer.drain()
            except (ConnectionError, RuntimeError):
                pass
        finally:
            with contextlib.suppress(RuntimeError):
                writer.close()

    async def stream(self, op: str, args: dict[str, Any], writer: asyncio.StreamWriter) -> None:
        queue: asyncio.Queue[Message] = asyncio.Queue()
        prd_id: Any = args.get("prd")  # from the socket: checked by find_prd
        subscriber: Subscriber = {"queue": queue, "project": args.get("project"), "prd": prd_id}
        project_id = None
        if args.get("project"):
            project = self.project_named(args["project"])
            subscriber["project"] = project["name"]
            project_id = project["id"]
        if op == "watch":
            history = self.q(
                """SELECT e.*, p.name AS project_name FROM events e LEFT JOIN projects p ON p.id=e.project
                WHERE (? IS NULL OR e.project=?) ORDER BY e.id DESC LIMIT 20""",
                (project_id, project_id),
            )
            for row in reversed(history):
                data = json.loads(row["data"])
                message: Message = {
                    "time": row["created_at"],
                    "kind": row["kind"],
                    "project": row["project_name"],
                    "prd": row["prd"],
                    "agent": row["agent"],
                    "text": data.pop("text", ""),
                }
                if data:
                    message["data"] = data
                queue.put_nowait(message)
        if op == "prd.wait":
            prd = self.find_prd(prd_id)
            if prd is None:
                raise Refused(f"no PRD {prd_id}; `hrns prd list` lists them")
            if prd["state"] not in ("queued", "running"):
                writer.write(
                    (
                        json.dumps({"ok": True, "result": {"state": prd["state"], "outcome": prd["outcome"]}}) + "\n"
                    ).encode()
                )
                await writer.drain()
                return
        self.subscribers.append(subscriber)
        try:
            writer.write((json.dumps({"ok": True, "streaming": True}) + "\n").encode())
            await writer.drain()
            while True:
                message = await queue.get()
                if op == "prd.wait":
                    if message["kind"] == "agent_model":
                        writer.write((json.dumps({"event": message}) + "\n").encode())
                        await writer.drain()
                    if message["kind"] == "prd_ended":
                        prd = self.prd(prd_id)
                        writer.write(
                            (
                                json.dumps({"ok": True, "result": {"state": prd["state"], "outcome": prd["outcome"]}})
                                + "\n"
                            ).encode()
                        )
                        await writer.drain()
                        return
                    continue
                writer.write((json.dumps({"event": message}) + "\n").encode())
                await writer.drain()
        except (ConnectionError, asyncio.CancelledError):
            pass
        finally:
            self.subscribers.remove(subscriber)


USAGE = """usage: hrnsd

The Hrns server: owns every project, PRD queue and agent on one subscription account.
It takes no options. Settings live in the configuration file (`hrns config show`);
`hrns server install` runs it as a systemd user service."""


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] in ("-h", "--help"):
        print(USAGE)
        return 0
    server = Server()
    try:
        server.load_config()
    except ConfigError as error:
        print(f"hrnsd: the configuration file is rejected: {error}", file=sys.stderr, flush=True)
        return 1
    try:
        asyncio.run(server.serve())
    except SystemExit as error:
        print(error, file=sys.stderr)
        return 1
    return 0
