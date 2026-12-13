"""The pi backend: `pi -p --mode json` on whatever provider pi is set up for, its events, an extension for hooks,
and `pi auth check` in place of an allowance it doesn't have."""

import json
import os
import re
import shlex
import subprocess
from pathlib import Path
from typing import Any

from . import (
    Event,
    ModelEvent,
    Note,
    OtherEvent,
    Parser,
    Reading,
    ResultEvent,
    SessionEvent,
    SkillEvent,
    TextEvent,
    ToolEvent,
    UsageError,
    UsageEvent,
    json_list,
    json_object,
)

HOOK_EXTENSION = Path(__file__).resolve().parent / "pi_hook.ts"
CHECK_TIMEOUT = 60.0
SKILLS = ".agents/skills"


def agent_dir() -> Path:
    return Path(os.environ.get("PI_CODING_AGENT_DIR") or Path.home() / ".pi" / "agent")


def default_provider() -> str | None:
    """The provider pi's settings name as its default, or None: then only pi knows which it would pick."""
    try:
        settings = json_object(json.loads((agent_dir() / "settings.json").read_text())) or {}
    except (OSError, ValueError):
        return None
    provider = settings.get("defaultProvider")
    return provider if isinstance(provider, str) and provider else None


def assistant(message: dict[str, Any] | None) -> bool:
    return message is not None and message.get("role") == "assistant"


def texts(message: dict[str, Any]) -> list[str]:
    items = filter(None, map(json_object, json_list(message.get("content")) or []))
    return [str(item.get("text") or "") for item in items if item.get("type") == "text"]


