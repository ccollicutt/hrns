#!/usr/bin/env python3
# pyright: basic
"""A fake `codex` CLI. `codex exec --json` replays the test's plan as the JSON lines Codex 0.175.0 prints, and
`codex app-server` answers initialize and account/rateLimits/read.

The plan is the Python file named by $FAKE_PLAN defining turn(ctx), with the same steps as the fake `claude`'s:
init, text, sh, skill and result. Every call is logged to $FAKE_LOG; what the hooks said, to $FAKE_LOG.hooks; the
app-server's requests, to $FAKE_LOG.appserver. $FAKE_CODEX_LIMITS, when the file exists, holds the
account/rateLimits/read result (or {"error": ...}) the app-server replies with.

Like Codex, it reports no model in its JSON lines: it writes the thread's session file under $CODEX_HOME/sessions,
whose turn_context line names the model it was given or its own default, fake-gpt-default. With $FAKE_CODEX_NO_SESSION
set it writes none."""

import json
import os
import subprocess
import sys
import time
import tomllib
import uuid
from datetime import datetime
from pathlib import Path

SKILLS = ".agents/skills"
USAGE = {
    "input_tokens": 1000,
    "cached_input_tokens": 600,
    "cache_write_input_tokens": 50,
    "output_tokens": 80,
    "reasoning_output_tokens": 30,
}


def toml_value(text):
    """A -c value as Codex reads it: TOML, or the text itself when it doesn't parse."""
    try:
        return tomllib.loads("v = " + text)["v"]
    except tomllib.TOMLDecodeError:
        return text


def read_exec(args):
    """(resume, flags, model, configs, positionals) from the arguments after `exec`."""
    resume = bool(args) and args[0] == "resume"
    rest = args[1:] if resume else list(args)
    flags, configs, positionals, model = [], {}, [], None
    index = 0
    while index < len(rest):
        arg = rest[index]
        if arg == "--":
            positionals += rest[index + 1 :]
            break
        if arg in ("-m", "--model"):
            model = rest[index + 1]
            index += 2
            continue
        if arg in ("-c", "--config"):
            key, _, value = rest[index + 1].partition("=")
            configs[key] = toml_value(value)
            index += 2
            continue
        if arg.startswith("-"):
            flags.append(arg)
        else:
            positionals.append(arg)
        index += 1
    return resume, flags, model, configs, positionals


class Ctx:
    def __init__(self, args):
        self.args = args
        self.cwd = os.getcwd()
        self.env = dict(os.environ)
        self.role = os.environ.get("HRNS_ROLE", "")
        self.agent = os.environ.get("HRNS_AGENT", "")
        resume, self.flags, self.model, self.configs, positionals = read_exec(args[1:])
        self.session = positionals[0] if resume else None
        self.prompt = positionals[-1]
        self.brief = self.configs.get("developer_instructions", "")
        self.effort = self.configs.get("model_reasoning_effort")
        state = Path(os.environ["FAKE_STATE"])
        state.mkdir(parents=True, exist_ok=True)
        counter = state / f"count-{self.role}-{self.agent}"
        self.n = int(counter.read_text()) + 1 if counter.exists() else 1
        counter.write_text(str(self.n))
        self.state = state
        self.session_id = self.session or str(uuid.uuid4())
        self.outputs = []
        self.items = 0

    def emit(self, event):
        print(json.dumps(event), flush=True)

    def item(self, item):
        self.items += 1
        self.emit({"type": "item.completed", "item": {"id": f"item_{self.items}", **item}})

    def hook(self, event, **fields):
        """Run the hooks the command line configured for an event, as Codex does with untrusted hooks only when
        --dangerously-bypass-hook-trust is given, and echo what they add."""
        if "--dangerously-bypass-hook-trust" not in self.flags:
            return
        for group in self.configs.get(f"hooks.{event}") or []:
            for handler in group.get("hooks", []):
                payload = {"hook_event_name": event, "session_id": self.session_id, "cwd": self.cwd, **fields}
                done = subprocess.run(  # noqa: S602  # the hook command hrns configured, as Codex runs it
                    handler["command"], shell=True, input=json.dumps(payload), capture_output=True, text=True
                )
                try:
                    text = json.loads(done.stdout)["hookSpecificOutput"]["additionalContext"]
                except (ValueError, KeyError, TypeError):
                    continue
                with open(os.environ["FAKE_LOG"] + ".hooks", "a") as log:
                    log.write(json.dumps({"event": event, "agent": self.agent, "role": self.role, "text": text}) + "\n")
                self.item({"type": "agent_message", "text": f"[hook {event}] {text}"})

    def session_file(self):
        """Write the turn's turn_context line to the thread's session file, as Codex does before its first item."""
        if os.environ.get("FAKE_CODEX_NO_SESSION") or not os.environ.get("CODEX_HOME"):
            return
        day = Path(os.environ["CODEX_HOME"]) / "sessions" / datetime.now().strftime("%Y/%m/%d")
        day.mkdir(parents=True, exist_ok=True)
        existing = sorted(day.glob(f"rollout-*-{self.session_id}.jsonl"))
        path = existing[-1] if existing else day / f"rollout-{datetime.now():%Y-%m-%dT%H-%M-%S}-{self.session_id}.jsonl"
        context = {"cwd": self.cwd, "model": self.model or "fake-gpt-default", "effort": self.effort}
        with open(path, "a") as handle:
            handle.write(json.dumps({"timestamp": time.time(), "type": "turn_context", "payload": context}) + "\n")

    def init(self):
        self.emit({"type": "thread.started", "thread_id": self.session_id})
        self.session_file()
        self.item({"type": "error", "message": "`--dangerously-bypass-hook-trust` is enabled."})
        self.emit({"type": "turn.started"})
        self.hook("UserPromptSubmit", prompt=self.prompt)

    def text(self, text):
        self.item({"type": "agent_message", "text": text})

    def sh(self, command):
        """Run a shell command as Codex's shell tool would, and return its output."""
        shown = f"/bin/bash -lc {json.dumps(command)}"
        self.items += 1
        started = {"id": f"item_{self.items}", "type": "command_execution", "command": shown, "status": "in_progress"}
        self.emit({"type": "item.started", "item": {**started, "aggregated_output": "", "exit_code": None}})
        done = subprocess.run(command, shell=True, capture_output=True, text=True)  # noqa: S602  # the plan's shell step
        output = done.stdout + done.stderr
        self.emit(
            {
                "type": "item.completed",
                "item": {**started, "aggregated_output": output, "exit_code": done.returncode, "status": "completed"},
            }
        )
        self.outputs.append(output)
        self.hook("PostToolUse", tool_name="Bash", tool_input={"command": command})
        return output

    def skill(self, name):
        """Load a skill, as Codex does: read its SKILL.md with a shell command."""
        return self.sh(f"cat {SKILLS}/{name}/SKILL.md")

    def result(self, text="Done.", error=False, usage=None):
        if error:
            self.emit({"type": "error", "message": text})
            self.emit({"type": "turn.failed", "error": {"message": text}})
            return
        if text:
            self.text(text)
        self.emit({"type": "turn.completed", "usage": usage or USAGE})


