# pyright: basic
"""PRD-12: a public release, built from an allowlist. One test per acceptance check.

Checks 1 to 12 drive release/release.py in a small private repository made here, with a fake public repository
named by HRNS_PUBLIC_DIR; never ../hrns-public. Checks 13 to 16 stage this repository's own HEAD, in a clone."""

import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import ROOT, Clone, run  # noqa: E402

IDENTITY = ["-c", "user.name=someone", "-c", "user.email=someone@example.com"]
PRIVATE_REMOTE = "git@github.com:someone/private-thing.git"
PUBLIC_REMOTE = "git@github.com:ccollicutt/hrns.git"
PRIVATE_WORD = "Zorblax"  # a stand-in for a private name, in release/deny

PYPROJECT = """\
[project]
name = "app"
version = "1.2.3"
requires-python = ">=3.11"
authors = [{ name = "curtis", email = "curtis@serverascode.com" }]
dependencies = []

[tool.uv]
package = false
"""
PUBLIC_MAKEFILE = "check:\n\tpython3 -c 'import app'\n"
MANIFEST = "# the fake release\napp.py\nhelper.py\nREADME.md\npyproject.toml\ntests/**\n"


def git(*args, cwd):
    result = run(["git", *IDENTITY, *args], cwd=cwd)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


