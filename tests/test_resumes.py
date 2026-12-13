# pyright: basic
"""Why an agent is resumed, in the prompt it gets and in the report."""

import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import ROOT, Harness  # noqa: E402

sys.path.insert(0, str(ROOT))
from hrns.server import RESUMES  # noqa: E402

DONE = "date +%s%N >> f.txt && git add -A && git commit -qm f && hrns done ok"


class Resumes(Harness):
    def test_reasons(self):
        started = self.tmp / "third-turn"
        reset_file = self.tmp / "reset"  # the reading after the second turn shows the session at 100% (PRD-18)

        def answer(now):
            if reset_file.exists() and now < int(reset_file.read_text()):
                return (100.0, int(reset_file.read_text()), 20.0, now + 5 * 86400)
            return (10.0, now + 3600, 20.0, now + 5 * 86400)

        self.usage.answer = answer
        self.start_server()
        self.plan(f"""
import time
def turn(ctx):
    ctx.init()
    if ctx.n == 1:
        ctx.sh("echo a > a.txt && git add -A && git commit -qm a")
        ctx.result("Partway.")
        return
    if ctx.n == 2:
        reset = int(time.time()) + 3
        open("{reset_file}", "w").write(str(reset))
        ctx.result("You've hit your session limit · resets " + time.strftime("%H:%M:%S", time.gmtime(reset)) + " (UTC)",
                   error=True)
        return 1
    if ctx.n == 3:
        ctx.sh("echo b > b.txt")
        open("{started}", "w").write("x")
        time.sleep(60)
        return
    ctx.sh("{DONE}")
    ctx.result("Finished.")
""")
        self.project("shop")
        prd = self.add_prd("shop", "resumed")
        self.wait_for(lambda: started.exists(), timeout=40)
        self.kill_server()
        self.start_server()
        self.assertEqual(self.wait_prd(prd)["outcome"], "delivered")
        prompts = [call["args"][-1] for call in self.calls("lead")]
        self.assertEqual(len(prompts), 4)
        self.assertEqual(prompts[1], RESUMES["no_done"])
        self.assertRegex(
            prompts[2],
            r"^The allowance ran low and Hrns waited (\d+)s for it to refill\. "
            r"Continue where you left off\.$",
        )
        self.assertGreaterEqual(int(re.search(r"waited (\d+)s", prompts[2])[1]), 2)  # pyright: ignore[reportOptionalSubscript]  # no match fails the test
        self.assertEqual(prompts[3], RESUMES["restart"])
        self.assertEqual(self.report(prd)["resumes_by_reason"], {"no_done": 1, "usage_hold": 1, "restart": 1})
        self.assertIn("Resumes: ", (self.home / "reports" / f"prd-{prd}.md").read_text())

    def test_worker_finished(self):
        self.start_server()
        self.plan(f"""
def turn(ctx):
    ctx.init()
    if ctx.role == "worker":
        ctx.sh("echo w > w.txt && git add -A && git commit -qm w")
        ctx.result("Built the widget on its own branch.")
        return
    if ctx.n == 1:
        ctx.sh("hrns spawn 'build the widget'")
        ctx.result("Waiting for the worker.")
        return
    ctx.sh("{DONE}")
    ctx.result("Finished.")
""")
        self.project("shop")
        prd = self.add_prd("shop", "delegated")
        self.assertEqual(self.wait_prd(prd)["outcome"], "delivered")
        worker = self.db().execute("SELECT * FROM agents WHERE role='worker'").fetchone()
        self.assertEqual(
            self.calls("lead")[1]["args"][-1],
            f"Worker {worker['id']} on {worker['branch']} finished: Built the widget on its own branch. Continue.",
        )
        self.assertEqual(self.report(prd)["resumes_by_reason"], {"worker_finished": 1})


if __name__ == "__main__":
    unittest.main()
