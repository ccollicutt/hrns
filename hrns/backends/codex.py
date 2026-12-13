"""The Codex CLI backend: `codex exec --json`, its events, its hooks, its session files and its app-server's rate
limits."""

import contextlib
import json
import os
import re
import selectors
import shlex
import subprocess
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from ..clock import parse_time
from . import (
    Event,
    ModelEvent,
    Note,
    OtherEvent,
    Parser,
    Reading,
    ResultEvent,
    SessionEvent,
    SigninError,
    SkillEvent,
    TextEvent,
    Tokens,
    ToolEvent,
    UsageError,
    json_object,
    window_names,
)

NOT_TOOLS = ("agent_message", "reasoning", "error", "todo_list", "user_message")
TIMEOUT = 30.0
# An app-server error that says the account isn't signed in, rather than that the read failed.
AUTH = re.compile(r"auth|unauthori[sz]ed|\blog ?in\b|sign ?in|\b401\b|token", re.I)


def codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")


def toml_string(text: str) -> str:
    """Text as a TOML basic string, for `-c key=VALUE`: quotes, backslashes, newlines and control characters escaped."""
    escapes = {'"': '\\"', "\\": "\\\\", "\n": "\\n", "\t": "\\t", "\r": "\\r"}
    out: list[str] = []
    for char in text:
        if char in escapes:
            out.append(escapes[char])
        elif ord(char) < 0x20 or ord(char) == 0x7F:
            out.append(f"\\u{ord(char):04X}")
        else:
            out.append(char)
    return '"' + "".join(out) + '"'


def _tokens(usage: dict[str, Any]) -> Tokens:
    """Codex's turn usage. Its input_tokens include the cached ones; output_tokens include the reasoning tokens."""
    total = usage.get("input_tokens", 0) or 0
    cached = usage.get("cached_input_tokens", 0) or 0
    return Tokens(
        input=max(0, total - cached),
        output=usage.get("output_tokens", 0) or 0,
        cache_read=cached,
        cache_write=usage.get("cache_write_input_tokens", 0) or 0,
    )


def session_file(thread: str, started: float | None = None) -> Path | None:
    """The session file Codex writes for a thread: $CODEX_HOME/sessions/YYYY/MM/DD/rollout-*-THREAD.jsonl. The days
    around the turn's start are looked at first, then every day."""
    root = codex_home() / "sessions"
    when = datetime.fromtimestamp(started or time.time())
    days = [when, when - timedelta(days=1), when + timedelta(days=1), when.astimezone(UTC)]
    for day in days:
        found = sorted((root / day.strftime("%Y/%m/%d")).glob(f"rollout-*-{glob_safe(thread)}.jsonl"))
        if found:
            return found[-1]
    found = sorted(root.glob(f"*/*/*/rollout-*-{glob_safe(thread)}.jsonl"))
    return found[-1] if found else None


def is_item(line: str) -> bool:
    """A line about one of the turn's items: by then Codex has written the thread's session file."""
    try:
        data = json_object(json.loads(line)) or {}
    except ValueError:
        return False
    return str(data.get("type") or "").startswith("item.")


def glob_safe(text: str) -> str:
    return re.sub(r"[\[\]*?]", "_", text)


def session_model(path: Path) -> str | None:
    """The model of the last turn_context line in a session file, or None."""
    model = None
    with open(path, errors="replace") as handle:
        for line in handle:
            if '"turn_context"' not in line:
                continue
            try:
                data = json_object(json.loads(line)) or {}
            except ValueError:
                continue
            if data.get("type") != "turn_context":
                continue
            payload = json_object(data.get("payload")) or data
            if isinstance(payload.get("model"), str) and payload["model"]:
                model = payload["model"]
    return model


