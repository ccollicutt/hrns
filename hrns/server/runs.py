"""PRD scheduling and agent turn lifecycle."""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import shutil
from pathlib import Path
from typing import TYPE_CHECKING

from .. import backends, clock, pacing, store
from .. import report as reportm
from ..agents import Turn, agent_env, checker_instructions, exclude_from_git, git, run_turn
from ..backends import Backend, SigninError, UsageError
from ..clock import utc_clock
from ..limits import (
    Hold,
    duration,
    hook_text,
    worked,
)
from ..store import AgentRow, PrdRow, ProjectRow
from . import owner
from .support import (
    ACTIVE_WORKER,
    QUEUE_STATE,
    PrdSettings,
    Seen,
    cut,
    minutes,
    render,
    row_id,
    started_at,
)

if TYPE_CHECKING:
    from .daemon import Server


# ----- launching -----


def initial_prompt(role: str, title: str, text: str, repo: Path) -> str:
    if role == "lead":
        return f'Build the product described in this PRD ("{title}").\n\n{text}'
    readme = next((path for path in (repo / "README.md", repo / "README") if path.is_file()), None)
    return (
        "Write the acceptance checks for this PRD.\n\n"
        + text
        + (f"\n\n---\nThe project's README:\n\n{readme.read_text()}" if readme else "")
        + checker_instructions(repo)
    )


def brief_text(
    role: str, settings: PrdSettings, backend: Backend, *, task: str | None = None, branch: str | None = None
) -> str:
    if role == "lead":
        text = render(
            "lead.md",
            settings.get("briefs"),
            no_limit=settings["hours"] is None,
            main_branch=settings["branch"],
            hours=duration((settings["hours"] or 0) * 3600),
        )
        default = backends.get(backends.DEFAULT).account_name
        return text.replace(f"the {default} allowance", f"the {backend.account_name} allowance")
    if role == "worker":
        return render("worker.md", settings.get("briefs"), task=task, branch=branch, main_branch=settings["branch"])
    timeout = minutes(float(os.environ.get("HRNS_CHECK_TIMEOUT", 600)))
    return render("checker.md", settings.get("briefs"), check_timeout=timeout)


class LaunchCandidate(AgentRow):
    last_launch: float
    prd_settings: str
    phase: str | None


