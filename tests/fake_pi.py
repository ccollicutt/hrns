#!/usr/bin/env python3
# pyright: basic
"""A fake `pi` CLI. `pi -p --mode json` replays the test's plan as the JSON lines pi 1.6.0 prints, and
`pi auth check` answers from a file the test controls.

The plan is the Python file named by $FAKE_PLAN defining turn(ctx), with the same steps as the fake `claude`'s:
init, text, sh, skill and result, plus retry (pi's own retry of a failed request). Every call is logged to $FAKE_LOG;
what the hooks said, to $FAKE_LOG.hooks; each `auth check`, to $FAKE_LOG.auth. $FAKE_PI_AUTH, when the file exists,
holds the `auth check` answer ({"status": "ready" | "not_ready" | "invalid", ...}); else it is ready.
$FAKE_PI_COST, when set, is the cost of each assistant message.

It reports the model as pi does, provider and id apart: `provider/id` as given, a bare id under the provider `fake`,
and `fake/default` when given none. The test can't load TypeScript, so in place of the `-e` extension it runs the
command in HRNS_HOOK at the same two points, when the turn starts and after each tool, and echoes what it said."""

import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

SKILLS = ".agents/skills"
VALUE_FLAGS = {"--mode", "--append-system-prompt", "--skill", "-e", "--model", "--thinking", "--session", "--provider"}


def read_args(args):
    """({flag: [values]}, [switches], prompt) from pi's arguments."""
    values, switches, prompt = {}, [], None
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--":
            prompt = " ".join(args[index + 1 :])
            break
        if arg in VALUE_FLAGS:
            values.setdefault(arg, []).append(args[index + 1])
            index += 2
            continue
        switches.append(arg)
        index += 1
    return values, switches, prompt


def provider_model(pattern):
    if not pattern:
        return "fake", "default"
    pattern = pattern.split(":")[0]
    if "/" in pattern:
        provider, _, model = pattern.partition("/")
        return provider, model
    return "fake", pattern


