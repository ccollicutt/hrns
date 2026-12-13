# pyright: basic
"""The backend seam between Hrns and the coding agent: one place names it, a second fits, settings and migration."""

import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import BEFORE_BACKENDS, COMMIT_AND_DONE, ROOT, Harness, history, module_at, old_database  # noqa: E402

sys.path.insert(0, str(ROOT))
from hrns.agents import Turn  # noqa: E402
from hrns.backends import get  # noqa: E402

BEFORE = BEFORE_BACKENDS  # the last commit before PRD-08


BUILT = "fe13a37"  # PRD-08 built


FIXTURES = Path(__file__).resolve().parent / "fixtures"


class Seam(unittest.TestCase):
    def test_server_does_not_name_claude(self):
        found = subprocess.run(
            ["grep", "-rniE", "--exclude-dir=__pycache__", "claude|anthropic", str(ROOT / "hrns")],
            capture_output=True,
            text=True,
        ).stdout.splitlines()
        allowed = (str(ROOT / "hrns" / "backends") + "/", str(ROOT / "hrns" / "briefs") + "/")
        model = re.compile(r"claude-(sonnet|opus|haiku)-\d")
        stray = [line for line in found if not line.startswith(allowed) and not model.search(line)]
        self.assertEqual(stray, [], "only the backend, the briefs and default model names name the agent")
        self.assertTrue(any(line.startswith(str(ROOT / "hrns" / "backends" / "claude.py")) for line in found))

    def test_events(self):
        """A recorded stream gives the events of section 2, and a Turn fed them matches the Turn before PRD-08."""
        backend = get("claude")
        recorded = [
            {"type": "system", "subtype": "init", "session_id": "s-1"},
            {
                "type": "assistant",
                "session_id": "s-1",
                "message": {
                    "content": [
                        {"type": "text", "text": "Looking around."},
                        {"type": "tool_use", "id": "a", "name": "Bash", "input": {"command": "ls"}},
                    ],
                    "usage": {
                        "input_tokens": 10,
                        "output_tokens": 5,
                        "cache_read_input_tokens": 3,
                        "cache_creation_input_tokens": 4,
                    },
                },
            },
            {"type": "user", "session_id": "s-1", "message": {"content": [{"type": "tool_result", "content": "x"}]}},
            {
                "type": "assistant",
                "session_id": "s-1",
                "message": {
                    "content": [
                        {"type": "tool_use", "id": "b", "name": "Skill", "input": {"skill": "windows-testing"}}
                    ],
                    "usage": {"input_tokens": 7, "output_tokens": 2},
                },
            },
            {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "session_id": "s-1",
                "result": "All done.",
                "usage": {
                    "input_tokens": 100,
                    "output_tokens": 50,
                    "cache_read_input_tokens": 9,
                    "cache_creation_input_tokens": 11,
                },
            },
        ]
        lines = [json.dumps(item) for item in recorded] + ["plain text from the agent"]
        events = [event for line in lines for event in backend.parse(line)]
        kinds = [event["kind"] for event in events if event["kind"] != "session"]
        self.assertEqual(kinds, ["text", "tool", "usage", "tool", "skill", "usage", "result", "other"])
        self.assertEqual({e["id"] for e in events if e["kind"] == "session"}, {"s-1"})
        self.assertEqual(events[-2]["usage"], {"input": 100, "output": 50, "cache_read": 9, "cache_write": 11})  # pyright: ignore[reportGeneralTypeIssues]  # events[-2] is the result event
        self.assertIn({"kind": "skill", "name": "windows-testing"}, events)
        self.assertIn({"kind": "usage", "input": 10, "output": 5, "cache_read": 3, "cache_write": 4}, events)

        for stream in (lines, (FIXTURES / "claude-skill-load.jsonl").read_text().splitlines()):
            old = module_at(BEFORE, "hrns/agents.py").Turn()
            new = Turn()
            for line in stream:
                old.feed(line)
                new.feed(backend.parse(line))
            old.finish(0)
            new.finish(0)
            self.assertEqual(new.session_id, old.session_id)
            self.assertEqual(new.tool_calls, old.tool_calls)
            self.assertEqual(
                (new.tokens["input"], new.tokens["output"], new.tokens["cache_read"]),
                (old.tokens_in, old.tokens_out, old.tokens_cached),
            )
            self.assertEqual(new.final_message(), old.final_message())
            self.assertEqual(new.last_line, old.last_line)


