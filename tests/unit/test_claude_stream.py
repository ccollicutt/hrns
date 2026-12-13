# pyright: basic
"""The Claude backend reads a real stream-json run that loaded a skill."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
from hrns.backends import get  # noqa: E402

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"


class Stream(unittest.TestCase):
    def test_real_stream_shape(self):
        """Unit test: a real `claude -p --output-format stream-json --verbose` run that loaded a skill."""
        backend = get("claude")
        events = [
            event
            for line in (FIXTURES / "claude-skill-load.jsonl").read_text().splitlines()
            for event in backend.parse(line)
        ]
        self.assertEqual(
            [event for event in events if event["kind"] == "skill"], [{"kind": "skill", "name": "say-hello"}]
        )
        self.assertIn({"kind": "tool", "name": "Skill"}, events)


if __name__ == "__main__":
    unittest.main()
