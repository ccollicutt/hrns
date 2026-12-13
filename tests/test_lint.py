# pyright: basic
"""ruff: clean, every ignore explained, no assertion changed by its fixes, and one `make check` that stops at the
first failure. `make check` runs in a fresh clone of this repository, so the working copy is never touched."""

import re
import sys
import tomllib
import unittest
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import ROOT, Clone, commit, run, same_assertions  # noqa: E402

PRIVATE = ".".join(["192", "168", "40", "12"])  # built here, so this file holds no address


class Tools(unittest.TestCase):
    def test_clean(self):
        config = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["ruff"]
        self.assertEqual(config["line-length"], 120)
        self.assertEqual(config["target-version"], "py311")
        for rule in ("E", "W", "F", "I", "B", "UP", "SIM", "S", "PGH004"):
            self.assertIn(rule, config["lint"]["select"])
        lint = run(["uv", "run", "ruff", "check"])
        self.assertEqual(lint.returncode, 0, lint.stdout + lint.stderr)
        self.assertIn("All checks passed!", lint.stdout)
        formatted = run(["uv", "run", "ruff", "format", "--check"])
        self.assertEqual(formatted.returncode, 0, formatted.stdout + formatted.stderr)
        self.assertRegex(formatted.stdout, r"\d+ files already formatted")
        make = run(["make", "--no-print-directory", "lint"])
        self.assertEqual(make.returncode, 0, make.stdout + make.stderr)

    def test_no_change_in_behaviour(self):
        """PRD-10's commits changed no assertion in the suite that was there before them. (The suite itself
        passing is the rest of this check: it is the same `uv run pytest` this test runs in.)"""
        first = commit("PRD-10: add ruff")
        last = commit("PRD-10: ruff lint")
        self.assertTrue(first and last)
        same_assertions(self, f"{first}~1", last)

    def test_every_ignore_is_explained(self):
        files = [path for folder in ("hrns", "tests", "tools", "benchmarks") for path in (ROOT / folder).rglob("*.py")]
        self.assertTrue(files)
        found = 0
        for path in files:
            for number, line in enumerate(path.read_text().splitlines(), 1):
                match = re.search(r"#\s*noqa\b(.*)$", line)
                if not match:
                    continue
                found += 1
                where = f"{path.relative_to(ROOT)}:{number}"
                rules = re.match(r":\s*([A-Z]+\d+(?:\s*,\s*[A-Z]+\d+)*)(.*)$", match[1])
                if rules is None:
                    self.fail(f"{where}: a bare noqa comment, with no rule")
                if any(rule.strip().startswith("S") for rule in rules[1].split(",")):
                    self.assertRegex(rules[2], r"^\s+#\s*\S.{3,}", f"{where}: a security ignore without a reason")
        self.assertGreater(found, 5)
        self.assertNotIn("PGH004", run(["uv", "run", "ruff", "check", "--select", "PGH004"]).stdout)


class Make(Clone):
    @pytest.mark.slow
    def test_one_command(self):
        quick = {"PYTEST_ADDOPTS": "tests/unit"}  # the test step runs the quick unit tests, not this suite again
        leaks = (self.repo / "tools" / "check_leaks.py").is_file()  # the public tree has no leak check
        passed = (
            "make check: lint, format, typecheck, test and leaks passed"
            if leaks
            else "make check: lint, format, typecheck and test passed"
        )
        clean = self.make("check", env=quick)
        self.assertEqual(clean.returncode, 0, clean.stdout + clean.stderr)
        self.assertIn(passed, clean.stdout)
        self.assertIn("0 errors, 0 warnings", clean.stdout, "the type check ran")

        clock = self.repo / "hrns" / "clock.py"
        original = clock.read_text()
        breaks = [
            ("lint", lambda: clock.write_text("import shutil\n" + original), quick),
            ("format", lambda: clock.write_text(original + "\nSPEEDS = {'fast': 2}\n"), quick),
            (
                "test",
                lambda: (self.repo / "tests" / "test_broken.py").write_text(
                    "# pyright: basic\ndef test_broken():\n    assert 1 + 1 == 3\n"
                ),
                {"PYTEST_ADDOPTS": "tests/test_broken.py"},
            ),
        ]
        if leaks:
            breaks.append(
                ("leaks", lambda: (self.repo / "notes.txt").write_text(f"the build box is {PRIVATE}\n"), quick)
            )
        for name, broken, env in breaks:
            with self.subTest(check=name):
                broken()
                result = self.make("check", env=env)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn(f"make check: {name} failed", result.stdout + result.stderr)
                self.assertNotIn(passed, result.stdout)
                run(["git", "checkout", "--quiet", "--", "."], cwd=self.repo)
                run(["git", "clean", "--quiet", "-fd", "-e", ".venv"], cwd=self.repo)


if __name__ == "__main__":
    unittest.main()
