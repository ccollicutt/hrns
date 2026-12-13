# pyright: basic
"""Which skills agents load, recorded and reported."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import SKILL_PLAN, Harness, make_bench  # noqa: E402

PLAN = SKILL_PLAN


class Skills(Harness):
    def test_recorded_use(self):
        self.start_server()
        self.plan(PLAN)
        self.project("shop")
        prd = self.add_prd("shop", "with-a-skill")
        self.assertEqual(self.wait_prd(prd)["outcome"], "delivered")
        rows = self.db().execute("""SELECT s.*, a.role FROM skill_uses s JOIN agents a ON a.id=s.agent""").fetchall()
        self.assertEqual([(row["skill"], row["role"]) for row in rows], [("windows-testing", "lead")])
        self.assertIsNotNone(rows[0]["turn"])
        lead = rows[0]["agent"]
        report = self.report(prd)
        self.assertEqual(report["skills"], {"windows-testing": {"loads": 1, "agents": {f"lead-{lead}": 1}}})
        self.assertIn(
            f"- windows-testing: loaded 1 time, by lead {lead} (1)",
            (self.home / "reports" / f"prd-{prd}.md").read_text(),
        )

    def setUp(self):
        super().setUp()
        self.benchmark = make_bench(self.tmp)
        self.out = self.tmp / "results"
        skill = self.benchmark / "seed" / ".claude" / "skills" / "windows-testing"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("---\nname: windows-testing\ndescription: Test on Windows.\n---\n")
        (self.benchmark / "seed" / "README.md").write_text("# Files\n")


if __name__ == "__main__":
    unittest.main()