class Runs:
    def __init__(self, server: Server) -> None:
        self.server = server
        self.fast_exits: dict[str, list[str]] = {}  # per agent's account
        self.unknown_holds: dict[str, int] = {}
        self.idle_turns: dict[int, int] = {}

    def queued(self, project_id: int) -> list[PrdRow]:
        return self.server.q(
            "SELECT * FROM prds WHERE project=? AND state='queued' ORDER BY position, id", (project_id,)
        )

    def start_prds(self) -> None:
        for project in self.server.q("SELECT * FROM projects WHERE removed=0 AND paused=0 ORDER BY id"):
            if self.server.one("SELECT 1 FROM prds WHERE project=? AND state='running'", (project["id"],)):
                continue
            queue = self.queued(project["id"])
            if queue:
                self.start_prd(queue[0], project)

    def initial_settings(self, prd: PrdRow, project: ProjectRow) -> PrdSettings:
        current = self.server.project_settings(project)
        hours = prd["hours"] if prd["hours"] is not None else current["hours"]
        return {
            "agent": current["agent"],
            "model": current["model"],
            "effort": current["effort"],
            "worker_model": current["worker_model"],
            "worker_effort": current["worker_effort"],
            "workers": current["workers"],
            "branch": current["branch"],
            "priority": current["priority"],
            "on_failure": current["on_failure"],
            "hours": None if hours == "none" else float(hours),
            "rounds": prd["rounds"] if prd["rounds"] is not None else current["rounds"],
            "briefs": json.loads(project["overrides"] or "{}").get("briefs") if project["bench"] else None,
        }

    def start_prd(self, prd: PrdRow, project: ProjectRow) -> None:
        now = clock.now()
        settings = self.initial_settings(prd, project)
        repo = Path(project["repo"])
        exclude_from_git(repo)
        self.server.notes_db(project)
        start = git(repo, "rev-parse", settings["branch"], check=False)
        writing = prd["checks_source"] == "writer" and not prd["checks"]
        self.server.set_prd(
            prd["id"],
            state="running",
            phase="writing checks" if writing else "building",
            settings=json.dumps(settings),
            started_at=now,
            start_commit=start,
            work_since=None if self.server.allowance.hold.get(settings.get("agent") or backends.DEFAULT) else now,
            worked=0,
        )
        self.server.emit(
            "prd_started",
            f"{owner.label(self.server, prd)} started on {settings['branch']} at {start[:10]}",
            prd=prd["id"],
        )
        if writing:
            folder = self.server.home / "checks" / f"prd-{prd['id']}"
            work = folder / "work"
            if work.exists():
                shutil.rmtree(work)
            work.mkdir(parents=True)
            prompt = initial_prompt("checker", prd["title"], Path(prd["path"]).read_text(), repo)
            self.new_agent(prd["id"], "checker", str(work), None, prompt)
        else:
            self.new_lead(prd["id"])

    def new_agent(
        self,
        prd_id: int,
        role: str,
        worktree: str,
        branch: str | None,
        prompt: str,
        task: str | None = None,
        state: str = "waiting",
    ) -> int:
        """A new agent. The lead and check writer run on the PRD's model; a worker on the project's worker model now."""
        prd = self.server.prd(prd_id)
        settings = self.server.settings(prd)
        if role == "worker":
            current = self.server.project_settings(self.server.project(prd["project"]))
            model, effort = current["worker_model"], current["worker_effort"]
        else:
            model, effort = settings["model"], settings["effort"]
        return row_id(
            self.server.db.execute(
                """INSERT INTO agents(prd,role,token,task,worktree,branch,state,pending_prompt,created_at,
            model,effort,model_requested) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    prd_id,
                    role,
                    secrets.token_hex(16),
                    task,
                    worktree,
                    branch,
                    state,
                    prompt,
                    clock.now(),
                    model,
                    effort,
                    model,
                ),
            )
        )

    def new_lead(self, prd_id: int) -> int:
        prd = self.server.prd(prd_id)
        project = self.server.project(prd["project"])
        text = Path(prd["path"]).read_text()
        prompt = initial_prompt("lead", prd["title"], text, Path(project["repo"]))
        self.server.set_prd(prd_id, phase="building")
        return self.new_agent(prd_id, "lead", project["repo"], self.server.settings(prd)["branch"], prompt)

    async def end_prd(self, prd_id: int, outcome: str, detail: str) -> None:
        prd = self.server.prd(prd_id)
        if prd["state"] != "running":
            return
        pause_project = outcome != "delivered" and self.server.settings(prd).get("on_failure") == "pause"
        if pause_project:
            self.server.db.execute("UPDATE projects SET paused=1 WHERE id=?", (prd["project"],))
        now = clock.now()
        self.server.set_prd(
            prd_id,
            state=QUEUE_STATE.get(outcome, "not delivered"),
            outcome=outcome,
            outcome_detail=detail,
            ended_at=now,
            phase=None,
            worked=worked(prd, now),
            work_since=None,
        )
        agents = self.server.q("SELECT * FROM agents WHERE prd=?", (prd_id,))
        tasks = [self.server.tasks[agent["id"]] for agent in agents if agent["id"] in self.server.tasks]
        if prd_id in self.server.checks.check_tasks:
            tasks.append(self.server.checks.check_tasks.pop(prd_id))
        tasks = [task for task in tasks if task is not asyncio.current_task()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for agent in self.server.q("SELECT * FROM agents WHERE prd=?", (prd_id,)):
            if agent["state"] not in ("finished", "interrupted"):
                self.server.set_agent(agent["id"], state="ended", pid=None)
        self.server.db.execute(
            "UPDATE turns SET ended_at=?, exit_kind='interrupted' WHERE ended_at IS NULL AND agent IN "
            "(SELECT id FROM agents WHERE prd=?)",
            (now, prd_id),
        )
        prd = self.server.prd(prd_id)
        project = self.server.project(prd["project"])
        try:
            reportm.write(self.server.db, prd, project, self.server.home)
        except Exception as error:  # a report failure must not stop the queue
            self.server.emit("report_error", f"report for PRD {prd_id} failed: {error}", prd=prd_id)
        self.server.emit("prd_ended", f"{owner.label(self.server, prd)} ended: {outcome} ({detail})", prd=prd_id)
        self.server.notify(
            f"ended:{prd_id}",
            f"{project['name']}: {owner.label(self.server, prd)} ended: {outcome} ({detail})",
            prd=prd_id,
        )
        if pause_project:
            self.server.notify(
                f"paused:{prd_id}",
                f"{project['name']} is paused after {owner.label(self.server, prd)} ended {outcome}. "
                f"`hrns project resume {project['name']}` continues it.",
                prd=prd_id,
            )
        elif not self.queued(project["id"]):
            self.server.notify(f"empty:{prd_id}", f"{project['name']}: the queue is empty.", prd=prd_id)
        self.idle_turns.pop(prd_id, None)
        self.server.poke()

    async def enforce_limits(self, holds: dict[str, Hold | None]) -> None:
        now = clock.now()
        for prd in self.server.running_prds():
            hold = holds.get(self.server.backend_for(prd).name)
            hours = self.server.settings(prd)["hours"]
            if hours is None:
                continue  # no working-time or wall-clock limit: it ends delivered, out of rounds, stuck or stopped
            wall = started_at(prd) + 4 * hours * 3600
            if worked(prd, now) >= hours * 3600:
                await self.end_prd(prd["id"], "out of time", f"{duration(hours * 3600)} of working time used")
            elif now >= wall:
                await self.end_prd(
                    prd["id"], "out of time", f"the wall-clock limit of {duration(4 * hours * 3600)} passed"
                )
            elif hold and hold["reason"] == "weekly" and (hold["until"] is None or hold["until"] > wall):
                await self.end_prd(
                    prd["id"], "out of allowance", f"the weekly cap holds past the wall-clock limit ({hold['text']})"
                )

    def active_workers(self, prd_id: int) -> list[AgentRow]:
        marks = ",".join("?" * len(ACTIVE_WORKER))
        return self.server.q(
            f"SELECT * FROM agents WHERE prd=? AND role='worker' AND state IN ({marks})",  # noqa: S608  # only ? placeholders
            (prd_id, *ACTIVE_WORKER),
        )

    def candidates(self) -> list[LaunchCandidate]:
        rows = self.server.q("""SELECT a.*, p.last_launch AS last_launch, d.settings AS prd_settings,
            d.phase AS phase FROM agents a JOIN prds d ON d.id=a.prd JOIN projects p ON p.id=d.project
            WHERE d.state='running' AND p.paused=0 AND (a.state IN ('waiting','starting','queued') OR
            (a.role='lead' AND a.state='idle'))""")
        ready: list[LaunchCandidate] = []
        for agent in rows:
            if agent["id"] in self.server.tasks or agent["phase"] in ("checking", "rechecking fixtures"):
                continue
            if agent["phase"] == "repairing fixtures" and agent["role"] != "checker":
                continue
            if agent["role"] == "lead" and agent["state"] == "idle":
                if self.active_workers(agent["prd"]):
                    continue
                self.server.set_agent(agent["id"], state="waiting")
                self.server.resume(agent["id"], "no_done")
            ready.append(agent)
        rank = {"lead": 0, "checker": 0, "worker": 1}
        priority = {agent["prd"]: json.loads(agent["prd_settings"])["priority"] for agent in ready}
        return sorted(
            ready,
            key=lambda a: (
                -priority[a["prd"]],
                a["last_launch"],
                a["prd"],
                rank[a["role"]],
                0 if a["resumed"] else 1,
                a["id"],
            ),
        )

    async def launch_ready(self, holds: dict[str, Hold | None]) -> None:
        """Start waiting agents. Each account has its own hold and its own allowed count of running agents."""
        if self.server.stopping:
            return
        limits: dict[str, int] = {}
        running: dict[str, int] = {}
        for name in self.server.task_backend.values():
            running[name] = running.get(name, 0) + 1
        chosen: list[LaunchCandidate] = []
        workers_running: dict[int, int] = {}
        for agent in self.candidates():
            name = self.server.prd_backend(agent["prd_settings"])
            if holds.get(name):
                continue
            if name not in limits:
                limits[name] = pacing.allowed(self.server.db, name)
            if running.get(name, 0) >= limits[name]:
                continue
            if agent["role"] == "worker":
                allowed = json.loads(agent["prd_settings"])["workers"]
                count = workers_running.get(agent["prd"])
                if count is None:
                    count = len(
                        self.server.q(
                            "SELECT 1 FROM agents WHERE prd=? AND role='worker' AND state='running'", (agent["prd"],)
                        )
                    )
                if count >= allowed:
                    continue
                workers_running[agent["prd"]] = count + 1
            running[name] = running.get(name, 0) + 1
            chosen.append(agent)
        if not chosen:
            return
        held: set[str] = set()
        for name in {self.server.prd_backend(agent["prd_settings"]) for agent in chosen}:
            backend = backends.get(name)
            if backend.metered and self.server.allowance.read_is_due(backend):
                await self.server.allowance.read_usage(backend)
                if self.server.allowance.update_hold(backend):
                    held.add(name)
        for agent in chosen:
            if self.server.prd_backend(agent["prd_settings"]) not in held:
                await self.launch(self.server.agent(agent["id"]))

    async def launch(self, agent: AgentRow) -> None:
        prd = self.server.prd(agent["prd"])
        project = self.server.project(prd["project"])
        settings = self.server.settings(prd)
        backend = self.server.backend_for(prd)
        if agent["role"] != "checker":
            backend.install_hooks(agent["worktree"], self.server.bin / "hrns")
        prompt, reason = self.server.resume_prompt(agent)
        if not backend.hooks and agent["role"] != "checker":
            # No hooks reach this agent mid-turn: what the hook would have said heads the next prompt instead.
            news = hook_text(self.server.db, agent, prd, backend)
            prompt = f"{news}\n\n{prompt}" if news else prompt
        # The model asked for, or None: then the agent runs its own default and reports which.
        model = agent["model_requested"]
        effort = agent["effort"] or settings["effort"]
        folder = self.server.home / "briefs"
        folder.mkdir(parents=True, exist_ok=True)
        brief = folder / f"agent-{agent['id']}.md"
        brief.write_text(brief_text(agent["role"], settings, backend, task=agent["task"], branch=agent["branch"]))
        args = backend.command(model, effort, brief, prompt, agent["session_id"])
        hidden = [str(self.server.home / "checks")] + ([prd["checks"]] if prd["checks"] else [])
        env = agent_env(
            self.server.bin,
            self.server.socket,
            agent["token"],
            self.server.notes_db(project),
            agent["role"],
            hidden,
            backend.env_drop,
        )
        env.update(backend.environment())
        now = clock.now()
        self.server.set_agent(
            agent["id"],
            state="running",
            started_at=agent["started_at"] or now,
            ended_at=None,
            resumed=0,
            pending_reason=None,
        )
        self.server.db.execute("UPDATE projects SET last_launch=? WHERE id=?", (now, project["id"]))
        turn_id = row_id(
            self.server.db.execute(
                """INSERT INTO turns(agent,started_at,prompt,backend,model,effort,reason,model_requested)
            VALUES(?,?,?,?,?,?,?,?)""",
                (
                    agent["id"],
                    now,
                    prompt[:2000],
                    backend.name,
                    model,
                    effort,
                    reason if agent["session_id"] else None,
                    model,
                ),
            )
        )
        verb = "resumed" if agent["session_id"] else "started"
        self.server.emit(
            f"agent_{verb}",
            f"{agent['role']} {agent['id']} {verb} on {agent['model'] or 'default'}"
            + (f" (session {agent['session_id']})" if agent["session_id"] else ""),
            prd=prd["id"],
            agent=agent["id"],
        )
        self.server.task_backend[agent["id"]] = backend.name
        self.server.tasks[agent["id"]] = asyncio.create_task(self.agent_turn(agent["id"], args, env, turn_id, backend))

    def head(self, prd: PrdRow) -> str:
        project = self.server.project(prd["project"])
        return git(project["repo"], "rev-parse", self.server.settings(prd)["branch"], check=False)

    async def agent_turn(
        self, agent_id: int, args: list[str], env: dict[str, str], turn_id: int, backend: Backend
    ) -> None:
        agent = self.server.agent(agent_id)
        prd = self.server.prd(agent["prd"])
        before = self.head(prd)
        seen: Seen = {"line": None, "session": None, "skills": 0, "model": None}

        def update(turn: Turn, started: bool = False) -> None:
            for name in turn.skills[seen["skills"] :]:
                self.server.db.execute(
                    "INSERT INTO skill_uses(agent,skill,at,turn) VALUES(?,?,?,?)",
                    (agent_id, name, clock.now(), turn_id),
                )
                self.server.emit(
                    "skill", f"{agent['role']} {agent_id} loaded the skill {name}", prd=prd["id"], agent=agent_id
                )
            seen["skills"] = len(turn.skills)
            if started:
                self.server.set_agent(agent_id, pid=turn.pid)
            if turn.session_id and not seen["session"]:
                seen["session"] = turn.session_id
                if agent["session_id"] != turn.session_id:
                    self.server.set_agent(agent_id, session_id=turn.session_id)
            if turn.last_line and turn.last_line != seen["line"]:
                seen["line"] = turn.last_line
                self.server.set_agent(agent_id, last_line=turn.last_line[:500])
            if turn.model and not seen["model"]:
                seen["model"] = turn.model
                self.record_model(agent_id, turn_id, turn.model)

        log = self.server.home / "logs" / f"agent-{agent_id}.jsonl"
        try:
            turn = await run_turn(
                args, agent["worktree"], env, log, update, backend.turn_parser, backend.log_every_line
            )
            if backend.needs_result:
                turn.no_result(backend.name)
        except asyncio.CancelledError:
            now = clock.now()
            self.server.db.execute("UPDATE turns SET ended_at=?, exit_kind='interrupted' WHERE id=?", (now, turn_id))
            if self.server.stopping:
                self.server.set_agent(agent_id, state="waiting", resumed=1, pid=None)
                if self.server.agent(agent_id)["session_id"]:
                    self.server.resume(agent_id, "restart")
            else:
                self.server.set_agent(agent_id, state="interrupted", pid=None, ended_at=now)
            self.server.tasks.pop(agent_id, None)
            self.server.task_backend.pop(agent_id, None)
            raise
        except OSError as error:
            self.server.db.execute(
                "UPDATE turns SET ended_at=?, exit_kind='error', message=? WHERE id=?",
                (clock.now(), str(error), turn_id),
            )
            self.server.set_agent(agent_id, state="waiting", pid=None)
            self.fast_exit(str(error), backend.name)
            self.server.tasks.pop(agent_id, None)
            self.server.task_backend.pop(agent_id, None)
            self.server.poke()
            return
        self.server.tasks.pop(agent_id, None)
        self.server.task_backend.pop(agent_id, None)
        try:
            await self.after_turn(agent_id, turn, turn_id, before, backend)
        finally:
            self.server.poke()

    def record_model(self, agent_id: int, turn_id: int, model: str) -> None:
        """The model the agent reported for this turn: the turn's and the agent's, and an event when it is new."""
        agent = self.server.agent(agent_id)
        self.server.db.execute("UPDATE turns SET model=? WHERE id=?", (model, turn_id))
        before = self.server.one(
            "SELECT model FROM turns WHERE agent=? AND id<? AND model IS NOT NULL ORDER BY id DESC LIMIT 1",
            (agent_id, turn_id),
        )
        self.server.set_agent(agent_id, model=model)
        if before is None or before["model"] != model:
            requested = agent["model_requested"]
            prd = self.server.prd(agent["prd"])
            self.server.emit(
                "agent_model",
                f"{agent['role']} {agent_id} runs {model}"
                + ("" if requested else f" ({self.server.backend_for(prd).name} default)"),
                prd=prd["id"],
                agent=agent_id,
                data={"role": agent["role"], "model": model, "requested": requested},
            )

    def fast_exit(self, message: str, backend: str) -> None:
        exits = self.fast_exits.setdefault(backend, [])
        exits.append(message)
        if len(exits) < 3:
            return
        wait = self.back_off(backend, exits[-3:], len(exits))
        account = "" if len(self.server.in_use()) == 1 else f" of {backend}"
        self.server.emit(
            "unknown_exits",
            f"three unexplained fast exits{account}; holding {duration(wait)}",
            data={"messages": exits[-3:], "hold_seconds": wait},
        )
        self.fast_exits[backend] = []

    def back_off(self, backend: str, messages: list[str], count: int | None) -> float:
        """Hold an account for a while that doubles each time: after unexplained exits, or (count None) after a
        failed turn whose reading failed too. Returns the wait."""
        base = float(os.environ.get("HRNS_BACKOFF_BASE", 300))
        wait = min(base * 2 ** self.unknown_holds.get(backend, 0), base * 12)
        self.unknown_holds[backend] = self.unknown_holds.get(backend, 0) + 1
        self.server.db.execute(
            """INSERT OR REPLACE INTO account_holds(kind,until,observed_at,evidence,count,backend)
            VALUES(?,?,?,?,?,?)""",
            ("unknown", clock.now() + wait, clock.now(), json.dumps(messages), count, backend),
        )
        return wait

    async def judge_failure(
        self, turn: Turn, backend: Backend, model: str | None
    ) -> tuple[str | None, str | None, float | None]:
        """What a failed turn met, from a fresh reading of its account rather than the agent's words:
        ('limit', evidence, reset), ('signin', evidence, None), ('no reading', why, None) or (None, None, None).
        An account that isn't metered has no reading: the backend's own check of its sign-in for the model that
        ran says whether it's a sign-in. A turn that never started a session reached no account: the agent
        refused what it was given."""
        said = next((line.strip() for line in reversed(turn.messages()) if line and line.strip()), "")
        said = f"; the agent said: {cut(' '.join(said.split()), 300, '…')}" if said else ""
        if not backend.metered:
            if not turn.session_id:
                return None, None, None
            evidence = await asyncio.to_thread(backend.failure_check, turn.model or model)
            return ("signin", evidence + said, None) if evidence else (None, None, None)
        readings = await self.server.allowance.read_usage(backend)
        if isinstance(readings, SigninError):
            return "signin", f"the usage reading was refused ({readings}){said}", None
        if isinstance(readings, UsageError):
            return "no reading", str(readings), None
        full = [r for r in readings if r.percent >= 100 or r.reached]
        if not full:
            return None, None, None
        reading = max(full, key=lambda r: r.resets_at or 0)
        evidence = (
            f"{reading.reached or f'{reading.window} {reading.percent:.0f}%'}, resets {utc_clock(reading.resets_at)}"
        )
        return "limit", evidence + said, reading.resets_at

    def refused(self, agent_id: int, turn: Turn, kind: str | None) -> str | None:
        """The agent's message when its first turn failed at once with an error of its own, its account in good
        order: it refused what it was asked to run (a model or an effort it doesn't know). Else None."""
        first = self.server.one("SELECT count(*) n FROM turns WHERE agent=?", (agent_id,))["n"] == 1
        if kind is None and first and turn.tool_calls == 0 and turn.is_error and (turn.result_text or "").strip():
            return " ".join((turn.result_text or "").split())[:1000]
        return None

    async def after_turn(self, agent_id: int, turn: Turn, turn_id: int, before: str, backend: Backend) -> None:
        agent = self.server.agent(agent_id)
        failed = turn.exit_code != 0 or turn.is_error
        judged = await self.judge_failure(turn, backend, agent["model_requested"]) if failed else None
        kind, evidence, reset_at = judged or (None, None, None)
        prd = self.server.prd(agent["prd"])  # after the reading: the PRD may have been stopped meanwhile
        refusal = self.refused(agent_id, turn, kind) if failed else None
        message = turn.final_message()
        resumable = bool(self.server.agent(agent_id)["session_id"])
        if kind == "limit":
            exit_kind = "limit"
            until = reset_at or clock.now() + float(os.environ.get("HRNS_BACKOFF_BASE", 300))
            # Dated at the reading that showed it, so only a later reading can end it.
            self.server.db.execute(
                "INSERT OR REPLACE INTO account_holds(kind,until,observed_at,evidence,backend) VALUES(?,?,?,?,?)",
                (
                    "limit",
                    until,
                    max(clock.now(), store.last_success(self.server.db, backend.name) or 0),
                    evidence,
                    backend.name,
                ),
            )
            self.server.set_agent(agent_id, state="waiting", resumed=1)
            if resumable:
                self.server.resume(agent_id, "usage_hold", duration="")
        elif kind == "signin":
            exit_kind = "signin"
            self.server.db.execute(
                """INSERT OR REPLACE INTO account_holds(kind,until,observed_at,evidence,signature,backend)
                VALUES(?,?,?,?,?,?)""",
                (
                    "signin",
                    None,
                    turn.last_output or turn.ended,
                    evidence,
                    backend.credentials_signature(),
                    backend.name,
                ),
            )
            self.server.set_agent(agent_id, state="waiting", resumed=1)
            if resumable:
                self.server.resume(agent_id, "error", kind="sign-in")
        elif kind == "no reading":
            exit_kind = "unknown"
            text = "\n".join(line for line in turn.messages() if line)[-2000:]
            wait = self.back_off(backend.name, [f"the usage reading failed: {evidence}", text], None)
            self.server.emit(
                "unknown_exits",
                self.server.named(
                    backend, f"a turn failed and the usage reading failed ({evidence}); holding {duration(wait)}"
                ),
                data={"messages": [text], "hold_seconds": wait},
            )
            self.server.set_agent(agent_id, state="waiting")
            if resumable:
                self.server.resume(agent_id, "error", kind="unknown")
        elif refusal:
            exit_kind = "error"
            evidence = refusal
            self.server.set_agent(agent_id, state="waiting")
        elif failed:
            quick = turn.ended - turn.started < 30 and turn.tool_calls == 0
            exit_kind = "unknown" if quick else "error"
            text = "\n".join(line for line in turn.messages() if line)[-2000:]
            if quick:
                self.fast_exit(text or f"exit {turn.exit_code} with no output", backend.name)
            else:
                self.fast_exits[backend.name] = []
            self.server.set_agent(agent_id, state="waiting")
            if resumable:
                self.server.resume(
                    agent_id, "error", kind=exit_kind if exit_kind == "unknown" else f"exit {turn.exit_code}"
                )
        else:
            exit_kind = "normal"
            self.fast_exits[backend.name] = []
        self.server.db.execute(
            """UPDATE turns SET ended_at=?, exit_code=?, exit_kind=?, tokens_in=?, tokens_out=?,
            tokens_cached=?, tokens_cache_write=?, tool_calls=?, message=?, cost=? WHERE id=?""",
            (
                turn.ended,
                turn.exit_code,
                exit_kind,
                turn.tokens["input"],
                turn.tokens["output"],
                turn.tokens["cache_read"],
                turn.tokens["cache_write"],
                turn.tool_calls,
                (evidence or message)[:4000],
                turn.cost or None,
                turn_id,
            ),
        )
        self.server.set_agent(agent_id, pid=None)
        self.server.emit(
            "agent_exited",
            f"{agent['role']} {agent_id} exited: {exit_kind}" + (f" ({evidence})" if evidence else ""),
            prd=prd["id"],
            agent=agent_id,
        )
        if prd["state"] != "running":
            return
        if refusal:
            await self.end_prd(prd["id"], "refused", f"{agent['role']} {agent_id}: {refusal}")
            return
        if agent["role"] == "checker":
            if exit_kind in ("limit", "signin"):
                return
            if prd["phase"] == "repairing fixtures":
                await self.server.checks.finish_fixture_repair(self.server.prd(prd["id"]))
                self.server.set_agent(agent_id, state="finished", final_message=message, ended_at=clock.now())
                return
            failures = self.server.q(
                "SELECT 1 FROM turns WHERE agent=? AND exit_kind IN ('error','unknown')", (agent_id,)
            )
            if exit_kind != "normal" and not self.server.prd(prd["id"])["checks"] and len(failures) < 3:
                return  # it is resumed; after three failed turns the PRD goes on without checks
            self.server.set_agent(agent_id, state="finished", final_message=message, ended_at=clock.now())
            prd = self.server.prd(prd["id"])
            if not prd["checks"]:
                self.server.set_prd(prd["id"], checks_source="none")
                self.server.notify(
                    f"nochecks:{prd['id']}",
                    f"{owner.label(self.server, prd)} runs with no checks: the check writer wrote none.",
                    prd=prd["id"],
                )
            self.new_lead(prd["id"])
            return
        if exit_kind != "normal":
            if exit_kind != "limit" and agent["role"] == "lead":
                await self.server.checks.check_if_claimed(prd["id"])
            return
        if agent["role"] == "worker":
            self.server.set_agent(agent_id, state="finished", final_message=message, ended_at=clock.now())
            self.server.emit(
                "worker_finished",
                f"worker {agent_id} finished: {message[:200]}",
                prd=prd["id"],
                agent=agent_id,
                data={"worker": agent_id, "branch": agent["branch"], "message": message},
            )
            lead = self.server.one("SELECT * FROM agents WHERE prd=? AND role='lead'", (prd["id"],))
            if lead and lead["state"] == "idle":
                self.server.set_agent(lead["id"], state="waiting")
                self.server.resume(
                    lead["id"],
                    "worker_finished",
                    id=agent_id,
                    branch=agent["branch"],
                    summary=cut(
                        (message or "(no final message)").rstrip().removesuffix("."),
                        2000,
                        f"[cut; full text: hrns workers --full {agent_id}]",
                    ),
                )
            return
        if await self.server.checks.check_if_claimed(prd["id"]):
            return
        committed = self.head(prd) != before
        if turn.tool_calls == 0 and not committed and not self.active_workers(prd["id"]):
            self.idle_turns[prd["id"]] = self.idle_turns.get(prd["id"], 0) + 1
            if self.idle_turns[prd["id"]] >= 3:
                await self.end_prd(prd["id"], "stuck", "three turns in a row with no tool call and no commit")
                return
        else:
            self.idle_turns[prd["id"]] = 0
        state = "idle" if self.active_workers(prd["id"]) else "waiting"
        self.server.set_agent(agent_id, state=state)
        self.server.resume(agent_id, "no_done")
