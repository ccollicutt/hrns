# pyright: basic
"""Token use and blockers in the report: cache writes, and requirements reported as not possible."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import Harness  # noqa: E402

DONE = "date +%s%N >> f.txt && git add -A && git commit -qm f && hrns done ok"


class Usage(Harness):
    def test_cache_writes(self):
        self.start_server()
        self.plan(f"""
def turn(ctx):
    ctx.init()
    ctx.sh("{DONE}")
    ctx.result("Finished.", usage={{"input_tokens": 100, "output_tokens": 50, "cache_read_input_tokens": 7,
                                   "cache_creation_input_tokens": 1234}})
""")
        self.project("shop")
        prd = self.add_prd("shop", "cached")
        self.wait_prd(prd)
        self.assertEqual(self.db().execute("SELECT tokens_cache_write FROM turns").fetchone()[0], 1234)
        report = self.report(prd)
        self.assertEqual(report["tokens_total"], {"input": 100, "output": 50, "cached": 7, "cache_write": 1234})
        self.assertIn("1234 cache write (1391 tokens)", (self.home / "reports" / f"prd-{prd}.md").read_text())

    def test_report_reply_and_requirement(self):
        reply = self.tmp / "reply.txt"
        self.start_server()
        self.plan(f"""
def turn(ctx):
    ctx.init()
    open("{reply}", "w").write(ctx.sh("hrns report --requirement 3 'needs a paid API'"))
    ctx.sh("{DONE}")
    ctx.result("Finished.")
""")
        self.project("shop")
        prd = self.add_prd("shop", "blocked")
        self.wait_prd(prd)
        self.assertEqual(
            reply.read_text(),
            "Recorded and sent to the owner. Nobody will answer during this run; "
            "carry on with anything else you can do.\n",
        )
        self.assertIn(
            "## Requirements reported as not possible as written\n\n- Requirement 3: needs a paid API",
            (self.home / "reports" / f"prd-{prd}.md").read_text(),
        )
        self.assertEqual(self.report(prd)["blockers"][0]["requirement"], 3)


if __name__ == "__main__":
    unittest.main()