class Codex:
    name: str = "codex"
    account_name: str = "Codex"
    login_hint: str = "Sign in again with `codex login`."
    # Set by Codex for the commands it runs; an agent started under them would think it ran inside Codex.
    env_drop: tuple[str, ...] = (
        "CODEX_CI",
        "CODEX_SESSION_ID",
        "CODEX_THREAD_ID",
        "CODEX_TOOL_CALL_ID",
        "CODEX_SANDBOX",
        "CODEX_SANDBOX_NETWORK_DISABLED",
    )
    skills_dir: str = ".agents/skills"
    instructions: tuple[str, ...] = ("AGENTS.override.md", "AGENTS.md")
    family: str = "gpt-"
    hooks: bool = True
    session_window: bool = False
    metered: bool = True
    needs_result: bool = False
    log_every_line: bool = True

    def __init__(self) -> None:
        self.hook_command: str | None = None

    @property
    def executable(self) -> str:
        return os.environ.get("HRNS_CODEX", "codex")

    def hook_args(self) -> list[str]:
        """Hrns's hooks for this run only, as config overrides: nothing is written to the user's hooks.json or the
        worktree. Codex runs hooks it hasn't been asked to trust only with --dangerously-bypass-hook-trust."""
        if not self.hook_command:
            return []
        command = toml_string(f"{shlex.quote(self.hook_command)} limits --hook")
        handler = f'{{type="command",command={command}}}'
        return [
            "--dangerously-bypass-hook-trust",
            "-c",
            f"hooks.UserPromptSubmit=[{{hooks=[{handler}]}}]",
            "-c",
            f'hooks.PostToolUse=[{{matcher="*",hooks=[{handler}]}}]',
        ]

    def command(
        self, model: str | None, effort: str, brief: Path, prompt: str, session: str | None = None
    ) -> list[str]:
        args = [self.executable, "exec", *(["resume"] if session else [])]
        args += [
            "--json",
            "--dangerously-bypass-approvals-and-sandbox",
            "--skip-git-repo-check",
            *(["-m", model] if model else []),
            "-c",
            f"model_reasoning_effort={effort}",
            "-c",
            f"developer_instructions={toml_string(Path(brief).read_text())}",
            *self.hook_args(),
            "--",
        ]
        return args + ([session] if session else []) + [prompt]

    def parse(self, line: str) -> list[Event]:
        try:
            data = json_object(json.loads(line))
        except ValueError:
            data = None
        if data is None:
            return [OtherEvent(kind="other", line=line.strip())] if line.strip() else []
        kind = data.get("type")
        if kind == "thread.started" and data.get("thread_id"):
            return [SessionEvent(kind="session", id=str(data["thread_id"]))]
        if kind == "item.completed":
            item = json_object(data.get("item")) or {}
            item_type = str(item.get("type") or "")
            if item_type == "agent_message":
                text = str(item.get("text") or "")
                return [TextEvent(kind="text", text=text)] if text.strip() else []
            if item_type == "error":
                return [OtherEvent(kind="other", line=str(item.get("message") or ""))]
            if item_type == "command_execution":
                events: list[Event] = [ToolEvent(kind="tool", name="shell")]
                pattern = r"(?:^|[\s'\"/=])" + re.escape(self.skills_dir) + r"/([^/\s'\"]+)/SKILL\.md"
                events += [
                    SkillEvent(kind="skill", name=name) for name in re.findall(pattern, str(item.get("command")))
                ]
                return events
            if item_type and item_type not in NOT_TOOLS:
                return [ToolEvent(kind="tool", name=item_type)]
            return []
        if kind == "turn.completed":
            usage = json_object(data.get("usage"))
            return [ResultEvent(kind="result", text="", is_error=False, usage=_tokens(usage) if usage else None)]
        if kind == "turn.failed":
            error = json_object(data.get("error")) or {}
            message = str(error.get("message") or "the turn failed")
            return [ResultEvent(kind="result", text=message, is_error=True, usage=None)]
        if kind == "error":
            return [OtherEvent(kind="other", line=str(data.get("message") or line.strip()))]
        return []

    def turn_parser(self, note: Note) -> Parser:
        """parse, and once per turn the model: `codex exec --json` prints none, so after the first item it is read
        from the turn_context line of the thread's session file. A miss is noted in the agent's log."""
        state: dict[str, Any] = {"thread": None, "looked": False, "started": time.time()}

        def parse(line: str) -> list[Event]:
            events = self.parse(line)
            for found in events:
                if found["kind"] == "session":
                    state["thread"] = found["id"]
            if state["looked"] or not state["thread"] or not is_item(line):
                return events
            state["looked"] = True
            try:
                path = session_file(state["thread"], state["started"])
                model = session_model(path) if path else None
                why = (
                    f"no turn_context line with a model in {path}"
                    if path
                    else f"no session file for thread {state['thread']} under {codex_home() / 'sessions'}"
                )
            except OSError as error:
                model, why = None, f"cannot read the session file: {error.strerror or error}"
            if model:
                note({"type": "hrns_model", "model": model})
                return [*events, ModelEvent(kind="model", name=model)]
            note({"type": "hrns_note", "line": f"the model that ran is unknown: {why}"})
            return events

        return parse

    def install_hooks(self, worktree: str | Path, hook_command: str | Path) -> None:
        """Codex reads hooks from config overrides on its command line, so the command carries them (hook_args)."""
        self.hook_command = str(hook_command)

    def renew_signin(self) -> None:
        """Codex refreshes its own token; Hrns never writes its auth file."""

    def environment(self) -> dict[str, str]:
        return {}

    def failure_check(self, model: str | None) -> str | None:
        """Never asked: a failed turn is judged by a reading of the account."""
        return None

    def credentials_signature(self) -> str:
        try:
            stat = (codex_home() / "auth.json").stat()
        except OSError:
            return "missing"
        return f"{stat.st_mtime_ns}:{stat.st_size}"

    def _rate_limits(self) -> dict[str, Any]:  # noqa: C901  # one JSON-RPC exchange, read as it arrives
        """Ask `codex app-server` for the account's rate limits: initialize, then account/rateLimits/read."""
        try:
            process = subprocess.Popen(
                [self.executable, "app-server"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as error:
            raise UsageError(f"cannot start {self.executable} app-server: {error.strerror or error}") from error
        stdin, stdout = process.stdin, process.stdout
        if stdin is None or stdout is None:
            raise UsageError("the app-server's input and output are not piped")
        deadline = time.monotonic() + TIMEOUT
        selector = selectors.DefaultSelector()
        selector.register(stdout, selectors.EVENT_READ)
        buffer = b""
        signed_in: list[object] = []  # the authMode of each account/updated notice: None when signed out

        def send(message: dict[str, Any]) -> None:
            stdin.write((json.dumps(message) + "\n").encode())
            stdin.flush()

        def reply(wanted: int) -> dict[str, Any]:
            nonlocal buffer
            while True:
                while b"\n" in buffer:
                    line, buffer = buffer.split(b"\n", 1)
                    try:
                        message = json_object(json.loads(line))
                    except ValueError:
                        continue
                    if message is not None and message.get("id") == wanted:
                        return message
                    if message is not None and message.get("method") == "account/updated":
                        signed_in.append((json_object(message.get("params")) or {}).get("authMode"))
                left = deadline - time.monotonic()
                if left <= 0:
                    raise UsageError(f"no reply from the app-server in {TIMEOUT:.0f}s")
                if not selector.select(left):
                    continue
                chunk = os.read(stdout.fileno(), 65536)
                if not chunk:
                    raise UsageError(f"the app-server exited (code {process.poll()})")
                buffer += chunk

        try:
            send(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"clientInfo": {"name": "hrns", "version": "1"}},
                }
            )
            reply(1)
            send({"jsonrpc": "2.0", "method": "initialized"})
            send({"jsonrpc": "2.0", "id": 2, "method": "account/rateLimits/read"})
            answer = reply(2)
        except OSError as error:
            raise UsageError(f"the app-server: {error}") from error
        finally:
            selector.close()
            for stream in (stdin, stdout):
                with contextlib.suppress(OSError):
                    stream.close()
            process.kill()
            process.wait()
        error = json_object(answer.get("error"))
        if error is not None:
            text = f"account/rateLimits/read: {error.get('message') or error}"
            if (signed_in and signed_in[-1] is None) or error.get("code") == 401 or AUTH.search(str(error)):
                raise SigninError(text)
            raise UsageError(text)
        return json_object(answer.get("result")) or {}

    def allowance(self) -> list[Reading]:
        """One reading per window Codex reports, named by its length: weekly for a week or more, else session.
        Raises UsageError, or SigninError when the app-server refuses the account's sign-in."""
        result = self._rate_limits()
        limits = json_object((json_object(result.get("rateLimitsByLimitId")) or {}).get("codex"))
        limits = limits or json_object(result.get("rateLimits"))
        if limits is None:
            raise UsageError("the reply has no rate limits")
        detail = {
            "credits": limits.get("credits"),
            "spendControlReached": bool(limits.get("spendControlReached")),
            "rateLimitReachedType": limits.get("rateLimitReachedType"),
        }
        reached = None
        if limits.get("spendControlReached"):
            reached = "spend control reached"
        elif limits.get("rateLimitReachedType"):
            reached = f"rate limit reached ({limits['rateLimitReachedType']})"
        windows: list[tuple[float | None, str, dict[str, Any]]] = []
        for key, fallback in (("primary", "session"), ("secondary", "weekly")):
            window = json_object(limits.get(key))
            if window is None or window.get("usedPercent") is None:
                continue
            minutes = window.get("windowDurationMins")
            if isinstance(minutes, bool) or not isinstance(minutes, (int, float)) or minutes <= 0:
                minutes = None
            windows.append((float(minutes) if minutes is not None else None, fallback, window))
        names = window_names([(minutes, fallback) for minutes, fallback, _ in windows])
        readings = [
            Reading(name, float(window["usedPercent"]), parse_time(window.get("resetsAt")), detail, reached)
            for name, (_, _, window) in zip(names, windows, strict=True)
        ]
        if not readings:
            raise UsageError("the reply has no window")
        return readings
