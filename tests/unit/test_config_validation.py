# pyright: basic
"""What a bad configuration file is told, with its line."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
from hrns import config  # noqa: E402


class Validation(unittest.TestCase):
    """Unit tests: what a bad file is told, with its line."""

    def reason(self, text):
        with self.assertRaises(config.ConfigError) as caught:
            config.parse(text, "c.toml")
        return str(caught.exception)

    def test_validation_messages(self):
        self.assertRegex(self.reason("[account]\nmax_agents = \n"), r"c\.toml: .*line 2")
        self.assertEqual(
            self.reason("[acount]\n"),
            "c.toml, line 1: unknown table [acount]; the tables are account, defaults, pacing and projects.NAME",
        )
        self.assertIn(
            'line 3: effort = "extra high" in [defaults] must be one word of letters',
            self.reason('[defaults]\nmodel = "m"\neffort = "extra high"\n'),
        )
        self.assertIn(
            'hours = "soon" in [defaults] must be a number or "none"', self.reason('[defaults]\nhours = "soon"\n')
        )
        self.assertIn("hours = 0 in [defaults] must be more than 0", self.reason("[defaults]\nhours = 0\n"))
        self.assertIn("workers = 1.5 in [defaults] must be a whole number", self.reason("[defaults]\nworkers = 1.5\n"))
        self.assertIn("[projects.shop] has no repo", self.reason("[projects.shop]\npriority = 1\n"))
        self.assertIn(
            "/nowhere (projects.shop.repo) is not a git repository", self.reason('[projects.shop]\nrepo = "/nowhere"\n')
        )
        self.assertIn(
            "unknown agent: gemini; known agents: claude, codex", self.reason('[defaults]\nagent = "gemini"\n')
        )
        self.assertIn(
            "target = 120 in [pacing] must be at least 1 and at most 100", self.reason("[pacing]\ntarget = 120\n")
        )
        self.assertEqual(
            config.parse('[defaults]\nhours = "none"\n[pacing]\nenabled = false\n')["defaults"]["hours"], "none"
        )


if __name__ == "__main__":
    unittest.main()
