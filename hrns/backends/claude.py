"""The Claude Code backend: `claude -p`, its stream-json, its hooks and its OAuth usage endpoint."""

import contextlib
import json
import os
import shlex
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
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
    UsageEvent,
    json_object,
    window_names,
)

URL = "https://api.anthropic.com/api/oauth/usage"
# The windows the endpoint names, and what each is when it gives no length.
NAMED = {"five_hour": "session", "seven_day": "weekly"}
HOOK_SETTINGS = ".claude/settings.local.json"


def config_dir() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


def credentials_file() -> Path:
    return config_dir() / ".credentials.json"


def _credentials() -> tuple[str, float | None]:
    try:
        data: dict[str, Any] = json.loads(credentials_file().read_text())
    except (OSError, ValueError) as error:
        raise UsageError(f"cannot read credentials: {error}") from error
    oauth: dict[str, Any] = data.get("claudeAiOauth") or {}
    token = oauth.get("accessToken")
    if not isinstance(token, str) or not token:
        raise UsageError("no claudeAiOauth.accessToken in the credentials")
    return token, parse_time(oauth.get("expiresAt"))


def usage_url() -> str:
    """The usage endpoint: https, or http to this machine for the tests' fake. Anything else could send the token
    to a file or another scheme."""
    url = os.environ.get("HRNS_USAGE_URL") or URL
    parts = urllib.parse.urlsplit(url)
    if parts.scheme == "https" or (parts.scheme == "http" and parts.hostname in ("127.0.0.1", "localhost")):
        return url
    raise UsageError("HRNS_USAGE_URL must be https, or http to localhost")


def _fetch(token: str) -> dict[str, Any]:
    request = urllib.request.Request(  # noqa: S310  # usage_url() allows only https, or http to localhost
        usage_url(),
        headers={
            "Authorization": f"Bearer {token}",
            "anthropic-beta": "oauth-2025-04-20",
            "Accept": "application/json",
            "User-Agent": "hrns",
        },
    )
    with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310  # the scheme is checked in usage_url()
        return json.loads(response.read().decode())


def _usage(message: dict[str, Any]) -> Tokens:
    usage: dict[str, Any] = message.get("usage") or {}
    return Tokens(
        input=usage.get("input_tokens", 0) or 0,
        output=usage.get("output_tokens", 0) or 0,
        cache_read=usage.get("cache_read_input_tokens", 0) or 0,
        cache_write=usage.get("cache_creation_input_tokens", 0) or 0,
    )


