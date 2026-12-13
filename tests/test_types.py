# pyright: basic
"""pyright: strict and clean, the Backend seam checked, few explained ignores, no runtime dependencies, and nothing
changed on disk or on the wire by adding types: the hrnsd from before them and today's run on one database."""

import json
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
import unittest
from io import BytesIO
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import COMMIT_AND_DONE, ROOT, Harness, commit, run, same_assertions  # noqa: E402


def pyright(*paths, cwd=ROOT):
    return run(["uv", "run", "--project", str(ROOT), "pyright", *map(str, paths)], cwd=cwd)


def shape(value):
    """A JSON value's keys and types, without the values: what a reader relies on. Keys named for an agent,
    such as `lead-1`, differ from PRD to PRD only by the agent's number."""
    if isinstance(value, dict):
        return {re.sub(r"\d+", "N", key): shape(item) for key, item in sorted(value.items())}
    if isinstance(value, list):
        return [shape(value[0])] if value else []
    return "number" if isinstance(value, int | float) and not isinstance(value, bool) else type(value).__name__


def with_names(wire):
    """The replies from before PRD-14 as PRD-14 changes them, for PRDs whose titles are already slugs: each PRD's
    `slug`, a last column of `prd list` with it, and `PRD 1 first` where `prd show` began `PRD 1 "first"`."""
    if isinstance(wire, list):
        return [with_names(item) for item in wire]
    if not isinstance(wire, dict):
        return wire
    named = {key: with_names(item) for key, item in wire.items()}
    if "title" in wire and "worked" in wire:
        named["slug"] = wire["title"]
    return named


def named_wire(old):
    new = with_names(old)
    listing = new["prd.list"]["result"]
    listing["text"] = "\n".join(f"{line}\t{line.split(chr(9))[2]}" for line in listing["text"].splitlines())
    shown = new["prd.show"]["result"]
    first, rest = shown["text"].split("\n", 1)  # the rest holds the report, as the old hrnsd wrote it
    shown["text"] = re.sub(r'^PRD (\d+) "([a-z]+)"', r"PRD \1 \2", first) + "\n" + rest
    return new


class Checker(unittest.TestCase):
    def test_strict_and_clean(self):
        config = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["pyright"]
        self.assertEqual(config["typeCheckingMode"], "strict")
        self.assertEqual(config["pythonVersion"], "3.11")
        self.assertEqual(set(config["include"]), {"hrns", "tests"})
        for path in (ROOT / "hrns").rglob("*.py"):
            self.assertNotIn("pyright: basic", path.read_text(), f"{path} is not strict")
        for path in (ROOT / "tests").glob("*.py"):
            self.assertIn("# pyright: basic", path.read_text().splitlines()[:2], f"{path} is not in basic mode")
        checked = pyright()
        self.assertEqual(checked.returncode, 0, checked.stdout)
        self.assertIn("0 errors, 0 warnings, 0 informations", checked.stdout)
        self.assertRegex(checked.stdout, r"0 errors, 0 warnings")

    def test_no_change_in_behaviour(self):
        """PRD-09's commits changed no assertion of the suite before them; the suite passing is the rest."""
        before = commit("PRD-11: agent numbers")
        after = commit("PRD-09:")
        self.assertTrue(before and after)
        same_assertions(self, before, after)

    def test_the_seam_is_checked(self):
        folder = Path(tempfile.mkdtemp(prefix="hrns-seam-"))
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        shutil.copy(ROOT / "tests" / "other_backend.py", folder / "other_backend.py")
        (folder / "good.py").write_text(
            "from hrns.backends import Backend\nfrom other_backend import Other\n\nbackend: Backend = Other()\n"
        )
        (folder / "bad.py").write_text(
            "from hrns.backends import Backend\nfrom hrns.backends.claude import Claude\n\n\n"
            "class Wrong(Claude):\n"
            "    def parse(self, line: str) -> list[str]:\n"
            "        return [line]\n\n\n"
            "backend: Backend = Wrong()\n"
        )
        (folder / "pyrightconfig.json").write_text(
            json.dumps({"typeCheckingMode": "strict", "pythonVersion": "3.11", "extraPaths": [str(ROOT)]})
        )
        good = pyright(folder / "good.py", cwd=folder)
        self.assertEqual(good.returncode, 0, good.stdout)
        bad = pyright(folder / "bad.py", cwd=folder)
        self.assertNotEqual(bad.returncode, 0, bad.stdout)
        self.assertIn('"Wrong" is incompatible with protocol "Backend"', bad.stdout)
        self.assertIn('"parse" is an incompatible type', bad.stdout)

    def test_ignores_are_rare_and_explained(self):
        found = []
        for path in (ROOT / "hrns").rglob("*.py"):
            for number, line in enumerate(path.read_text().splitlines(), 1):
                where = f"{path.relative_to(ROOT)}:{number}"
                if re.search(r"#\s*type:\s*ignore", line):
                    found.append(where)
                    self.assertRegex(line, r"#\s*type:\s*ignore\[[\w-]+\]\s+#\s*\S.{3,}", f"{where}: no rule or reason")
                if re.search(r"#\s*pyright:\s*ignore", line):
                    found.append(where)
                    self.assertRegex(line, r"#\s*pyright:\s*ignore\[\w+\]\s+#\s*\S.{3,}", f"{where}: no rule or reason")
                if re.search(r"\bcast\(", line):
                    found.append(where)
                    self.assertRegex(line, r"\bcast\(.*#\s*\S.{3,}", f"{where}: a cast without a reason")
        self.assertLessEqual(len(found), 10, found)


