# pyright: basic
"""Projects named by a unique prefix."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import COMMIT_AND_DONE, Harness  # noqa: E402


class Prefixes(Harness):
    def test_prefixes(self):
        self.start_server()
        self.plan(COMMIT_AND_DONE)
        self.project("shop")
        front = self.make_repo("shopfront")
        self.set_config("projects.shopfront", "repo", str(front))
        self.add_prd("shop", "cart")
        self.add_prd("shopfront", "window")
        exact = self.hrns_ok("prd", "list", "shop")
        self.assertIn("\tcart\t", exact)
        self.assertNotIn("window", exact)
        prefixed = self.hrns_ok("prd", "list", "shopf")
        self.assertIn("\twindow\t", prefixed)
        self.assertNotIn("cart", prefixed)
        ambiguous = self.hrns("prd", "list", "sh")
        self.assertEqual(ambiguous.returncode, 1)
        self.assertIn("`sh` matches 2 projects: shop, shopfront", ambiguous.stderr)
        unknown = self.hrns("prd", "list", "blog")
        self.assertEqual(unknown.returncode, 1)
        self.assertIn("no project named blog; projects: shop, shopfront", unknown.stderr)
        added = self.hrns("project", "add", "sho", "--repo", str(self.make_repo("sho")))
        self.assertEqual(added.returncode, 1)
        self.assertIn("sho and the project shop would share a prefix", added.stderr)
        self.assertNotIn("sho", [line.split("\t")[0] for line in self.hrns_ok("project", "list").splitlines()])


if __name__ == "__main__":
    unittest.main()
