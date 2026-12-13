"""The `hrns` command: a client of hrnsd."""

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import traceback
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import backends, client
from .backends import Event
from .cli_parser import AGENT_COMMANDS as AGENT_COMMANDS
from .cli_parser import GROUPS, overview
from .cli_parser import parser as parser
from .protocol import Message, Result


def config_command(args: argparse.Namespace) -> int:
    from . import config

    if args.action == "check":
        try:
            config.load()
        except config.ConfigError as error:
            print(error, file=sys.stderr)
            return 1
        print(f"{config.path()} is valid.")
        return 0
    return say(client.request(f"config.{args.action}"))


def say(result: Result) -> int:
    text = result.get("text")
    if text:
        print(text)
    return 0


def queued(result: Result) -> int:
    """What `prd add` and `prd retry` print: the PRD's name and number; piped, the bare number last, for scripts."""
    say(result)
    if not sys.stdout.isatty():
        print(result.get("id"))
    return 0


# ----- the service -----

UNIT = """[Unit]
Description=Hrns: keeps the coding agent building PRDs within the subscription allowance
After=network-online.target

[Service]
ExecStart={exec_start}
ExecReload=/bin/kill -HUP $MAINPID
Restart=on-failure
RestartSec=5
TimeoutStopSec=90
KillMode=control-group
Environment=PATH={path}
EnvironmentFile=-%h/.config/hrns/hrns.env

[Install]
WantedBy=default.target
"""


def hrnsd_command() -> str:
    found = shutil.which("hrnsd")
    if found:
        return str(Path(found).resolve())
    return f"{sys.executable} -m hrns.server"


def server_install(args: argparse.Namespace) -> int:
    unit_path = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "systemd" / "user" / "hrns.service"
    unit = UNIT.format(exec_start=hrnsd_command(), path=os.environ.get("PATH", os.defpath))
    user = os.environ.get("USER") or os.getlogin()
    steps = [
        ["systemctl", "--user", "daemon-reload"],
        ["systemctl", "--user", "enable", "--now", "hrns.service"],
        ["loginctl", "enable-linger", user],
    ]
    if args.dry_run:
        print(f"# {unit_path}\n{unit}")
        for step in steps:
            print(" ".join(step))
        return 0
    unit_path.parent.mkdir(parents=True, exist_ok=True)
    unit_path.write_text(unit)
    print(f"Wrote {unit_path}")
    for step in steps:
        result = subprocess.run(step)
        if result.returncode != 0:
            print(f"`{' '.join(step)}` failed (exit {result.returncode}).", file=sys.stderr)
            return result.returncode
    print("hrns.service is enabled and running; it survives logout.")
    return 0


def unit_installed() -> bool:
    return subprocess.run(["systemctl", "--user", "cat", "hrns.service"], capture_output=True).returncode == 0


def server_stop(args: argparse.Namespace) -> int:
    if (
        unit_installed()
        and subprocess.run(["systemctl", "--user", "is-active", "--quiet", "hrns.service"]).returncode == 0
    ):
        return subprocess.run(["systemctl", "--user", "stop", "hrns.service"]).returncode
    try:
        say(client.request("shutdown"))
    except client.NotRunning:
        print("hrnsd is not running.")
        return 0
    deadline = time.time() + 90
    while time.time() < deadline:
        try:
            client.request("ping")
        except client.NotRunning:
            print("hrnsd stopped.")
            return 0
        time.sleep(0.25)
    print("hrnsd did not stop within 90 seconds.", file=sys.stderr)
    return 1


def server_command(args: argparse.Namespace) -> int:
    if args.action == "install":
        return server_install(args)
    if args.action == "stop":
        return server_stop(args)
    if args.action == "status":
        code = subprocess.run(["systemctl", "--user", "status", "--no-pager", "hrns.service"]).returncode
        try:
            ping = client.request("ping")
            print(f"\nhrnsd pid {ping.get('pid')} answers on {ping.get('socket')}")
        except client.NotRunning as error:
            print(f"\n{error}")
        return code
    command = ["journalctl", "--user", "-u", "hrns.service", "--no-pager", "-n", "200"]
    return subprocess.run(command + (["-f"] if args.follow else [])).returncode


# ----- watching -----


def watch(args: argparse.Namespace) -> int:
    try:
        for reply in client.stream("watch", {"project": args.project}):
            event: Message | dict[str, Any] = reply.get("event") or {}
            prd = event.get("prd")
            where = " ".join(part for part in (event.get("project"), f"PRD {prd}" if prd else None) if part)
            stamp = time.strftime("%H:%M:%S", time.localtime(event.get("time", time.time())))
            print(
                f"{stamp} {event.get('kind', '')}{' [' + where + ']' if where else ''}: {event.get('text', '')}",
                flush=True,
            )
    except KeyboardInterrupt:
        pass
    return 0


