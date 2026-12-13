# pyright: basic
"""`make build` and `make clean`, in a fresh clone of this repository; and hrns run from its installed wheel alone."""

import json
import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import ROOT, Clone, Harness, run  # noqa: E402

FAKE_PI = Path(__file__).resolve().parent / "fake_pi.py"
DONE = "date +%s%N >> f.txt && git add -A && git commit -qm f && hrns done ok"


def data_files(package: Path) -> list[str]:
    """The files of a package that aren't Python: what package data has to carry."""
    return sorted(
        str(path.relative_to(package))
        for path in package.rglob("*")
        if path.is_file() and path.suffix not in (".py", ".pyc") and "__pycache__" not in path.parts
    )


def install(source: Path, into: Path) -> Path:
    """Build a wheel from a source tree and install it in a new venv under `into`. Returns the venv's bin folder."""
    built = run(["uv", "build", "-q", "--wheel", "--out-dir", str(into / "dist")], cwd=source)
    assert built.returncode == 0, built.stdout + built.stderr
    venv = into / "venv"
    made = run(["uv", "venv", "-q", str(venv)], cwd=into)
    assert made.returncode == 0, made.stderr
    wheel = next((into / "dist").glob("hrns-*.whl"))
    installed = run(["uv", "pip", "install", "-q", "--python", str(venv / "bin" / "python"), str(wheel)], cwd=into)
    assert installed.returncode == 0, installed.stderr
    return venv / "bin"


class Make(Clone):
    def test_package_builds_and_runs(self):
        built = self.make("build")
        self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
        self.assertIn("make build: the wheel installs; hrns and hrnsd start; the briefs ship", built.stdout)
        wheels = list((self.repo / "dist").glob("hrns-*.whl"))
        self.assertEqual(len(wheels), 1)
        self.assertTrue(list((self.repo / "dist").glob("hrns-*.tar.gz")))
        venv = self.repo.parent / "venv"
        self.assertEqual(run(["uv", "venv", "-q", str(venv)]).returncode, 0)
        installed = run(["uv", "pip", "install", "-q", "--python", str(venv / "bin" / "python"), str(wheels[0])])
        self.assertEqual(installed.returncode, 0, installed.stderr)
        for command in ("hrns", "hrnsd"):
            shown = run([str(venv / "bin" / command), "--help"], cwd=venv)
            self.assertEqual(shown.returncode, 0, shown.stderr)
            self.assertIn("usage", shown.stdout.lower())
        files = run(
            [
                str(venv / "bin" / "python"),
                "-c",
                "import pathlib, hrns; b = pathlib.Path(hrns.__file__).parent / 'briefs'; "
                "print('\\n'.join(sorted(str(p.relative_to(b)) for p in b.rglob('*.md'))))",
            ],
            cwd=venv,
        )
        shipped = sorted(str(p.relative_to(ROOT / "hrns" / "briefs")) for p in (ROOT / "hrns" / "briefs").rglob("*.md"))
        self.assertEqual(files.stdout.split(), shipped)
        self.assertTrue(any(name.startswith("variants/") for name in shipped))
        # Every file of the package that isn't Python ships, not only the briefs: a new one that pyproject.toml's
        # package data leaves out fails here.
        tracked = run(["git", "ls-files", "hrns"], cwd=self.repo).stdout.split()
        wanted = sorted(str(Path(name).relative_to("hrns")) for name in tracked if not name.endswith(".py"))
        package = run([str(venv / "bin" / "python"), "-c", "import hrns; print(hrns.__file__)"], cwd=venv)
        self.assertEqual(data_files(Path(package.stdout.strip()).parent), wanted)

    def test_clean_is_safe(self):
        kept = [
            ".venv/marker",
            "bench/rust-hello-windows/20261211-130540-d195d9.json",
            "build/prd-run-1/repo/README.md",
        ]
        removed = [
            "dist/hrns-0.2.0-py3-none-any.whl",
            "build/lib/hrns/cli.py",
            "build/bdist.linux-x86_64/wheel/x",
            "hrns.egg-info/PKG-INFO",
            "hrns/__pycache__/cli.cpython-312.pyc",
            ".ruff_cache/x",
            ".pytest_cache/x",
        ]
        for name in kept + removed:
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("x")
        cleaned = self.make("clean")
        self.assertEqual(cleaned.returncode, 0, cleaned.stderr)
        for name in kept:
            self.assertTrue((self.repo / name).exists(), f"{name} was removed")
        for name in removed:
            self.assertFalse((self.repo / name).exists(), f"{name} was left")
        for top in ("dist", "build/lib", "hrns.egg-info", ".ruff_cache", ".pytest_cache"):
            self.assertIn(f"removing {top}", cleaned.stdout, "it lists what it removes")
        self.assertTrue((self.repo / "build").is_dir())


