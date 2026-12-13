# pyright: basic
"""PRD names: slugs from titles, unique within a project, and how a PRD is named to the owner."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
from hrns.slugs import label, slug, unique  # noqa: E402


class Slugs(unittest.TestCase):
    def test_from_titles(self):
        self.assertEqual(slug("checkout"), "checkout")
        self.assertEqual(slug("Checkout flow"), "checkout-flow")
        self.assertEqual(slug("  Cart & Checkout -- v2!  "), "cart-checkout-v2")
        self.assertEqual(slug("café_menu"), "caf-menu")

    def test_never_all_digits(self):
        self.assertEqual(slug("2026"), "prd-2026")
        self.assertEqual(slug("12 / 25"), "12-25")
        self.assertEqual(slug("12 days"), "12-days")

    def test_nothing_left(self):
        self.assertEqual(slug("!!!"), "prd")
        self.assertEqual(slug(""), "prd")

    def test_forty_characters(self):
        long = slug("a" * 39 + " b c d")
        self.assertEqual(long, "a" * 39, "cut to 40 characters, with no `-` left at the end")
        self.assertEqual(len(slug("word " * 20)), 39)
        self.assertLessEqual(len(slug("1" * 60)), 40)
        self.assertTrue(slug("1" * 60).startswith("prd-"))

    def test_clashes(self):
        self.assertEqual(unique("checkout", set()), "checkout")
        self.assertEqual(unique("checkout", {"checkout"}), "checkout-2")
        self.assertEqual(unique("Checkout", {"checkout", "checkout-2"}), "checkout-3")
        self.assertEqual(unique("checkout", {"checkout", "checkout-3"}), "checkout-2", "the first free number")
        self.assertEqual(unique("2026", {"prd-2026"}), "prd-2026-2")
        self.assertEqual(unique("!!!", {"prd"}), "prd-2")

    def test_label(self):
        self.assertEqual(label(12, "checkout", "checkout"), "PRD 12 checkout")
        self.assertEqual(label(15, "checkout-2", "checkout"), "PRD 15 checkout-2", "a retry's title says no more")
        self.assertEqual(label(13, "checkout-flow", "Checkout flow"), 'PRD 13 checkout-flow "Checkout flow"')
        self.assertEqual(label(14, "prd-2026", "2026"), 'PRD 14 prd-2026 "2026"')


if __name__ == "__main__":
    unittest.main()