def app_server():
    """Answer initialize, then account/rateLimits/read, until stdin closes."""
    limits_file = Path(os.environ.get("FAKE_CODEX_LIMITS") or "/nonexistent")
    for line in sys.stdin:
        request = json.loads(line)
        with open(os.environ["FAKE_LOG"] + ".appserver", "a") as log:
            log.write(json.dumps({"time": time.time(), **request}) + "\n")
        if "id" not in request:
            continue
        if request["method"] == "initialize":
            print(json.dumps({"method": "account/updated", "params": {"authMode": "chatgpt"}}), flush=True)
            print(json.dumps({"id": request["id"], "result": {"userAgent": "fake"}}), flush=True)
        elif request["method"] == "account/rateLimits/read":
            answer = json.loads(limits_file.read_text()) if limits_file.exists() else limits(12)
            reply = {"id": request["id"], **({"error": answer["error"]} if "error" in answer else {"result": answer})}
            print(json.dumps(reply), flush=True)
    return 0


def limits(percent, spend=False, reached=None, secondary=None):
    """A rate-limits result like this account's: a weekly window only, as the `codex` limit."""
    window = {
        "limitId": "codex",
        "primary": {"usedPercent": percent, "windowDurationMins": 10080, "resetsAt": int(time.time()) + 5 * 86400},
        "secondary": secondary,
        "credits": {"hasCredits": False, "unlimited": False, "balance": "0"},
        "spendControlReached": spend,
        "planType": "prolite",
        "rateLimitReachedType": reached,
    }
    return {"rateLimits": window, "rateLimitsByLimitId": {"codex": window}}


def main():
    args = sys.argv[1:]
    if args[:1] == ["app-server"]:
        return app_server()
    if args[:1] != ["exec"] or "--json" not in args:
        print(f"fake codex: unexpected arguments {args}", file=sys.stderr)
        return 2
    ctx = Ctx(args)
    with open(os.environ["FAKE_LOG"], "a") as log:
        log.write(
            json.dumps(
                {
                    "time": time.time(),
                    "program": "codex",
                    "args": args,
                    "cwd": ctx.cwd,
                    "role": ctx.role,
                    "agent": ctx.agent,
                    "n": ctx.n,
                    "session": ctx.session,
                    "model": ctx.model,
                    "effort": ctx.effort,
                    "env": ctx.env,
                    "brief": ctx.brief,
                    "prompt": ctx.prompt,
                }
            )
            + "\n"
        )
    plan = {}
    exec(compile(Path(os.environ["FAKE_PLAN"]).read_text(), "plan", "exec"), plan)  # noqa: S102  # the test's own plan
    code = plan["turn"](ctx)
    return code or 0


if __name__ == "__main__":
    sys.exit(main())
