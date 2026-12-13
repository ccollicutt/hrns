# pyright: basic
"""The queue: PRDs in order, added while one runs, the failure policy, and editing the queue."""

import json
import re
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import COMMIT_AND_DONE, Harness  # noqa: E402


class Queue(Harness):
    def test_queue_in_order_and_add_while_running(self):
        self.start_server()
        self.plan("""
import os, time
def turn(ctx):
    ctx.init()
    title = ctx.prompt.split('"')[1]
    if title == "second":
        assert os.path.exists("first.txt"), "the second PRD starts on the main branch the first left"
        time.sleep(2)
    ctx.sh(f"echo {title} > {title}.txt && git add -A && git commit -qm {title}")
    ctx.sh("hrns done ok")
    ctx.result("Finished.")
""")
        repo = self.project("shop")
        first = self.add_prd("shop", "first", "--checks", str(self.checks("c1", 'test -f "$1/first.txt"\n')))
        second = self.add_prd(
            "shop", "second", "--checks", str(self.checks("c2", 'test -f "$1/first.txt" && test -f "$1/second.txt"\n'))
        )
        self.wait_for(lambda: self.prd(second)["state"] == "running")
        third = self.add_prd("shop", "third", "--checks", str(self.checks("c3", 'test -f "$1/third.txt"\n')))
        for prd in (first, second, third):
            self.assertEqual(self.wait_prd(prd)["state"], "delivered", self.server_log.read_text()[-2000:])
        rows = [self.prd(p) for p in (first, second, third)]
        self.assertLess(rows[0]["ended_at"], rows[1]["started_at"])
        self.assertLess(rows[1]["ended_at"], rows[2]["started_at"])
        listing = self.hrns_ok("prd", "list", "shop").splitlines()
        self.assertEqual([line.split("\t")[0] for line in listing], [str(first), str(second), str(third)])
        self.assertTrue(all("\tdelivered" in line for line in listing), listing)
        self.assertEqual(self.git(repo, "log", "--format=%s").split(), ["third", "second", "first", "start"])
        self.assertIn("shop: the queue is empty", "\n".join(self.notices()))

    def test_failure_policy(self):
        self.start_server()
        self.plan(COMMIT_AND_DONE)
        failing = str(self.checks("fails", 'echo "never good enough"; exit 1\n'))
        passing = str(self.checks("passes", "exit 0\n"))
        self.project("goon", "--rounds", "0", "--on-failure", "continue")
        a1 = self.add_prd("goon", "a1", "--checks", failing)
        a2 = self.add_prd("goon", "a2", "--checks", passing)
        self.assertEqual(self.wait_prd(a1)["outcome"], "not delivered")
        self.assertEqual(self.wait_prd(a2)["outcome"], "delivered")
        self.project("careful", "--rounds", "0")
        b1 = self.add_prd("careful", "b1", "--checks", failing)
        b2 = self.add_prd("careful", "b2", "--checks", passing)
        self.assertEqual(self.wait_prd(b1)["outcome"], "not delivered")
        time.sleep(1.5)
        self.assertEqual(self.prd(b2)["state"], "queued")
        self.assertIn("paused", self.hrns_ok("project", "list"))
        paused = [line for line in self.notices() if "is paused" in line]
        self.assertEqual(len(paused), 1, paused)
        self.assertIn("careful", paused[0])
        self.assertEqual(len([n for n in self.notified.read_text().splitlines() if "is paused" in n]), 1)
        self.hrns_ok("project", "resume", "careful")
        self.assertEqual(self.wait_prd(b2)["outcome"], "delivered")


class Commands(Harness):
    def test_queue_editing_and_project_settings(self):
        state = {"up": False}
        self.usage.answer = lambda now: (10.0, now + 3600, 20.0, now + 86400) if state["up"] else 503
        self.start_server({"HRNS_USAGE_INTERVAL": "1"})
        self.plan(COMMIT_AND_DONE)
        self.project("shop")
        a = self.add_prd("shop", "a")
        self.wait_for(lambda: self.prd(a)["state"] == "running")
        b = self.add_prd("shop", "b")
        c = self.add_prd("shop", "c")
        d = self.add_prd("shop", "d", "--first")
        self.hrns_ok("prd", "move", str(c), "--before", str(b))
        self.hrns_ok("prd", "remove", str(d))
        self.assertNotEqual(self.hrns("prd", "remove", str(a)).returncode, 0)
        self.set_config("projects.shop", "model", "claude-haiku-5-5", reload=False)
        self.set_config("projects.shop", "workers", 2)
        with_shop = self.config_file.read_text()
        self.config_file.write_text(with_shop.split("[projects.shop]")[0])
        self.assertNotEqual(self.hrns("config", "reload").returncode, 0)
        self.config_file.write_text(with_shop)
        state["up"] = True
        for prd in (a, c, b):
            self.wait_prd(prd)
        rows = [self.prd(p) for p in (a, c, b)]
        self.assertLess(rows[1]["started_at"], rows[2]["started_at"])
        self.assertIsNone(json.loads(rows[0]["settings"])["model"], "no model set: the agent's own default")
        self.assertEqual(json.loads(rows[1]["settings"])["model"], "claude-haiku-5-5")
        self.assertEqual(self.prd(d)["state"], "removed")
        retry = int(re.search(r" as PRD (\d+), a retry of", self.hrns_ok("prd", "retry", str(a)))[1])  # pyright: ignore[reportOptionalSubscript]  # no match fails the test
        self.assertEqual(self.wait_prd(retry)["outcome"], "delivered")
        self.assertEqual(self.prd(retry)["retry_of"], a)
        self.hrns_ok("project", "pause", "shop")
        self.config_file.write_text(with_shop.split("[projects.shop]")[0])
        self.hrns_ok("config", "reload")
        self.assertIn("No projects", self.hrns_ok("project", "list"))


if __name__ == "__main__":
    unittest.main()
