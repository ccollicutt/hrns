"""Starting the coding agent in git worktrees and reading its turns as the backend's events."""

import asyncio
import contextlib
import json
import os
import shlex
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from . import clock
from .backends import Event, Note, Parser, Tokens

Path_ = str | Path

PACKAGE_PARENT = str(Path(__file__).resolve().parent.parent)


def git(repo: Path_, *args: str, check: bool = True) -> str:
    result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if check and result.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout.strip()


def state_dir(repo: Path_) -> Path:
    return Path(repo) / ".hrns"


def checker_instructions(repo: Path_) -> str:
    path = state_dir(repo) / "checker.md"
    try:
        text = path.read_text().strip()
    except OSError:
        return ""
    return f"\n\nProject acceptance check instructions:\n\n{text}" if text else ""


def exclude_from_git(repo: Path_, *extra: str) -> None:
    common = Path(git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    exclude = common / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    existing = exclude.read_text() if exclude.exists() else ""
    wanted = [line for line in (".hrns/", *extra) if line not in existing.splitlines()]
    if wanted:
        exclude.write_text(
            existing + ("" if existing.endswith("\n") or not existing else "\n") + "\n".join(wanted) + "\n"
        )


def wrapper(folder: Path_) -> Path:
    """A `hrns` command for agents' shells and hooks."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "hrns"
    path.write_text(
        "#!/bin/sh\n"
        f"PYTHONPATH={shlex.quote(PACKAGE_PARENT)}${{PYTHONPATH:+:$PYTHONPATH}} "
        f'exec {shlex.quote(sys.executable)} -m hrns "$@"\n'
    )
    path.chmod(0o755)
    return path


def create_worktree(repo: Path_, name: str, base: str) -> tuple[Path, str]:
    path = state_dir(repo) / "worktrees" / name
    branch = f"hrns/{name}"
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        git(repo, "worktree", "add", "-b", branch, str(path), base)
    return path, branch


def agent_env(
    bin_dir: Path_,
    socket: Path_,
    token: str,
    notes_db: Path_,
    role: str,
    hidden: Iterable[str] = (),
    env_drop: Iterable[str] = (),
) -> dict[str, str]:
    """The agent's environment: the server's socket, its token and its project's notes database, nothing hidden."""
    drop = ("HRNS_HOME", "HRNS_DB", "HRNS_AGENT", "HRNS_CHECKS", "HRNS_SCORER", "HRNS_CONFIG", *env_drop)
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in drop and not any(secret and secret in value for secret in hidden)
    }
    env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', os.defpath)}"
    env["HRNS_SOCKET"] = str(socket)
    env["HRNS_AGENT"] = token
    env["HRNS_DB"] = str(notes_db)
    env["HRNS_ROLE"] = role
    return env


