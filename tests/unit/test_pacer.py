# pyright: basic
"""The pacer's table: how many agents for how far ahead or behind the week is."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
from hrns.pacing import WEEK, decide  # noqa: E402

DAY = 86400


class Pacer(unittest.TestCase):
    """Unit tests: the pacer's table (PRD-05 section 2)."""

    def decide(self, weekly, elapsed_days, current=6, last_change=None, session=20.0, cost=None, now=10 * DAY):
        reset = now + WEEK - elapsed_days * DAY
        return decide(weekly, reset, session, now, current, last_change, 6, 90, 10, cost)

    def test_pacer_table(self):
        aim = 90 * 3 / 7
        self.assertEqual(self.decide(10, 3)[:2], (6, "behind"))
        self.assertEqual(self.decide(10, 3, current=1, last_change=10 * DAY - 60)[:2], (6, "behind"))
        self.assertEqual(self.decide(aim + 1, 3, current=4)[:2], (4, "on pace"))
        self.assertEqual(self.decide(aim + 5, 3, current=4)[:2], (3, "ahead"))
        self.assertEqual(self.decide(aim + 5, 3, current=4, last_change=10 * DAY - 300)[:2], (4, "ahead"))
        self.assertEqual(self.decide(aim + 5, 3, current=1)[:2], (1, "ahead"))
        self.assertEqual(self.decide(aim + 11, 3)[:2], (0, "far ahead"))
        self.assertEqual(self.decide(aim + 9, 3, cost=8)[:2], (0, "far ahead"))
        self.assertEqual(self.decide(aim + 7, 3, cost=8, current=0)[:2], (1, "ahead"))
        self.assertEqual(self.decide(aim, 3, current=0)[:2], (1, "on pace"))
        self.assertEqual(self.decide(aim, 3, current=0, last_change=10 * DAY - 60)[:2], (0, "on pace"))
        self.assertEqual(self.decide(90, 6.9)[:2], (0, "weekly target reached"))
        self.assertEqual(self.decide(5, 3, session=90)[:2], (0, "session ceiling"))
        allowed, reason, target, lead = self.decide(10, 3)
        self.assertAlmostEqual(target, aim)
        self.assertAlmostEqual(lead, 10 - aim)


if __name__ == "__main__":
    unittest.main()