class Install(unittest.TestCase):
    def test_no_new_runtime_dependencies(self):
        project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
        self.assertEqual(project["dependencies"], [])
        folder = Path(tempfile.mkdtemp(prefix="hrns-nodev-"))
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        venv = folder / "venv"
        self.assertEqual(run(["uv", "venv", "-q", str(venv)]).returncode, 0)
        python = str(venv / "bin" / "python")
        installed = run(["uv", "pip", "install", "-q", "--python", python, str(ROOT)])
        self.assertEqual(installed.returncode, 0, installed.stderr)
        imported = run([python, "-c", "import hrns.server, hrns.cli; print('ok')"], cwd=folder)
        self.assertEqual((imported.returncode, imported.stdout.strip()), (0, "ok"), imported.stderr)
        listed = run(["uv", "pip", "list", "--python", python], cwd=folder).stdout.lower()
        for dev in ("pyright", "ruff", "pytest", "typing-extensions"):
            self.assertNotIn(dev, listed, "a dev dependency is not needed to run Hrns")


class Unchanged(Harness):
    """The hrnsd of the commit before this PRD, and today's, on one database."""

    def old_code(self):
        """The hrns package as it was at the last PRD-11 commit, before any annotation."""
        before = commit("PRD-11: agent numbers")
        archive = subprocess.run(["git", "archive", before, "hrns"], cwd=ROOT, capture_output=True, check=True)
        folder = self.tmp / "old"
        with tarfile.open(fileobj=BytesIO(archive.stdout)) as tar:
            tar.extractall(folder, filter="data")
        return folder

    def raw(self, op, args=None):
        """One request on the socket, and its reply line as JSON: the wire, not the CLI."""
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.connect(self.env["HRNS_SOCKET"])
            sock.sendall((json.dumps({"op": op, "args": args or {}}) + "\n").encode())
            return json.loads(sock.makefile("r", encoding="utf-8").readline())

    def exchange(self, prd):
        return {
            "project.list": self.raw("project.list"),
            "prd.list": self.raw("prd.list", {"project": "shop"}),
            "prd.show": self.raw("prd.show", {"id": prd}),
            "nothing": self.raw("prd.show", {"id": 999}),
            "unknown": self.raw("no.such.op"),
        }

    def test_unchanged_on_disk_and_on_the_wire(self):
        old = self.old_code()
        self.assertNotIn("PrdSettings", (old / "hrns" / "server.py").read_text(), "the code from before PRD-09")
        resets = (time.time() + 3600, time.time() + 5 * 86400)  # fixed, so both servers show the same times
        self.usage.answer = lambda now: (10.0, resets[0], 20.0, resets[1])
        self.plan(COMMIT_AND_DONE)
        self.start_server({"PYTHONPATH": str(old)})
        repo = self.project("shop")
        first = self.add_prd("shop", "first")
        self.assertEqual(self.wait_prd(first)["outcome"], "delivered")
        old_report = self.report(first)
        old_wire = self.exchange(first)
        self.stop_server()

        self.start_server()  # today's hrnsd, on the database the old one wrote
        new_wire = self.exchange(first)
        self.maxDiff = None
        self.assertEqual(
            new_wire, named_wire(old_wire), "the same replies, byte for byte as JSON, but for PRD-14's names"
        )
        self.assertEqual(self.raw("prd.show", {"id": first})["result"]["report"], old_report)
        second = self.add_prd("shop", "second")
        self.assertEqual(self.wait_prd(second)["outcome"], "delivered")
        new_report = self.report(second)
        added = {  # PRD-14's slug, PRD-18's models requested and each agent's models with their turns, and
            # PRD-19's cost, which only an agent that prices its turns (pi) reports
            "slug": "",
            "model_requested": None,
            "worker_model_requested": None,
            "worker_model": None,  # no worker ran, and none was asked for
            "agents": [{**a, "models": [{"model": "", "turns": 0}], "cost": None} for a in old_report["agents"]],
            "cost": None,
        }
        self.assertEqual(
            shape(new_report), shape({**old_report, **added}), "report.json has the same keys and types, and the new"
        )
        self.assertEqual(
            (repo / ".hrns" / "reports" / f"prd-{second}.json").read_text(),
            json.dumps(new_report, indent=2, sort_keys=True),
        )
        columns = {
            table: [row[1] for row in self.db().execute(f"PRAGMA table_info({table})")]
            for table in ("projects", "prds", "agents", "turns", "usage", "checks", "events")
        }
        self.stop_server()
        self.start_server({"PYTHONPATH": str(old)})  # and the old hrnsd reads what today's wrote
        self.assertEqual(self.raw("prd.show", {"id": second})["result"]["report"], new_report)
        self.assertEqual(
            {t: [row[1] for row in self.db().execute(f"PRAGMA table_info({t})")] for t in columns}, columns
        )


if __name__ == "__main__":
    unittest.main()
