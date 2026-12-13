# pyright: basic
"""The configuration file: started from, checked, reloaded, edited by `project add`, and written on first start."""

import json
import re
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import Harness, old_database  # noqa: E402

OPUS, SONNET = "claude-opus-5-5", "claude-sonnet-5-5"


def models(calls):
    return [
        (
            call["role"],
            call["args"][call["args"].index("--model") + 1] if "--model" in call["args"] else None,
            call["args"][call["args"].index("--effort") + 1],
        )
        for call in calls
    ]


def shown(text, project):
    """The settings `config show` lists for a project, as {key: (value, source)}."""
    block = text.split(f"[projects.{project}]\n")[1].split("\n\n")[0]
    found = {}
    for line in block.splitlines():
        match = re.match(r"(\w+) = (.*?)    # (.*)$", line)
        found[match[1]] = (json.loads(match[2]), match[3])  # pyright: ignore[reportOptionalSubscript]  # every line of `config show` matches
    return found


class File(Harness):
    def test_start_from_the_file(self):
        shop, blog = self.make_repo("shop"), self.make_repo("blog")
        self.config_file.write_text(f"""[account]
max_agents = 4

[defaults]
model = "{OPUS}"
workers = 2

[projects.shop]
repo = "{shop}"
priority = 1

[projects.blog]
repo = "{blog}"
worker_model = "{OPUS}"
effort = "medium"
""")
        self.start_server()
        listing = self.hrns_ok("project", "list")
        self.assertIn("shop", listing)
        self.assertIn("blog", listing)
        show = self.hrns_ok("config", "show")
        self.assertIn("max_agents = 4    # file", show)
        self.assertIn("weekly_cap = 100    # built-in default", show)
        shop_settings, blog_settings = shown(show, "shop"), shown(show, "blog")
        self.assertEqual(shop_settings["priority"], (1, "project"))
        self.assertEqual(shop_settings["model"], (OPUS, "defaults"))
        self.assertEqual(shop_settings["workers"], (2, "defaults"))
        self.assertEqual(shop_settings["rounds"], (2, "built-in default"))
        self.assertEqual(shop_settings["worker_model"], (OPUS, "defaults, as model"))
        self.assertEqual(shop_settings["repo"], (str(shop), "project"))
        self.assertEqual(blog_settings["worker_model"], (OPUS, "project"))
        self.assertEqual(blog_settings["effort"], ("medium", "project"))
        self.assertEqual(blog_settings["worker_effort"], ("medium", "project, as effort"))

    def test_rejected_at_start(self):
        self.config_file.write_text('[account]\nmax_agents = 4\n\n[defaults]\nmodle = "x"\n')
        server = subprocess.Popen(
            [sys.executable, "-m", "hrns.server"],
            env=self.env,
            cwd=self.tmp,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        out, _ = server.communicate(timeout=30)
        self.assertNotEqual(server.returncode, 0)
        self.assertIn("line 5", out)
        self.assertIn("unknown key modle in [defaults]", out)
        self.assertEqual(self.hrns("status").returncode, 3, "nothing is listening")

    def test_rejected_on_reload(self):
        self.start_server(config="max_agents = 3\n")
        before = self.hrns_ok("config", "show")
        self.config_file.write_text(
            self.config_file.read_text().replace("max_agents = 3", "max_agents = 0")
            + '\n[defaults]\neffort = "extreme"\n'
        )
        result = self.hrns("config", "reload")
        self.assertEqual(result.returncode, 1)
        self.assertRegex(result.stderr, r"line \d+: max_agents = 0 in \[account\] must be at least 1")
        self.assertIn("previous settings stay", result.stderr)
        self.assertEqual(self.hrns_ok("config", "show"), before)
        self.assertIn("max_agents = 3    # file", before)
        check = self.hrns("config", "check")
        self.assertEqual(check.returncode, 1)
        self.assertIn("max_agents = 0", check.stderr)

    def test_reload_applies_to_new_work_only(self):
        reloaded, release = self.tmp / "reloaded", self.tmp / "release"
        self.start_server()
        self.plan(f"""
import os, time
def wait_for(path):
    for _ in range(300):
        if os.path.exists(path):
            return
        time.sleep(0.1)
def turn(ctx):
    ctx.init()
    if ctx.role == "worker":
        if "first" in ctx.prompt:
            wait_for("{release}")
        name = "first" if "first" in ctx.prompt else "second"
        ctx.sh(f"echo {{name}} > {{name}}.txt && git add -A && git commit -qm {{name}}")
        ctx.result("Wrote " + name)
        return
    if ctx.n == 1:
        ctx.sh("hrns spawn 'the first part'")
        wait_for("{reloaded}")
        ctx.sh("hrns spawn 'the second part'")
        ctx.result("Waiting.")
        return
    if ctx.sh("hrns workers").count("finished") == 2:
        ctx.sh("hrns done ok")
    ctx.result("Turn over.")
""")
        self.project("shop", "--worker-model", SONNET)
        prd = self.add_prd("shop", "split")
        self.wait_for(lambda: self.calls("worker"))
        self.set_config("projects.shop", "worker_model", OPUS)
        reloaded.touch()
        self.wait_for(lambda: len(self.calls("worker")) == 2)
        release.touch()
        self.assertEqual(self.wait_prd(prd)["outcome"], "delivered")
        first, second = self.calls("worker")
        self.assertIn("first", first["args"][-1])
        self.assertEqual(models([first, second]), [("worker", SONNET, "high"), ("worker", OPUS, "high")])
        rows = self.db().execute("SELECT model FROM agents WHERE role='worker' ORDER BY id").fetchall()
        self.assertEqual([row["model"] for row in rows], [SONNET, OPUS])
        self.assertEqual(models(self.calls("lead"))[0], ("lead", None, "high"), "the lead keeps its model")

    def test_remove_a_project(self):
        self.start_server()
        self.plan("""
import time
def turn(ctx):
    ctx.init()
    time.sleep(30)
""")
        self.project("idle")
        self.project("busy")
        prd = self.add_prd("busy", "long")
        self.wait_for(lambda: self.calls("lead"))
        text = self.config_file.read_text()
        without_idle = re.sub(r"\n\[projects\.idle\]\n[^\[]*", "\n", text)
        self.config_file.write_text(without_idle)
        self.hrns_ok("config", "reload")
        listing = self.hrns_ok("project", "list")
        self.assertNotIn("idle", listing)
        self.assertIn("busy", listing)
        self.config_file.write_text(re.sub(r"\n\[projects\.busy\]\n[^\[]*", "\n", without_idle))
        result = self.hrns("config", "reload")
        self.assertEqual(result.returncode, 1)
        self.assertIn(f"cannot remove project busy: PRD {prd} is running", result.stderr)
        self.assertIn("busy", self.hrns_ok("project", "list"))
        self.assertTrue((self.tmp / "idle" / ".git").exists(), "the repository is kept")
        self.hrns_ok("prd", "stop", str(prd))

    def test_add_keeps_the_file(self):
        original = (
            f'# My Hrns settings\n[account]\nnotify = "{self.notify_cmd}"   # tell me\nmax_agents = 4\n\n'
            '[defaults]\n# Opus leads everything\nmodel = "claude-opus-5-5"\n'
            '    effort   =   "medium"   # spaced oddly on purpose'
        )
        self.config_file.write_text(original)
        self.start_server()
        repo = self.make_repo("shop")
        self.hrns_ok("project", "add", "shop", "--repo", str(repo), "--priority", "2")
        text = self.config_file.read_text()
        self.assertTrue(text.startswith(original), "every existing byte is kept")
        self.assertIn(f'[projects.shop]\nrepo = "{repo}"\npriority = 2\n', text[len(original) :])
        self.assertIn("shop", self.hrns_ok("project", "list"))
        settings = shown(self.hrns_ok("config", "show"), "shop")
        self.assertEqual(settings["priority"], (2, "project"))
        self.assertEqual(settings["model"], (OPUS, "defaults"))
        self.hrns_ok("config", "check")

    def test_first_start_writes_the_file(self):
        alpha, beta = self.make_repo("alpha"), self.make_repo("beta")
        old_database(
            self.home / "hrns.db",
            projects=[
                ("alpha", str(alpha), "main", OPUS, "medium", 2, 5.0, 1, 3, "pause"),
                ("beta", str(beta), "main", SONNET, "high", 3, 12.0, 2, 0, "continue"),
            ],
        )
        db = self.db()
        db.execute("INSERT INTO settings(key,value) VALUES('max_agents','4')")
        db.commit()
        self.assertFalse(self.config_file.exists())
        self.start_server(write_config=False)
        self.assertTrue(self.config_file.exists())
        show = self.hrns_ok("config", "show")
        self.assertIn("max_agents = 4    # file", show)
        expected = {
            "alpha": {
                "model": OPUS,
                "effort": "medium",
                "workers": 2,
                "hours": 5,
                "rounds": 1,
                "priority": 3,
                "on_failure": "pause",
                "branch": "main",
                "repo": str(alpha),
                "agent": "claude",
            },
            "beta": {
                "model": SONNET,
                "effort": "high",
                "workers": 3,
                "hours": 12,
                "rounds": 2,
                "priority": 0,
                "on_failure": "continue",
                "branch": "main",
                "repo": str(beta),
                "agent": "claude",
            },
        }
        for name, settings in expected.items():
            found = shown(show, name)
            for key, value in settings.items():
                self.assertEqual(found[key], (value, "project"), f"{name}.{key}")
        self.assertNotIn(
            "model",
            [row[1] for row in self.db().execute("PRAGMA table_info(projects)")],
            "settings are no longer stored in the database",
        )


if __name__ == "__main__":
    unittest.main()