class Installed(Harness):
    """hrns from its installed wheel alone: hrnsd, the CLI, the agents' `hrns` and their hooks, run outside the
    checkout with nothing from it on the path. The wheel is built from the working tree, as the rest of the suite
    tests it, in a copy so the build leaves nothing in the repository."""

    bin: Path | None = None

    def hrns(self, *args, env=None, timeout=60, input=None):
        if self.bin is None:
            return super().hrns(*args, env=env, timeout=timeout, input=input)
        return subprocess.run(
            [str(self.bin / "hrns"), *args],
            env={**self.env, **(env or {})},
            capture_output=True,
            text=True,
            timeout=timeout,
            cwd=self.tmp,
            input=input,
        )

    def test_prd_runs_from_the_installed_wheel(self):
        source = self.tmp / "source"
        listed = run(["git", "ls-files", "-z", "-co", "--exclude-standard"]).stdout.split("\0")
        for name in filter(None, listed):
            if (ROOT / name).is_file():
                (source / name).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(ROOT / name, source / name)
        self.bin = install(source, self.tmp / "wheel")
        shutil.rmtree(source)
        self.env.pop("PYTHONPATH", None)
        self.env["PATH"] = os.pathsep.join(p for p in self.env["PATH"].split(os.pathsep) if not p.startswith(str(ROOT)))

        self.start_server(command=[str(self.bin / "hrnsd")], config="[pacing]\nenabled = false\n")
        out = self.tmp / "seen.json"
        (self.tmp / "bin" / "pi").symlink_to(FAKE_PI)
        FAKE_PI.chmod(0o755)
        self.plan(
            r"""
import json
def turn(ctx):
    ctx.init()
    if ctx.args[:1] == ["-p"] and "--mode" in ctx.args:  # the fake pi: its hook runs from the extension it was given
        json.dump({"extensions": ctx.extensions}, open("OUT.pi", "w"))
        ctx.sh("DONE")
        ctx.result("Finished.")
        return
    settings = json.load(open(".claude/settings.local.json"))
    hook = settings["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"]
    said = ctx.sh("echo '{\"hook_event_name\": \"UserPromptSubmit\"}' | " + hook)
    wrapper = ctx.sh('cat "$(command -v hrns)"')
    json.dump({"hook": said, "wrapper": wrapper}, open("OUT", "w"))
    ctx.sh("DONE")
    ctx.result("Finished.")
""".replace("OUT", str(out)).replace("DONE", DONE)
        )
        self.project("shop")
        prd = self.add_prd("shop", "installed")
        self.assertEqual(self.wait_prd(prd, timeout=90)["state"], "delivered", self.server_log.read_text()[-3000:])

        seen = json.loads(out.read_text())
        context = json.loads(seen["hook"])["hookSpecificOutput"]["additionalContext"]
        self.assertIn("Elapsed", context, "the agent's hook reached the installed hrnsd")
        venv = self.bin.parent
        self.assertIn(str(venv), seen["wrapper"], "the agents' hrns runs the installed one")
        self.assertNotIn(str(ROOT), seen["wrapper"], "nothing reaches back into the checkout")

        # A pi project: the extension pi loads for hooks is the installed wheel's copy.
        self.project("pishop", "--agent", "pi")
        prd = self.add_prd("pishop", "installed-pi")
        self.assertEqual(self.wait_prd(prd, timeout=90)["state"], "delivered", self.server_log.read_text()[-3000:])
        (extension,) = json.loads(Path(f"{out}.pi").read_text())["extensions"]
        self.assertTrue(extension.startswith(str(venv)), extension)
        self.assertTrue(extension.endswith("hrns/backends/pi_hook.ts"), extension)
        self.assertTrue(Path(extension).is_file())
        hooks = [json.loads(line) for line in Path(f"{self.log}.hooks").read_text().splitlines()]
        self.assertTrue(any("pi: not metered" in hook["text"] for hook in hooks), hooks)


if __name__ == "__main__":
    unittest.main()