def describe(line: str, parse: Callable[[str], list[Event]] | None, seen: dict[str, str] | None = None) -> str | None:
    """One log line as text: the backend's events, or the line itself when no backend reads it."""
    try:
        data: Any = json.loads(line)  # a line of the agent's log
        if data.get("type") == "hrns_stderr":
            return f"stderr: {data.get('line')}"
        if data.get("type") == "hrns_model":
            return f"== model {data.get('model')}"
        if data.get("type") == "hrns_note":
            return f"hrns: {data.get('line')}"
    except (ValueError, AttributeError):
        pass
    if parse is None:
        return line.rstrip()
    parts: list[str] = []
    for event in parse(line):
        if event["kind"] == "session" and seen is not None and seen.get("session") != event["id"]:
            seen["session"] = event["id"]
            parts.append(f"== session {event['id']}")
        elif event["kind"] == "text":
            parts.append(event["text"].strip())
        elif event["kind"] == "tool":
            parts.append(f"[{event['name']}]")
        elif event["kind"] == "skill":
            parts.append(f"[skill {event['name']}]")
        elif event["kind"] == "model" and (seen is None or seen.get("model") != event["name"]):
            if seen is not None:
                seen["model"] = event["name"]  # pi names it in every message: shown when it changes
            parts.append(f"== model {event['name']}")
        elif event["kind"] == "result":
            parts.append(f"== result: {event['text']}")
        elif event["kind"] == "other":
            parts.append(event["line"])
    return "\n".join(part for part in parts if part) or None


LOG_USAGE = (
    "`hrns log` takes an agent's number, from `hrns status` or `hrns prd show PRD`, "
    "or a PRD name with an optional role: `hrns log shop/cart` or `hrns log cart lead`."
)
ENDED = ("finished", "ended", "interrupted")


def follow_log(args: argparse.Namespace) -> int:
    if args.role is None and args.agent.isdigit():
        query = {"agent": int(args.agent)}
    elif args.role in (None, "lead", "checker", "worker"):
        query = {"prd": args.agent, "role": args.role}
    else:
        print(f"hrns: {LOG_USAGE}", file=sys.stderr)
        return 2
    found = client.request("log", query)
    path = Path(found.get("path") or "")
    backend = backends.BACKENDS.get(found.get("agent") or "")
    parse = backend.parse if backend else None
    position = 0
    seen: dict[str, str] = {}

    def show() -> None:
        nonlocal position
        if path.exists():
            with open(path) as handle:
                handle.seek(position)
                for line in handle:
                    text = describe(line, parse, seen)
                    if text:
                        print(text, flush=True)
                position = handle.tell()

    try:
        while True:
            state, agent = found.get("state"), found.get("id")
            show()
            if args.no_follow:
                return 0
            if state in ENDED:
                print(f"== agent {agent} {state}", flush=True)
                return 0
            time.sleep(0.5)
            found = client.request("log", {"agent": agent})
    except KeyboardInterrupt:
        return 0


class Unreadable(Exception):
    """A file or folder the user named that can't be read."""


def readable(name: str, folder: bool = False) -> Path:
    """The path the user named, resolved; raises Unreadable when it is missing or of the wrong kind."""
    path = Path(name)
    if not path.exists():
        raise Unreadable(f"can't read {name}: no such file")
    if folder and not path.is_dir():
        raise Unreadable(f"can't read {name}: not a folder")
    if not folder and path.is_dir():
        raise Unreadable(f"can't read {name}: it is a folder")
    return path.resolve()


def read_text(name: str) -> str:
    path = readable(name)
    try:
        return path.read_text()
    except (OSError, UnicodeDecodeError) as error:
        reason = error.strerror.lower() if isinstance(error, OSError) and error.strerror else "not text"
        raise Unreadable(f"can't read {name}: {reason}") from None


# ----- dispatch -----