class Ctx:
    def __init__(self, args):
        self.args = args
        self.cwd = os.getcwd()
        self.env = dict(os.environ)
        self.role = os.environ.get("HRNS_ROLE", "")
        self.agent = os.environ.get("HRNS_AGENT", "")
        self.values, self.switches, self.prompt = read_args(args)
        self.model = (self.values.get("--model") or [None])[0]
        self.effort = (self.values.get("--thinking") or [None])[0]
        self.session = (self.values.get("--session") or [None])[0]
        self.extensions = self.values.get("-e") or []
        brief = (self.values.get("--append-system-prompt") or [None])[0]
        self.brief = Path(brief).read_text() if brief and Path(brief).is_file() else (brief or "")
        self.provider, self.model_id = provider_model(self.model)
        state = Path(os.environ["FAKE_STATE"])
        state.mkdir(parents=True, exist_ok=True)
        counter = state / f"count-{self.role}-{self.agent}"
        self.n = int(counter.read_text()) + 1 if counter.exists() else 1
        counter.write_text(str(self.n))
        self.state = state
        self.session_id = self.session or str(uuid.uuid4())
        self.outputs = []
        self.messages = []
        self.calls = 0

    def emit(self, event):
        print(json.dumps(event), flush=True)

    def usage(self):
        cost = float(os.environ.get("FAKE_PI_COST") or 0)
        return {
            "input": 500,
            "output": 50,
            "cacheRead": 1000,
            "cacheWrite": 10,
            "reasoning": 0,
            "totalTokens": 1560,
            "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, "total": cost},
        }

    def assistant(self, content, stop="stop", error=None):
        """One assistant message, streamed as pi streams it: start, an update, end."""
        message = {
            "role": "assistant",
            "content": content,
            "api": "openai-completions",
            "provider": self.provider,
            "model": self.model_id,
            "usage": self.usage(),
            "stopReason": stop,
            "timestamp": int(time.time() * 1000),
            "thinkingLevel": self.effort,
        }
        if error:
            message["errorMessage"] = error
        self.emit({"type": "turn_start"})
        self.emit({"type": "message_start", "message": {**message, "content": []}})
        self.emit({"type": "message_update", "message": message, "assistantMessageEvent": {"type": "text_delta"}})
        self.emit({"type": "message_end", "message": message})
        self.messages.append(message)
        return message

    def hook(self, event):
        """What pi_hook.ts does: run HRNS_HOOK, and pass on what it said. Only when the extension was given."""
        command = os.environ.get("HRNS_HOOK")
        if not command or not any(Path(e).name == "pi_hook.ts" and Path(e).is_file() for e in self.extensions):
            return None
        try:
            done = subprocess.run(  # noqa: S602  # the hook command hrns set, as the extension runs it
                f"{command} </dev/null", shell=True, capture_output=True, text=True, timeout=10
            )
        except subprocess.TimeoutExpired:
            return None
        out = done.stdout.strip()
        if done.returncode != 0 or not out:
            return None
        try:
            text = json.loads(out)["hookSpecificOutput"]["additionalContext"]
        except (ValueError, KeyError, TypeError):
            text = out
        with open(os.environ["FAKE_LOG"] + ".hooks", "a") as log:
            log.write(json.dumps({"event": event, "agent": self.agent, "role": self.role, "text": text}) + "\n")
        return text

    def init(self):
        self.emit({"type": "session", "version": 3, "id": self.session_id, "timestamp": "now", "cwd": self.cwd})
        self.emit({"type": "agent_start"})
        said = self.hook("before_agent_start")
        if said:
            custom = {"role": "custom", "customType": "hrns", "content": said, "display": False}
            self.emit({"type": "message_start", "message": custom})
            self.emit({"type": "message_end", "message": custom})
            self.assistant([{"type": "text", "text": f"[hook before_agent_start] {said}"}])

    def text(self, text):
        self.assistant([{"type": "text", "text": text}])

    def tool(self, name, args, run):
        self.calls += 1
        call = f"call_{self.calls}"
        self.assistant([{"type": "toolCall", "id": call, "name": name, "arguments": args}], stop="toolUse")
        self.emit({"type": "tool_execution_start", "toolCallId": call, "toolName": name, "args": args})
        output, failed = run()
        result = {"content": [{"type": "text", "text": output}]}
        said = self.hook("tool_result")
        if said:
            result["content"].append({"type": "text", "text": said})
        self.emit(
            {"type": "tool_execution_end", "toolCallId": call, "toolName": name, "result": result, "isError": failed}
        )
        if said:
            self.text(f"[hook tool_result] {said}")
        return output

    def sh(self, command):
        def run():
            done = subprocess.run(command, shell=True, capture_output=True, text=True)  # noqa: S602  # the plan's step
            return done.stdout + done.stderr, done.returncode != 0

        output = self.tool("bash", {"command": command}, run)
        self.outputs.append(output)
        return output

    def skill(self, name):
        """Load a skill, as pi does: read its SKILL.md with the read tool, by its absolute path."""
        path = Path(self.cwd) / SKILLS / name / "SKILL.md"

        def run():
            try:
                return path.read_text(), False
            except OSError as error:
                return str(error), True

        return self.tool("read", {"path": str(path)}, run)

    def retry(self, message="overloaded"):
        """A failed request pi retries itself: agent_end with willRetry, then the retry."""
        failed = self.assistant([], stop="error", error=message)
        self.emit({"type": "agent_end", "messages": [failed], "willRetry": True})
        self.emit({"type": "auto_retry_start", "attempt": 1, "maxAttempts": 3, "delayMs": 10, "errorMessage": message})

    def result(self, text="Done.", error=False):
        if error:
            self.assistant([], stop="error", error=text)
        elif text:
            self.text(text)
        self.emit({"type": "agent_end", "messages": self.messages, "willRetry": False})
        self.emit({"type": "agent_settled", "aborted": False})


def auth_check(args):
    values, _, _ = read_args(args)
    answer_file = Path(os.environ.get("FAKE_PI_AUTH") or "/nonexistent")
    answer = json.loads(answer_file.read_text()) if answer_file.exists() else {"status": "ready"}
    target = (values.get("--model") or values.get("--provider") or [None])[0]
    with open(os.environ["FAKE_LOG"] + ".auth", "a") as log:
        log.write(json.dumps({"time": time.time(), "args": args, "target": target}) + "\n")
    if target is None:
        print("Error: Auth checks require --provider <provider> or --model <model>", file=sys.stderr)
        return 2
    print(json.dumps({"provider": provider_model(target)[0], **answer}))
    return {"ready": 0, "not_ready": 1}.get(str(answer.get("status")), 2)


def main():
    args = sys.argv[1:]
    if args[:2] == ["auth", "check"]:
        return auth_check(args[2:])
    if "-p" not in args or args[args.index("--mode") + 1 : args.index("--mode") + 2] != ["json"]:
        print(f"fake pi: unexpected arguments {args}", file=sys.stderr)
        return 2
    ctx = Ctx(args)
    with open(os.environ["FAKE_LOG"], "a") as log:
        log.write(
            json.dumps(
                {
                    "time": time.time(),
                    "program": "pi",
                    "args": args,
                    "cwd": ctx.cwd,
                    "role": ctx.role,
                    "agent": ctx.agent,
                    "n": ctx.n,
                    "session": ctx.session,
                    "model": ctx.model,
                    "effort": ctx.effort,
                    "extensions": ctx.extensions,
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
