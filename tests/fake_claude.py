#!/usr/bin/env python3
# pyright: basic
"""A fake `claude` CLI that replays scripted stream-json.

The script is a Python file named by $FAKE_PLAN defining turn(ctx). Every call is logged to $FAKE_LOG."""

import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path


class Ctx:
    def __init__(self, args):
        self.args = args
        self.cwd = os.getcwd()
        self.env = dict(os.environ)
        self.role = os.environ.get("HRNS_ROLE", "")
        self.agent = os.environ.get("HRNS_AGENT", "")
        self.session = args[args.index("--resume") + 1] if "--resume" in args else None
        # The model it was given, or its own default, as Claude Code reports it.
        self.model = args[args.index("--model") + 1] if "--model" in args else "fake-claude-default"
        self.effort = args[args.index("--effort") + 1] if "--effort" in args else None
        self.prompt = args[-1]
        self.brief = (
            Path(args[args.index("--append-system-prompt-file") + 1]).read_text()
            if "--append-system-prompt-file" in args
            else ""
        )
        state = Path(os.environ["FAKE_STATE"])
        state.mkdir(parents=True, exist_ok=True)
        counter = state / f"count-{self.role}-{self.agent}"
        self.n = int(counter.read_text()) + 1 if counter.exists() else 1
        counter.write_text(str(self.n))
        self.state = state
        self.session_id = self.session or str(uuid.uuid4())
        self.outputs = []

    def emit(self, event):
        print(json.dumps(event), flush=True)

    def init(self):
        self.emit(
            {"type": "system", "subtype": "init", "session_id": self.session_id, "cwd": self.cwd, "model": self.model}
        )

    def text(self, text):
        self.emit(
            {
                "type": "assistant",
                "session_id": self.session_id,
                "message": {
                    "model": self.model,
                    "content": [{"type": "text", "text": text}],
                    "usage": {"input_tokens": 10, "output_tokens": 5},
                },
            }
        )

    def sh(self, command):
        """Run a shell command as a tool call would, and return its output."""
        self.emit(
            {
                "type": "assistant",
                "session_id": self.session_id,
                "message": {
                    "content": [{"type": "tool_use", "id": "t", "name": "Bash", "input": {"command": command}}],
                    "usage": {"input_tokens": 10, "output_tokens": 5},
                },
            }
        )
        done = subprocess.run(command, shell=True, capture_output=True, text=True)  # noqa: S602  # the plan's shell step
        output = done.stdout + done.stderr
        self.emit(
            {
                "type": "user",
                "session_id": self.session_id,
                "message": {"content": [{"type": "tool_result", "tool_use_id": "t", "content": output}]},
            }
        )
        self.outputs.append(output)
        return output

    def skill(self, name):
        """Load a skill, as Claude Code does: a Skill tool call."""
        self.emit(
            {
                "type": "assistant",
                "session_id": self.session_id,
                "message": {
                    "content": [{"type": "tool_use", "id": "s", "name": "Skill", "input": {"skill": name}}],
                    "usage": {"input_tokens": 10, "output_tokens": 5},
                },
            }
        )
        self.emit(
            {
                "type": "user",
                "session_id": self.session_id,
                "message": {
                    "content": [{"type": "tool_result", "tool_use_id": "s", "content": f"Launching skill: {name}"}]
                },
            }
        )

    def result(self, text="Done.", error=False, usage=None):
        self.emit(
            {
                "type": "result",
                "subtype": "error" if error else "success",
                "is_error": error,
                "session_id": self.session_id,
                "result": text,
                "usage": usage or {"input_tokens": 100, "output_tokens": 50, "cache_read_input_tokens": 7},
            }
        )


def main():
    args = sys.argv[1:]
    if "--model" in args and args[args.index("--model") + 1] == "haiku" and "Reply with ok." in args:
        with open(os.environ["FAKE_LOG"], "a") as log:
            log.write(json.dumps({"renew": True, "time": time.time()}) + "\n")
        print("ok")
        return 0
    ctx = Ctx(args)
    with open(os.environ["FAKE_LOG"], "a") as log:
        log.write(
            json.dumps(
                {
                    "time": time.time(),
                    "args": args,
                    "cwd": ctx.cwd,
                    "role": ctx.role,
                    "agent": ctx.agent,
                    "n": ctx.n,
                    "session": ctx.session,
                    "model": ctx.model if "--model" in args else None,
                    "effort": ctx.effort,
                    "env": ctx.env,
                    "brief": ctx.brief,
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
