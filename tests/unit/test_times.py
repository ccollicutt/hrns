# pyright: basic
"""Time parsing, for readings' reset times and credentials' expiry."""

import calendar
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
from hrns.clock import parse_time  # noqa: E402

NOW = calendar.timegm((2026, 12, 11, 2, 0, 0))


class Times(unittest.TestCase):
    def test_parse_time(self):
        self.assertEqual(parse_time("2026-12-11T02:00:00+00:00"), NOW)
        self.assertEqual(parse_time("2026-12-11T02:00:00Z"), NOW)
        self.assertEqual(parse_time(NOW * 1000), NOW)
        self.assertIsNone(parse_time(None))


if __name__ == "__main__":
    unittest.main()