class Turn:
    """One run of the CLI for an agent, read to the end."""

    def __init__(self) -> None:
        self.session_id: str | None = None
        self.model: str | None = None  # the model that ran, once the agent reports it
        self.pid: int | None = None
        self.tool_calls = 0
        self.tokens = Tokens(input=0, output=0, cache_read=0, cache_write=0)
        self.cost = 0.0  # what the agent priced the turn at, when it reports a price
        self.skills: list[str] = []
        self.result_usage: Tokens | None = None
        self.result_text: str | None = None
        self.is_error = False
        self.texts: list[str] = []
        self.other_lines: list[str] = []
        self.stderr: list[str] = []
        self.exit_code: int | None = None
        self.started = clock.now()
        self.ended = self.started  # set again when the turn ends
        self.last_output: float | None = None  # when the last line arrived: when the agent stopped, before it exited
        self.last_line: str | None = None

    def messages(self) -> list[str]:
        """The last things the agent printed: its result, its last words, other lines and its stderr."""
        return [self.result_text or "", *self.texts[-3:], *self.other_lines[-20:], *self.stderr[-20:]]

    def final_message(self) -> str:
        if self.result_text:
            return self.result_text.strip()
        return self.texts[-1].strip() if self.texts else ""

    def feed(self, events: list[Event]) -> None:
        self.last_output = clock.now()
        for event in events:
            if event["kind"] == "session":
                self.session_id = self.session_id or event["id"]
            elif event["kind"] == "tool":
                self.tool_calls += 1
                self.last_line = f"[{event['name']}]"
            elif event["kind"] == "skill":
                self.skills.append(event["name"])
            elif event["kind"] == "model":
                self.model = event["name"]
            elif event["kind"] == "text":
                self.texts.append(event["text"])
                self.last_line = event["text"].strip().splitlines()[-1]
            elif event["kind"] == "usage":
                self.tokens["input"] += event["input"] or 0
                self.tokens["output"] += event["output"] or 0
                self.tokens["cache_read"] += event["cache_read"] or 0
                self.tokens["cache_write"] += event["cache_write"] or 0
                self.cost += event.get("cost") or 0.0
            elif event["kind"] == "result":
                self.result_text = event["text"]
                self.is_error = event["is_error"]
                self.result_usage = event.get("usage")
                if self.result_text.strip():
                    self.last_line = self.result_text.strip().splitlines()[-1]
            else:
                self.other_lines.append(event["line"])
                self.last_line = event["line"]

    def finish(self, code: int) -> None:
        self.exit_code = code
        self.ended = clock.now()
        if self.result_usage:
            self.tokens = self.result_usage.copy()

    def no_result(self, program: str) -> None:
        """An agent that must print a result exited without one: the turn failed, its stderr saying why."""
        if self.result_text is not None:
            return
        said = [line.strip() for line in self.stderr if line.strip()]
        self.is_error = True
        self.result_text = said[-1] if said else f"{program} exited with code {self.exit_code} and no result"


async def run_turn(
    args: list[str],
    cwd: Path_,
    env: dict[str, str],
    log_path: Path,
    on_update: Callable[..., None],
    parser: Callable[[Note], Parser],
    log_every_line: bool = True,
) -> Turn:
    """Start the CLI and read its stream until it exits. on_update(turn) is called as events arrive. parser(note)
    gives the turn's own parser; note(data) writes a line of Hrns's own to the log. Without log_every_line, only
    the lines that give events are logged."""
    turn = Turn()
    process = await asyncio.create_subprocess_exec(
        *args,
        cwd=str(cwd),
        env=env,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
        limit=1 << 24,
    )
    turn.pid = process.pid
    on_update(turn, started=True)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "a") as log:
        stdout, stderr = process.stdout, process.stderr
        if stdout is None or stderr is None:
            raise RuntimeError("the agent's output is not piped")

        def note(data: dict[str, Any]) -> None:
            log.write(json.dumps(data) + "\n")
            log.flush()

        parse = parser(note)

        async def read_stdout() -> None:
            while True:
                raw = await stdout.readline()
                if not raw:
                    break
                line = raw.decode(errors="replace").rstrip("\n")
                if log_every_line:
                    log.write(line + "\n")
                    log.flush()
                events = parse(line)
                if events and not log_every_line:
                    log.write(line + "\n")
                    log.flush()
                turn.feed(events)
                on_update(turn)

        async def read_stderr() -> None:
            while True:
                raw = await stderr.readline()
                if not raw:
                    break
                line = raw.decode(errors="replace").rstrip("\n")
                log.write(json.dumps({"type": "hrns_stderr", "line": line}) + "\n")
                turn.stderr.append(line)

        try:
            await asyncio.gather(read_stdout(), read_stderr())
            code = await process.wait()
        except asyncio.CancelledError:
            interrupt(process.pid)
            try:
                await asyncio.wait_for(process.wait(), 10)
            except (TimeoutError, asyncio.CancelledError):
                kill(process.pid)
            raise
    turn.finish(code)
    return turn


def interrupt(pid: int) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
        os.killpg(pid, signal.SIGINT)


def kill(pid: int) -> None:
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(pid, sig)
        except (ProcessLookupError, PermissionError, OSError):
            return
        time.sleep(0.2)


def alive(pid: int) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        with open(f"/proc/{pid}/stat") as stat:
            return stat.read().split(")")[-1].split()[0] != "Z"
    except OSError:
        return True
