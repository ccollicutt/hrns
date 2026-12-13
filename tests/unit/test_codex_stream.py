# pyright: basic
"""The Codex backend: its recorded stream, its command and its rate limits."""

import json
import os
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
from hrns.agents import Turn  # noqa: E402
from hrns.backends import get  # noqa: E402
from hrns.backends.codex import toml_string  # noqa: E402

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"


def turn(lines, code=0):
    backend = get("codex")
    result = Turn()
    for line in lines:
        result.feed(backend.parse(line))
    result.finish(code)
    return result


class Stream(unittest.TestCase):
    def test_recorded_turn(self):
        """A real `codex exec --json` turn (0.175.0) that read a skill, ran a command and answered."""
        lines = (FIXTURES / "codex-skill-load.jsonl").read_text().splitlines()
        done = turn(lines)
        self.assertEqual(done.session_id, "01a26a08-fbbe-7073-ab9f-57457d411a1b")
        self.assertEqual(done.tool_calls, 2)
        self.assertEqual(done.skills, ["greet"])
        self.assertTrue(done.final_message().startswith("Ahoy there"))
        self.assertFalse(done.is_error)
        # input_tokens include the cached ones; output_tokens include the reasoning tokens.
        self.assertEqual(done.tokens, {"input": 42423 - 33664, "output": 134, "cache_read": 33664, "cache_write": 0})

    def test_events(self):
        backend = get("codex")
        lines = [
            {"type": "thread.started", "thread_id": "t-1"},
            {"type": "item.completed", "item": {"id": "0", "type": "error", "message": "a warning"}},
            {"type": "turn.started"},
            {"type": "item.started", "item": {"id": "1", "type": "command_execution", "command": "ls"}},
            {"type": "item.completed", "item": {"id": "1", "type": "command_execution", "command": "ls"}},
            {"type": "item.completed", "item": {"id": "2", "type": "file_change", "changes": []}},
            {"type": "item.completed", "item": {"id": "3", "type": "mcp_tool_call"}},
            {"type": "item.completed", "item": {"id": "4", "type": "reasoning", "text": "thinking"}},
            {
                "type": "item.completed",
                "item": {
                    "id": "5",
                    "type": "command_execution",
                    "command": "sed -n 1,9p /r/.agents/skills/x-y/SKILL.md",
                },
            },
            {"type": "item.completed", "item": {"id": "6", "type": "agent_message", "text": "All done."}},
            {"type": "turn.completed", "usage": {"input_tokens": 10, "cached_input_tokens": 4, "output_tokens": 3}},
        ]
        events = [event for line in lines for event in backend.parse(json.dumps(line))] + backend.parse("plain")
        self.assertEqual(
            events,
            [
                {"kind": "session", "id": "t-1"},
                {"kind": "other", "line": "a warning"},
                {"kind": "tool", "name": "shell"},
                {"kind": "tool", "name": "file_change"},
                {"kind": "tool", "name": "mcp_tool_call"},
                {"kind": "tool", "name": "shell"},
                {"kind": "skill", "name": "x-y"},
                {"kind": "text", "text": "All done."},
                {
                    "kind": "result",
                    "text": "",
                    "is_error": False,
                    "usage": {"input": 6, "output": 3, "cache_read": 4, "cache_write": 0},
                },
                {"kind": "other", "line": "plain"},
            ],
        )

    def test_failed_turn(self):
        message = "The 'gpt-5.5' model is not supported when using Codex with a ChatGPT account."
        done = turn(
            [
                json.dumps({"type": "thread.started", "thread_id": "t-2"}),
                json.dumps({"type": "error", "message": message}),
                json.dumps({"type": "turn.failed", "error": {"message": message}}),
            ],
            code=1,
        )
        self.assertTrue(done.is_error)
        self.assertEqual(done.final_message(), message)


class Command(unittest.TestCase):
    def brief(self, text):
        path = Path(tempfile.mkdtemp(prefix="hrns-brief-")) / "brief.md"
        path.write_text(text)
        return path

    def test_new_and_resumed(self):
        os.environ.pop("HRNS_CODEX", None)
        backend = get("codex")
        brief = self.brief('Say "hi" to C:\\Users\\ada,\nthen\ttab and \x01 and é.\n')
        args = backend.command("gpt-6.2-sol", "high", brief, "-prompt that looks like an option", None)
        self.assertEqual(args[:2], ["codex", "exec"])
        self.assertIn("--dangerously-bypass-approvals-and-sandbox", args)
        self.assertEqual(args[args.index("-m") + 1], "gpt-6.2-sol")
        self.assertIn("model_reasoning_effort=high", args)
        self.assertFalse(any("model_instructions_file" in arg for arg in args))
        configs = [args[i + 1] for i, arg in enumerate(args) if arg == "-c"]
        instructions = next(c for c in configs if c.startswith("developer_instructions="))
        value = tomllib.loads("v = " + instructions.partition("=")[2])["v"]
        self.assertEqual(value, brief.read_text())
        self.assertEqual(args[-2:], ["--", "-prompt that looks like an option"])
        resumed = backend.command("gpt-6.2-sol", "high", brief, "Continue.", "t-1")
        self.assertEqual(resumed[:3], ["codex", "exec", "resume"])
        self.assertEqual(resumed[-3:], ["--", "t-1", "Continue."])

    def test_toml_string(self):
        for text in ('a "quoted" \\ back\\slash', "line\nline\r\n", "\x00\x1f\x7f", "ünïcode ✓ 😀"):
            self.assertEqual(tomllib.loads("v = " + toml_string(text))["v"], text)


if __name__ == "__main__":
    unittest.main()