class NoChange(unittest.TestCase):
    def test_no_change_for_claude_code(self):
        """The suite from before PRD-08, unedited, passes against the code as PRD-08 built it."""
        with tempfile.TemporaryDirectory(prefix="hrns-08-") as temporary:
            tree = Path(temporary) / "tree"
            subprocess.run(
                ["git", "-C", str(ROOT), "worktree", "add", "--detach", str(tree), history(BUILT)],
                check=True,
                capture_output=True,
            )
            try:
                tests = tree / "tests"
                for name in ("harness.py", "fake_claude.py", "test_server.py", "test_harness.py"):
                    (tests / name).write_text(
                        subprocess.run(
                            ["git", "-C", str(ROOT), "show", f"{history(BEFORE)}:tests/{name}"],
                            capture_output=True,
                            text=True,
                            check=True,
                        ).stdout
                    )
                (tests / "fake_claude.py").chmod(0o755)
                env = {k: v for k, v in os.environ.items() if not k.startswith(("HRNS_", "FAKE_"))}
                done = subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "pytest",
                        "-q",
                        "-p",
                        "no:cacheprovider",
                        "tests/test_server.py",
                        "tests/test_harness.py",
                    ],
                    cwd=tree,
                    env={**env, "PYTHONPATH": str(tree)},
                    capture_output=True,
                    text=True,
                    timeout=1200,
                )
                self.assertEqual(done.returncode, 0, done.stdout[-4000:] + done.stderr[-2000:])
                self.assertRegex(done.stdout, r"\d+ passed")
            finally:
                subprocess.run(
                    ["git", "-C", str(ROOT), "worktree", "remove", "--force", str(tree)], capture_output=True
                )


class Backends(Harness):
    def test_second_backend_fits(self):
        self.start_server(command=[sys.executable, str(Path(__file__).resolve().parent / "hrnsd_other.py")])
        self.plan(COMMIT_AND_DONE)
        repo = self.make_repo("shop")
        self.hrns_ok("project", "add", "shop", "--repo", str(repo), "--agent", "other")
        prd = self.add_prd("shop", "built-by-the-other-agent")
        self.assertEqual(self.wait_prd(prd)["outcome"], "delivered")
        other = [json.loads(line) for line in Path(str(self.log) + ".other").read_text().splitlines()]
        self.assertEqual(len(other), 1)
        self.assertIn("--brief", other[0]["args"])
        self.assertNotIn("--output-format", other[0]["args"])
        turns = self.db().execute("SELECT * FROM turns").fetchall()
        self.assertEqual([t["backend"] for t in turns], ["other"])
        self.assertEqual(turns[0]["tool_calls"], 2)
        self.assertGreater(turns[0]["tokens_in"], 0)
        self.assertTrue((repo / "built-by-the-other-agent.txt").exists())
        self.assertTrue(self.report(prd)["claims"])

    def test_settings(self):
        old_database(
            self.home / "hrns.db",
            projects=[
                ("old", str(self.make_repo("old")), "main", "claude-sonnet-5-5", "high", 3, 12, 2, 0, "continue")
            ],
        )
        self.start_server(write_config=False)
        repo = self.make_repo("shop")
        refused = self.hrns("project", "add", "shop", "--repo", str(repo), "--agent", "gemini")
        self.assertEqual(refused.returncode, 1)
        self.assertIn("unknown agent: gemini; known agents: claude, codex", refused.stderr)
        self.assertNotIn("shop", self.config_file.read_text())
        self.hrns_ok("project", "add", "shop", "--repo", str(repo))
        self.plan(COMMIT_AND_DONE)
        prds = [self.add_prd("shop", "new-project"), self.add_prd("old", "old-project")]
        for prd in prds:
            self.assertEqual(self.wait_prd(prd)["outcome"], "delivered")
        self.assertEqual(len(self.calls("lead")), 2, "both ran the fake `claude`")
        self.assertEqual({t["backend"] for t in self.db().execute("SELECT backend FROM turns")}, {"claude"})
        self.assertIn('agent = "claude"', self.hrns_ok("config", "show"))

    def test_migration(self):
        now = time.time()
        signature = self.credentials_signature()
        old_database(
            self.home / "hrns.db",
            projects=[
                ("shop", str(self.make_repo("shop")), "main", "claude-sonnet-5-5", "high", 3, 12, 2, 0, "continue")
            ],
            holds=[("signin", None, now - 60, "Invalid API key · Please run /login", signature)],
            readings=[("session", 10.0, now + 3600, now - 120), ("weekly", 20.0, now + 86400, now - 120)],
        )
        self.start_server(write_config=False)
        db = self.db()
        self.assertEqual({row["backend"] for row in db.execute("SELECT backend FROM usage")}, {"claude"})
        self.assertEqual(
            [(row["kind"], row["backend"]) for row in db.execute("SELECT * FROM account_holds")], [("signin", "claude")]
        )
        self.plan(COMMIT_AND_DONE)
        prd = self.add_prd("shop", "held")
        time.sleep(2)
        self.assertEqual(self.calls(), [], "the sign-in hold from before the upgrade still holds")
        self.assertIn("holding: sign-in failed", self.hrns_ok("status"))
        self.write_credentials("token-2")
        self.assertEqual(self.wait_prd(prd)["outcome"], "delivered")

    def credentials_signature(self):
        stat = (self.config / ".credentials.json").stat()
        return f"{stat.st_mtime_ns}:{stat.st_size}"


if __name__ == "__main__":
    unittest.main()