def number(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def usage_event(message: dict[str, Any]) -> UsageEvent:
    """A message's tokens. pi's `input` leaves out the cached tokens, and its `output` already holds the reasoning:
    input + output + cacheRead + cacheWrite is its totalTokens, so `reasoning` is not added again."""
    usage = json_object(message.get("usage")) or {}
    found = UsageEvent(
        kind="usage",
        input=number(usage.get("input")),
        output=number(usage.get("output")),
        cache_read=number(usage.get("cacheRead")),
        cache_write=number(usage.get("cacheWrite")),
    )
    cost = (json_object(usage.get("cost")) or {}).get("total")
    if isinstance(cost, (int, float)) and not isinstance(cost, bool) and cost:
        found["cost"] = float(cost)
    return found


class Pi:
    name: str = "pi"
    account_name: str = "pi"
    login_hint: str = "Check pi's provider with `pi auth check --model MODEL`."
    # Set by pi for the commands it runs; a pi started under them would take on its parent's session.
    env_drop: tuple[str, ...] = (
        "PI_CODING_AGENT",
        "PI_SESSION_ID",
        "PI_SESSION_FILE",
        "PI_PROVIDER",
        "PI_MODEL",
        "PI_REASONING_LEVEL",
    )
    skills_dir: str = SKILLS
    instructions: tuple[str, ...] = ("AGENTS.md", "CLAUDE.md")
    family: str = ""  # any provider's models: pi resolves the name
    hooks: bool = True
    session_window: bool = False
    metered: bool = False
    needs_result: bool = True
    log_every_line: bool = False  # one message_update line per streamed chunk: most of a turn's output

    def __init__(self) -> None:
        self.hook_command: str | None = None

    @property
    def executable(self) -> str:
        return os.environ.get("HRNS_PI", "pi")

    def command(
        self, model: str | None, effort: str, brief: Path, prompt: str, session: str | None = None
    ) -> list[str]:
        """The skills folder is given relative to the worktree pi runs in: pi loads a project's own skills only in a
        project it trusts, and skips a folder that isn't there."""
        return [
            self.executable,
            "-p",
            "--mode",
            "json",
            "--append-system-prompt",
            str(brief),
            "--skill",
            SKILLS,
            "-e",
            str(HOOK_EXTENSION),
            *(["--model", model] if model else []),
            "--thinking",
            effort,
            *(["--session", session] if session else []),
            "--",
            prompt,
        ]

    def environment(self) -> dict[str, str]:
        """No turn waits on pi.dev for a version check; the extension finds the hook command in HRNS_HOOK."""
        env = {"PI_SKIP_VERSION_CHECK": "1"}
        if self.hook_command:
            env["HRNS_HOOK"] = f"{shlex.quote(self.hook_command)} limits --hook"
        return env

    def parse(self, line: str) -> list[Event]:  # noqa: C901  # one branch per kind of line
        try:
            data = json_object(json.loads(line))
        except ValueError:
            data = None
        if data is None:
            return [OtherEvent(kind="other", line=line.strip())] if line.strip() else []
        kind = data.get("type")
        if kind == "session" and data.get("id"):
            return [SessionEvent(kind="session", id=str(data["id"]))]
        if kind == "message_end":
            message = json_object(data.get("message"))
            if message is None or not assistant(message):
                return []
            events: list[Event] = []
            if isinstance(message.get("model"), str) and message["model"]:
                provider = message.get("provider")
                name = f"{provider}/{message['model']}" if isinstance(provider, str) and provider else message["model"]
                events.append(ModelEvent(kind="model", name=name))
            events += [TextEvent(kind="text", text=text) for text in texts(message) if text.strip()]
            events.append(usage_event(message))
            return events
        if kind == "tool_execution_start":
            # A skill is loaded by reading its SKILL.md; the path is only in the call's start.
            path = str((json_object(data.get("args")) or {}).get("path") or "")
            found = re.search(r"(?:^|/)" + re.escape(SKILLS) + r"/([^/]+)/SKILL\.md$", path)
            return [SkillEvent(kind="skill", name=found.group(1))] if data.get("toolName") == "read" and found else []
        if kind == "tool_execution_end":
            return [ToolEvent(kind="tool", name=str(data.get("toolName") or "tool"))]
        if kind == "auto_retry_start":
            return [
                OtherEvent(
                    kind="other",
                    line=f"pi retries (attempt {data.get('attempt')}, in {number(data.get('delayMs')) / 1000:g}s): "
                    f"{data.get('errorMessage') or ''}".strip(),
                )
            ]
        if kind == "agent_end" and not data.get("willRetry"):
            messages = [
                m for m in filter(None, map(json_object, json_list(data.get("messages")) or [])) if assistant(m)
            ]
            last = messages[-1] if messages else {}
            if last.get("stopReason") in ("error", "aborted"):
                text = str(last.get("errorMessage") or f"the turn ended: {last.get('stopReason')}")
                return [ResultEvent(kind="result", text=text, is_error=True, usage=None)]
            said = next((t for m in reversed(messages) for t in reversed(texts(m)) if t.strip()), "")
            return [ResultEvent(kind="result", text=said, is_error=False, usage=None)]
        return []

    def turn_parser(self, note: Note) -> Parser:
        """parse, with the model taken once per turn: from the first assistant message."""
        seen: list[str] = []

        def parse(line: str) -> list[Event]:
            events = [e for e in self.parse(line) if e["kind"] != "model" or not seen]
            seen.extend(e["name"] for e in events if e["kind"] == "model")
            return events

        return parse

    def install_hooks(self, worktree: str | Path, hook_command: str | Path) -> None:
        """pi has no hooks file: the extension on the command line runs the command named in its environment."""
        self.hook_command = str(hook_command)

    def renew_signin(self) -> None:
        """pi refreshes its own OAuth tokens; Hrns never writes its auth file."""

    def credentials_signature(self) -> str:
        parts: list[str] = []
        for name in ("auth.json", "models.json"):
            try:
                stat = (agent_dir() / name).stat()
            except OSError:
                parts.append("missing")
                continue
            parts.append(f"{stat.st_mtime_ns}:{stat.st_size}")
        return " ".join(parts)

    def allowance(self) -> list[Reading]:
        raise UsageError("pi is not metered: it has no allowance to read")

    def failure_check(self, model: str | None) -> str | None:
        """After a failed turn: `pi auth check` for the model that ran. Returns pi's answer when the provider is
        not ready or its credentials are invalid (a sign-in hold), else None (an ordinary failure). With no model,
        the provider pi's settings name; with neither, or a check that can't run, None."""
        if model:
            target = ["--model", model]
        else:
            provider = default_provider()
            if provider is None:
                return None
            target = ["--provider", provider]
        try:
            done = subprocess.run(
                [self.executable, "auth", "check", *target, "--json"],
                capture_output=True,
                text=True,
                timeout=CHECK_TIMEOUT,
                stdin=subprocess.DEVNULL,
                env={**os.environ, "PI_SKIP_VERSION_CHECK": "1"},
            )
        except (OSError, subprocess.SubprocessError):
            return None
        for line in reversed(done.stdout.splitlines()):
            try:
                answer = json_object(json.loads(line))
            except ValueError:
                continue
            if answer is not None and answer.get("status") in ("invalid", "not_ready"):
                return f"pi auth check {' '.join(target)}: {line.strip()}"
            if answer is not None and "status" in answer:
                return None
        return None