@pytest.mark.slow
class Release(unittest.TestCase):
    """A private repository with release/ and tools/check_leaks.py from this one, and an empty public one."""

    def setUp(self):
        if not (ROOT / "release" / "release.py").is_file():
            self.skipTest("the public repository has no release/")
        self.tmp = Path(tempfile.mkdtemp(prefix="hrns-release-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.private = self.tmp / "private"
        self.public = self.tmp / "public"
        files = {
            "app.py": "import helper\n\nprint(helper.NAME)\n",
            "helper.py": 'NAME = "app"\n',
            "README.md": "# app\n\nA small app.\n",
            "notes.md": f"Private notes about {PRIVATE_WORD}.\n",
            "pyproject.toml": PYPROJECT,
            "tests/test_app.py": 'TOKEN = "fake-0123456789abcdef"\n',
            ".gitignore": ".envrc\nbuild/\n.venv/\n",
            "release/manifest": MANIFEST,
            "release/deny": f"# private words\n{PRIVATE_WORD}\nre:secret-box-[0-9]+\n",
            "release/log": "",
            "release/public/Makefile": PUBLIC_MAKEFILE,
            "release/public/.gitignore": ".venv/\n",
        }
        for name, text in files.items():
            self.write(name, text)
        for name in ("release/release.py", "tools/check_leaks.py"):
            (self.private / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ROOT / name, self.private / name)
        self.write(".envrc", "export BOX_HOST=hidden-box-42\n")
        self.write("untracked.txt", "not committed\n")
        git("init", "-q", "-b", "main", cwd=self.private)
        git("remote", "add", "origin", PRIVATE_REMOTE, cwd=self.private)
        self.commit("first")
        self.public.mkdir()
        git("init", "-q", "-b", "main", cwd=self.public)
        git("config", "user.name", "curtis", cwd=self.public)
        git("config", "user.email", "curtis@serverascode.com", cwd=self.public)
        git("remote", "add", "origin", PUBLIC_REMOTE, cwd=self.public)

    def write(self, name, text, root=None):
        path = (root or self.private) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(text, bytes):
            path.write_bytes(text)
        else:
            path.write_text(text)

    def commit(self, message, root=None):
        root = root or self.private
        git("add", "-A", cwd=root)
        git("commit", "-q", "--allow-empty", "-m", message, cwd=root)

    def release(self, *args):
        env = {"HRNS_PUBLIC_DIR": str(self.public)}
        result = run([sys.executable, "release/release.py", *args], cwd=self.private, env=env)
        return result, result.stdout + result.stderr

    def stage(self):
        return self.private / "build" / "release" / "stage"

    def staged(self):
        return files(self.stage())

    def fails(self, *args):
        result, output = self.release(*args)
        self.assertNotEqual(result.returncode, 0, output)
        return output

    def passes(self, *args):
        result, output = self.release(*args)
        self.assertEqual(result.returncode, 0, output)
        return output

    def public_state(self):
        head = run(["git", "rev-parse", "-q", "--verify", "HEAD"], cwd=self.public).stdout.strip()
        return head, files(self.public), (self.public / ".git" / "config").read_text()

    # 1
    def test_only_listed_files_go(self):
        self.passes("--stage")
        staged = self.staged()
        self.assertEqual(
            staged,
            {".gitignore", "Makefile", "README.md", "app.py", "helper.py", "pyproject.toml", "tests/test_app.py"},
        )
        for missing in ("notes.md", "untracked.txt", ".envrc", "release/manifest", "tools/check_leaks.py"):
            self.assertNotIn(missing, staged)

    # 2
    def test_uncommitted_work_does_not_go(self):
        self.write("README.md", "# app\n\nChanged, not committed.\n")
        output = self.fails("--stage")
        self.assertIn("commit or stash first; releases are built from commits", output)

    # 3
    def test_a_dead_manifest_line_fails(self):
        self.write("release/manifest", MANIFEST + "renamed.py\n")
        self.commit("list a file that isn't there")
        output = self.fails("--stage")
        self.assertIn("line 7: renamed.py", output)

    # 4
    def test_private_words_are_caught_quietly(self):
        self.write("README.md", f"# app\n\nOnce part of {PRIVATE_WORD.lower()}.\n")
        self.commit("a private word")
        output = self.fails("--stage")
        self.assertIn("README.md:3: deny line 2", output)
        self.assertNotIn(PRIVATE_WORD.lower(), output.lower())

    # 5
    def test_secrets_are_caught(self):
        leaks = {
            "an Anthropic key": "sk-ant-" + "a1" * 20,
            "a GitHub token": "ghp_" + "b2" * 18,
            "a private key": "-----BEGIN " + "RSA PRIVATE KEY-----",
            "the value of BOX_HOST from .envrc": "hidden-box-42",
            "IP address": ".".join(["10", "1", "2", "3"]),
            "a local path under a home folder": "/" + "home/alice/code",
        }
        for kind, text in leaks.items():
            with self.subTest(kind=kind):
                self.write("helper.py", f'NAME = "app"\nVALUE = "{text}"\n')
                self.commit(kind)
                output = self.fails("--stage")
                self.assertEqual(output.count("helper.py:2: "), 1, output)
                self.assertIn(f"helper.py:2: {kind}", output)
                self.assertIn("1 possible leak(s)", output)
        self.write("helper.py", 'NAME = "app"\n')
        self.commit("no leak")
        self.passes("--stage")
        self.assertIn("fake-", (self.stage() / "tests" / "test_app.py").read_text(), "a fake- token passes")

    # 6
    def test_binaries_are_caught(self):
        self.write("tests/data.bin", b"\x00\x01\x02binary")
        self.commit("a binary")
        self.assertIn("tests/data.bin: a binary file", self.fails("--stage"))
        self.write("release/manifest", MANIFEST + "binary:tests/data.bin\n")
        self.commit("list the binary")
        self.passes("--stage")

    # 7
    def test_it_runs_alone(self):
        before = self.public_state()
        self.write("release/manifest", MANIFEST.replace("helper.py\n", ""))
        self.commit("leave helper.py out")
        output = self.fails()
        self.assertIn("5 check alone: make --no-print-directory failed", output)
        self.assertIn("make --no-print-directory check", output)
        self.assertEqual(self.public_state(), before)

    def test_code_that_passed_alone_is_not_checked_again(self):
        check = "make --no-print-directory check"
        self.assertIn(check, self.passes("--stage"))
        self.commit("a change to a private file only")
        again = self.passes("--stage")
        self.assertIn("already passed step 5", again)
        self.assertNotIn(check, again)
        self.assertIn(check, self.passes("--stage", "--recheck"))
        self.write("README.md", "# app\n\nChanged.\n")
        self.commit("a change to the docs only")
        self.assertNotIn(check, self.passes("--stage"))
        self.write("helper.py", (self.private / "helper.py").read_text() + "\n# changed\n")
        self.commit("a change to the code")
        self.assertIn(check, self.passes("--stage"))

    # 8
    def test_shared_history_is_refused(self):
        shutil.rmtree(self.public)
        git("clone", "-q", str(self.private), str(self.public), cwd=self.tmp)
        git("config", "user.name", "curtis", cwd=self.public)
        git("config", "user.email", "curtis@serverascode.com", cwd=self.public)
        before = self.public_state()
        output = self.fails()
        self.assertIn("shares its history", output)
        self.assertEqual(self.public_state(), before)

    # 9
    def test_the_wrong_identity_is_refused(self):
        git("config", "--unset", "user.email", cwd=self.public)
        self.assertIn("user.email", self.fails())
        git("config", "user.email", "someone@example.com", cwd=self.public)
        output = self.fails()
        self.assertIn("'someone@example.com'", output)
        self.assertIn("'curtis@serverascode.com'", output)

    # 10
    def test_a_wrong_remote_is_refused(self):
        git("remote", "set-url", "origin", "https://github.com/someone/else.git", cwd=self.public)
        self.assertIn("not github.com/ccollicutt/hrns", self.fails())
        git("remote", "set-url", "origin", "https://github.com/ccollicutt/hrns", cwd=self.public)
        git("remote", "add", "mirror", "ssh://git@github.com/someone/private-thing", cwd=self.public)
        self.assertIn("remote mirror", self.fails())
        git("remote", "remove", "mirror", cwd=self.public)
        self.passes()

    # 11
    def test_sync_is_exact_and_nothing_is_committed(self):
        self.write("old.txt", "from an earlier release\n", root=self.public)
        self.commit("an earlier release", root=self.public)
        head, _, config = self.public_state()
        output = self.passes()
        self.assertIn("Nothing is committed", output)
        self.assertIn("D old.txt", output)
        self.assertEqual(files(self.public), self.staged())
        for name in self.staged():
            self.assertEqual((self.public / name).read_bytes(), (self.stage() / name).read_bytes(), name)
        self.assertEqual(self.public_state()[0], head, "HEAD hasn't moved")
        self.assertEqual(self.public_state()[2], config, ".git is untouched")

        self.commit("release 1", root=self.public)
        self.passes("--log")
        self.write("release/manifest", MANIFEST.replace("README.md\n", ""))
        self.commit("README.md stays private")
        self.passes()
        self.assertNotIn("README.md", files(self.public))
        self.assertEqual(files(self.public), self.staged())

    # 12
    def test_public_commits_are_not_lost(self):
        self.passes()
        self.commit("release 1", root=self.public)
        self.passes("--log")
        logged = (self.private / "release" / "log").read_text().split()
        self.assertEqual(logged[1], "1.2.3")
        self.assertEqual(logged[2], git("rev-parse", "HEAD", cwd=self.private))
        self.assertEqual(logged[3], git("rev-parse", "HEAD", cwd=self.public))
        self.commit("log release 1")
        self.assertNotIn("warning", self.passes())
        git("checkout", "-q", "--", ".", cwd=self.public)
        self.write("README.md", "# app\n\nFixed in public.\n", root=self.public)
        self.commit("Fix a typo by hand", root=self.public)
        output = self.passes()
        self.assertIn("warning", output)
        self.assertIn("Fix a typo by hand", output)


def files(folder):
    return {
        path.relative_to(folder).as_posix()
        for path in folder.rglob("*")
        if path.is_file() and not {".git", ".venv"} & set(path.relative_to(folder).parts)
    }


class RealRelease(Clone):
    """This repository's HEAD, staged as a release, in a clone. Skipped in the public repository, which has no
    release/ folder."""

    def setUp(self):
        if not (ROOT / "release" / "release.py").is_file():
            self.skipTest("the public repository has no release/")
        super().setUp()

    # 13, 14, 15
    @pytest.mark.slow
    def test_the_real_release_stages_clean(self):
        env = {"HRNS_RELEASE_CHECK_ADDOPTS": "tests/unit", "HRNS_PUBLIC_DIR": str(self.repo.parent / "none")}
        result = run([sys.executable, "release/release.py", "--stage"], cwd=self.repo, env=env, timeout=1800)
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, output)
        self.assertIn("make check: lint, format, typecheck and test passed", output)
        stage = self.repo / "build" / "release" / "stage"
        staged = files(stage)
        for name in ("Makefile", ".gitignore", "LICENSE", "README.md", "hrns/cli.py"):
            self.assertIn(name, staged)
        self.assertNotIn("tools/check_leaks.py", staged)
        for name in staged:
            self.assertFalse(name.startswith(("prds/", "release/", "benchmarks/", "docs/")), name)

        mentions = [
            f"{name}:{number}"
            for name in staged
            if not name.endswith(".lock")
            for number, line in enumerate((stage / name).read_text(errors="replace").splitlines(), 1)
            if re.search(r"\bmere\b", line, re.IGNORECASE)
        ]
        self.assertEqual(mentions, [])

        self.assertTrue((stage / "LICENSE").read_text().startswith("MIT License"))
        built = run(["uv", "build", "--wheel", "-q", "-o", str(self.repo / "wheel")], cwd=stage)
        self.assertEqual(built.returncode, 0, built.stderr)
        with zipfile.ZipFile(next((self.repo / "wheel").glob("*.whl"))) as wheel:
            names = wheel.namelist()
            metadata = wheel.read(next(n for n in names if n.endswith(".dist-info/METADATA"))).decode()
        self.assertIn("License-Expression: MIT", metadata)
        self.assertTrue(any(n.endswith("LICENSE") for n in names), names)


# 16
def test_the_fixture_is_scrubbed():
    ids = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
    for line in (ROOT / "tests" / "fixtures" / "claude-skill-load.jsonl").read_text().splitlines():
        text = json.dumps(json.loads(line))
        assert all(found.startswith("00000000-") for found in ids.findall(text)), text
        assert all(found.startswith("msg_fixture_") for found in re.findall(r"msg_\w+", text)), text
        assert all(
            found.startswith(("toolu_fixture_", "req_fixture_")) for found in re.findall(r"(?:toolu|req)_\w+", text)
        )
        for signature in re.findall(r'"signature": "([^"]*)"', text):
            assert signature == "sig"


def test_public_makefile_lists_only_public_targets():
    text = (ROOT / "release" / "public" / "Makefile").read_text() if (ROOT / "release").is_dir() else None
    if text is None:
        pytest.skip("the public repository has no release/")
    targets = set(re.findall(r"^([a-z-]+):", text, re.MULTILINE))
    assert targets == {
        "check",
        "help",
        "install",
        "lint",
        "format",
        "fix",
        "typecheck",
        "test",
        "build",
        "clean",
    }
    help_text = subprocess.run(
        ["make", "-s", "-f", str(ROOT / "release" / "public" / "Makefile"), "help"], capture_output=True, text=True
    ).stdout
    assert all(f"make {target}" in help_text for target in targets)