def run(args: argparse.Namespace) -> int:
    command = args.command
    if os.environ.get("HRNS_AGENT") and command not in AGENT_COMMANDS:
        print(
            f"`hrns {command}` is for the owner and cannot be run from an agent's shell. Agents can use: "
            "spawn, workers, done, report, limits, check-output (and checks ready for a check writer).",
            file=sys.stderr,
        )
        return 1
    if command in AGENT_COMMANDS and not os.environ.get("HRNS_AGENT"):
        print(f"`hrns {command}` is for agents running inside Hrns.", file=sys.stderr)
        return 1
    if command == "server":
        return server_command(args)
    if command in ("project", "account") and args.action == "set":
        from .config import path

        print(
            f"`hrns {command} set` is gone: settings live in {path()}. Edit it, then run `hrns config reload`.",
            file=sys.stderr,
        )
        return 1
    if command == "config":
        return config_command(args)
    if command == "project":
        if args.action == "add":
            return say(
                client.request(
                    "project.add",
                    {
                        "name": args.name,
                        "repo": str(Path(args.repo).resolve()),
                        "branch": args.branch,
                        "agent": args.agent,
                        "priority": args.priority,
                    },
                )
            )
        if args.action == "list":
            return say(client.request("project.list", {"table": sys.stdout.isatty()}))
        return say(client.request(f"project.{args.action}", {"name": args.name}))
    if command == "prd":
        if args.action == "add":
            text = read_text(args.file)
            return queued(
                client.request(
                    "prd.add",
                    {
                        "project": args.project,
                        "text": text,
                        "title": args.title or Path(args.file).stem,
                        "checks": str(readable(args.checks, folder=True)) if args.checks else None,
                        "hours": args.hours,
                        "rounds": args.rounds,
                        "first": args.first,
                    },
                )
            )
        if args.action == "list":
            return say(client.request("prd.list", {"project": args.project, "table": sys.stdout.isatty()}))
        if args.action == "move":
            return say(
                client.request(
                    "prd.move", {"id": args.id, "before": args.before, "after": args.after, "first": args.first}
                )
            )
        if args.action == "preview":
            return say(client.request("prd.preview", {"id": args.id, "role": args.role}))
        if args.action == "retry":
            return queued(client.request("prd.retry", {"id": args.id}))
        return say(client.request(f"prd.{args.action}", {"id": args.id}))
    if command == "account":
        return say(client.request("account.show"))
    if command in ("status", "pace"):
        return say(client.request(command, {"width": shutil.get_terminal_size((120, 24)).columns}))
    if command == "watch":
        return watch(args)
    if command == "log":
        return follow_log(args)
    if command == "spawn":
        return say(client.request("spawn", {"task": args.task}))
    if command == "workers":
        return say(client.request("workers", {"full": args.full}))
    if command == "check-output":
        return say(client.request("check-output", {"name": args.name, "round": args.round}))
    if command == "done":
        return say(client.request("done", {"summary": args.summary}))
    if command == "report":
        return say(client.request("report", {"text": args.text, "requirement": args.requirement}))
    if command == "limits":
        if args.hook:
            try:
                payload: Any = json.loads(sys.stdin.read() or "{}")  # the hook's input from the agent program
            except ValueError:
                payload = {}
            if os.environ.get("HRNS_ROLE") == "checker":
                return 0  # a check writer has no hooks; an agent whose hooks are on its command line may still ask
            text = client.request("limits", {"hook": True}).get("text")
            if text:
                event = payload.get("hook_event_name") or "UserPromptSubmit"
                print(json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}))
            return 0
        return say(client.request("limits"))
    if command == "checks":
        return say(
            client.request("checks.ready", {"files": [str(Path(f).resolve()) for f in args.files], "cwd": os.getcwd()})
        )
    if command == "bench":
        from . import bench

        for option in ("checks", "briefs", "seed"):
            if getattr(args, option) and getattr(args, option) != "none":
                readable(getattr(args, option), folder=True)
        if args.bench == "compare":
            return bench.compare(args.more, args.out)
        if args.bench == "wait":
            return bench.wait(args.more, args.out)
        return bench.queue(args)
    raise SystemExit(f"unknown command {command}")


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else list(argv)
    top = parser()
    if not argv or argv in (["-h"], ["--help"]) or argv == ["help"]:
        print(overview())
        return 0
    if argv[0] == "help":
        return main(argv[1:] + ["--help"])
    known = {
        "help",
        "server",
        "project",
        "prd",
        "account",
        "config",
        "status",
        "pace",
        "watch",
        "log",
        "bench",
    } | AGENT_COMMANDS
    if not argv[0].startswith("-") and argv[0] not in known:
        print(f"hrns: there is no command '{argv[0]}'. Run 'hrns help' to see them.", file=sys.stderr)
        return 2
    args = top.parse_args(argv)
    if args.command in GROUPS and not getattr(args, "action", None):
        top.groups[args.command].print_help()
        return 0
    try:
        if os.environ.get("HRNS_TEST_INTERNAL_ERROR"):  # the tests' switch for an unexpected error in the client
            raise RuntimeError("forced by HRNS_TEST_INTERNAL_ERROR")
        return run(args)
    except client.NotRunning as error:
        print(error, file=sys.stderr)
        return 3
    except client.Refused as error:
        # Agents' commands keep their wording; the owner's errors start with the command's name.
        print(f"{'Refused' if args.command in AGENT_COMMANDS else 'hrns'}: {error}", file=sys.stderr)
        return 1
    except Unreadable as error:
        print(f"hrns: {error}", file=sys.stderr)
        return 1
    except BrokenPipeError:
        return 1
    except Exception as error:  # never a traceback for the owner, unless asked for
        if os.environ.get("HRNS_DEBUG") == "1":
            traceback.print_exc()
        print(f"hrns: internal error: {error} (run with HRNS_DEBUG=1 for the traceback)", file=sys.stderr)
        return 70


if __name__ == "__main__":
    sys.exit(main())
