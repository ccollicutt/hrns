# pyright: basic
"""A restarted or stopped hrnsd resumes its agents and keeps its queue."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import Harness  # noqa: E402


class Restart(Harness):
    def test_server_restart(self):
        self.start_server()
        self.plan("""
import time
def turn(ctx):
    ctx.init()
    if ctx.n == 1:
        time.sleep(60)
        return
    ctx.sh("date +%s%N >> f.txt && git add -A && git commit -qm f && hrns done ok")
    ctx.result("Finished.")
""")
        self.project("shop")
        prd = self.add_prd("shop", "build")
        session = self.wait_for(
            lambda: self.db().execute("SELECT session_id FROM agents WHERE role='lead'").fetchone()[0]
        )
        self.kill_server()
        self.start_server()
        self.assertEqual(self.wait_prd(prd)["outcome"], "delivered")
        leads = self.calls("lead")
        self.assertEqual(len(leads), 2)
        self.assertEqual(leads[1]["session"], session)
        self.assertIn("--resume", leads[1]["args"])
        resumed = [line for line in self.notices() if "restarted and resumed" in line]
        self.assertEqual(len(resumed), 1)
        self.assertIn(f"shop PRD {prd} lead", resumed[0])
        self.assertIn(session, resumed[0])
        self.assertEqual(resumed[0].count(session), 1, "each resumed agent is named once")

    def test_stop_leaves_the_queue_and_resumes(self):
        self.start_server()
        self.plan("""
import time
def turn(ctx):
    ctx.init()
    if ctx.n == 1 and '"build"' in ctx.prompt:
        time.sleep(60)
        return
    ctx.sh("date +%s%N >> f.txt && git add -A && git commit -qm f && hrns done ok")
    ctx.result("Finished.")
""")
        self.project("shop")
        prd = self.add_prd("shop", "build")
        second = self.add_prd("shop", "later")
        self.wait_for(lambda: self.db().execute("SELECT session_id FROM agents WHERE role='lead'").fetchone()[0])
        self.stop_server()
        self.assertEqual(self.prd(prd)["state"], "running")
        self.assertEqual(self.prd(second)["state"], "queued")
        self.start_server()
        self.assertEqual(self.wait_prd(prd)["outcome"], "delivered")
        self.assertEqual(self.wait_prd(second)["outcome"], "delivered")


if __name__ == "__main__":
    unittest.main()