class Claude:
    name: str = "claude"
    account_name: str = "Claude"
    login_hint: str = "Sign in again with `claude /login`."
    env_drop: tuple[str, ...] = ("CLAUDECODE",)
    skills_dir: str = ".claude/skills"
    instructions: tuple[str, ...] = ("CLAUDE.md", "CLAUDE.local.md", ".claude/CLAUDE.md", ".claude/rules/**/*.md")
    family: str = "claude-"
    hooks: bool = True
    session_window: bool = True
    metered: bool = True
    needs_result: bool = False
    log_every_line: bool = True

    @property
    def executable(self) -> str:
        return os.environ.get("HRNS_CLAUDE", "claude")

    def command(
        self, model: str | None, effort: str, brief: Path, prompt: str, session: str | None = None
    ) -> list[str]:
        args = [
            self.executable,
            "-p",
            "--output-format",
            "stream-json",
            "--verbose",
            *(["--model", model] if model else []),
            "--effort",
            effort,
            "--append-system-prompt-file",
            str(brief),
            "--permission-mode",
            "bypassPermissions",
        ]
        if session:
            args += ["--resume", session]
        return args + [prompt]

    def parse(self, line: str) -> list[Event]:
        try:
            data = json_object(json.loads(line))
        except ValueError:
            data = None
        if data is None:
            return [OtherEvent(kind="other", line=line.strip())] if line.strip() else []
        events: list[Event] = [SessionEvent(kind="session", id=data["session_id"])] if data.get("session_id") else []
        kind = data.get("type")
        if kind == "system" and data.get("subtype") == "init" and isinstance(data.get("model"), str):
            events.append(ModelEvent(kind="model", name=data["model"]))
        elif kind == "assistant":
            message: dict[str, Any] = data.get("message") or {}
            for block in filter(None, map(json_object, message.get("content") or [])):
                if block.get("type") == "tool_use":
                    events.append(ToolEvent(kind="tool", name=block.get("name", "tool")))
                    skill = (json_object(block.get("input")) or {}).get("skill")
                    if block.get("name") == "Skill" and skill:
                        events.append(SkillEvent(kind="skill", name=skill))
                elif block.get("type") == "text" and block.get("text", "").strip():
                    events.append(TextEvent(kind="text", text=block["text"]))
            events.append(UsageEvent(kind="usage", **_usage(message)))
        elif kind == "result":
            events.append(
                ResultEvent(
                    kind="result",
                    text=data.get("result") or "",
                    is_error=bool(data.get("is_error")),
                    usage=_usage(data) if data.get("usage") else None,
                )
            )
        return events

    def turn_parser(self, note: Note) -> Parser:
        """parse, with the model taken once per turn: from the init line, or the first message that names one."""
        seen: list[str] = []

        def parse(line: str) -> list[Event]:
            events = [e for e in self.parse(line) if e["kind"] != "model" or not seen]
            if not seen:
                named = [e["name"] for e in events if e["kind"] == "model"]
                if not named:
                    try:
                        message = json_object((json_object(json.loads(line)) or {}).get("message")) or {}
                    except ValueError:
                        message = {}
                    if isinstance(message.get("model"), str) and message["model"]:
                        named = [message["model"]]
                        events.append(ModelEvent(kind="model", name=message["model"]))
                seen.extend(named[:1])
            return events

        return parse

    def install_hooks(self, worktree: str | Path, hook_command: str | Path) -> None:
        from ..agents import exclude_from_git

        settings_path = Path(worktree) / HOOK_SETTINGS
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            settings: dict[str, Any] = json.loads(settings_path.read_text())
        except (OSError, ValueError):
            settings = {}
        hooks: dict[str, list[dict[str, Any]]] = settings.setdefault("hooks", {})
        entry: dict[str, Any] = {
            "hooks": [{"type": "command", "command": f"{shlex.quote(str(hook_command))} limits --hook"}]
        }
        for name in ("UserPromptSubmit", "PostToolUse"):
            groups = [
                group
                for group in hooks.get(name, [])
                if not any("limits --hook" in hook.get("command", "") for hook in group.get("hooks", []))
            ]
            if name == "PostToolUse":
                entry = {**entry, "matcher": "*"}
            hooks[name] = [*groups, entry]
        settings_path.write_text(json.dumps(settings, indent=2))
        exclude_from_git(worktree, HOOK_SETTINGS)

    def renew_signin(self) -> None:
        """Let the CLI refresh its own sign-in; Hrns never writes the credential file."""
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            subprocess.run(
                [self.executable, "-p", "Reply with ok.", "--model", "haiku"],
                capture_output=True,
                timeout=120,
                stdin=subprocess.DEVNULL,
            )

    def environment(self) -> dict[str, str]:
        return {}

    def failure_check(self, model: str | None) -> str | None:
        """Never asked: a failed turn is judged by a reading of the account."""
        return None

    def credentials_signature(self) -> str:
        try:
            stat = credentials_file().stat()
        except OSError:
            return "missing"
        return f"{stat.st_mtime_ns}:{stat.st_size}"

    def allowance(self, sleep: Callable[[float], None] = time.sleep, max_retry_wait: float = 300) -> list[Reading]:
        """[(window, percent, resets_at)] for the session and weekly windows. Raises UsageError."""
        token, expires = _credentials()
        renewed = False
        if expires is not None and expires - time.time() < 60:
            self.renew_signin()
            renewed = True
            token, expires = _credentials()
        for _ in range(4):
            try:
                body = _fetch(token)
                break
            except urllib.error.HTTPError as error:
                if error.code == 401 and not renewed:
                    self.renew_signin()
                    renewed = True
                    token, expires = _credentials()
                    continue
                if error.code == 429:
                    retry_after = error.headers.get("Retry-After") if error.headers else None
                    try:
                        wait = float(retry_after)  # pyright: ignore[reportArgumentType]  # None raises TypeError, caught
                    except (TypeError, ValueError):
                        wait = 30.0
                    if wait > max_retry_wait:
                        raise UsageError(f"HTTP 429, retry after {wait:.0f}s") from error
                    sleep(wait)
                    continue
                if error.code == 401:
                    raise SigninError("HTTP 401 after renewing the sign-in") from error
                raise UsageError(f"HTTP {error.code}") from error
            except (urllib.error.URLError, OSError, ValueError) as error:
                raise UsageError(str(getattr(error, "reason", error))) from error
        else:
            raise UsageError("no reading after retries")
        found: list[tuple[float | None, str, float, float | None]] = []
        for key, fallback in NAMED.items():
            entry = json_object(body.get(key))
            if entry is None:
                continue
            percent = entry.get("utilization_precise")
            if percent is None:
                percent = entry.get("utilization")
            minutes = entry.get("window_minutes")
            minutes = float(minutes) if isinstance(minutes, (int, float)) and minutes > 0 else None
            if percent is not None:
                found.append((minutes, fallback, float(percent), parse_time(entry.get("resets_at"))))
        names = window_names([(minutes, fallback) for minutes, fallback, _, _ in found])
        readings = [
            Reading(name, percent, resets_at) for name, (_, _, percent, resets_at) in zip(names, found, strict=True)
        ]
        if not any(reading.window == "session" for reading in readings):
            raise UsageError("the reading has no five_hour window")
        return readings
