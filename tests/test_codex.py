# pyright: basic
"""Codex as a second agent: a PRD built with it, its allowance, holds kept per agent, models and the bench."""

import json
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import ROOT, Harness, make_bench  # noqa: E402

FAKE_CODEX = Path(__file__).resolve().parent / "fake_codex.py"
sys.path.insert(0, str(Path(__file__).resolve().parent))
import fake_codex  # noqa: E402

# The check writer writes one check; the lead reads a skill and commits in its first turn, which ends without
# `hrns done`, so hrns resumes it; the second turn claims done.
RESUMED = """
def turn(ctx):
    ctx.init()
    if ctx.role == "checker":
        open("one", "w").write('#!/bin/sh\\ntest -f "$1/one.txt"\\n')
        ctx.sh("hrns checks ready one")
        ctx.result("One check.")
        return
    if ctx.n == 1:
        ctx.skill("greet")
        ctx.sh("echo 1 > one.txt && git add -A && git commit -qm one")
        ctx.result("Committed one.txt; not finished yet.")
        return
    ctx.sh("hrns done 'one.txt is there'")
    ctx.result("Finished.")
"""

# Claude's lead or Codex's (which the call shows) hits its account's limit; the other agent's lead builds. Before it
# fails, it sets what its account's next reading shows: at the limit (PRD-18).
LIMITED = """
def turn(ctx):
    ctx.init()
    codex = ctx.args[:1] == ["exec"]
    if {codex_limited} == codex:
        open({limited_file!r}, "w").write({limited_text!r})
        if codex:
            ctx.result("You've hit your usage limit. Upgrade to Pro or try again in 3 days.", error=True)
        else:
            ctx.result("You've hit your limit · resets 3am (UTC)", error=True)
        return 1
    ctx.sh("echo hi > built.txt && git add -A && git commit -qm built && hrns done 'built it'")
    ctx.result("Finished.")
"""

COMMIT_AND_DONE = """
def turn(ctx):
    ctx.init()
    ctx.sh("echo hi > built.txt && git add -A && git commit -qm built && hrns done 'built it'")
    ctx.result("Finished.")
"""


class Codex(Harness):
    def setUp(self):
        super().setUp()
        bin_dir = self.tmp / "bin"
        (bin_dir / "codex").symlink_to(FAKE_CODEX)
        FAKE_CODEX.chmod(0o755)
        codex_home = self.tmp / "codex-home"
        codex_home.mkdir()
        (codex_home / "auth.json").write_text("{}")
        self.limits_file = self.tmp / "codex-limits.json"
        self.env.update(
            {"CODEX_HOME": str(codex_home), "FAKE_CODEX_LIMITS": str(self.limits_file), "HRNS_USAGE_INTERVAL": "1"}
        )

    def codex_calls(self, role=None):
        return [call for call in self.calls(role) if call.get("program") == "codex"]

    def set_limits(self, **options):
        self.limits_file.write_text(json.dumps(fake_codex.limits(**options)))

    def hooks(self):
        path = Path(str(self.log) + ".hooks")
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def test_prd_with_codex(self):
        """A PRD built by Codex: the check writer, a skill, a resume with the first turn's thread id, the brief
        added as developer instructions, Codex's own default model (none passed), its tokens, and the hook's text
        mid-turn."""
        self.start_server()
        self.plan(RESUMED)
        repo = self.project("shop", "--agent", "codex")
        skill = repo / ".agents" / "skills" / "greet"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("---\nname: greet\ndescription: Greet.\n---\n")
        prd = self.add_prd("shop", "built-by-codex", writer=True)
        row = self.wait_prd(prd)
        self.assertEqual(row["outcome"], "delivered")
        self.assertEqual(self.calls(), self.codex_calls(), "only Codex ran")
        leads = self.codex_calls("lead")
        self.assertEqual(len(leads), 2)
        first, second = leads
        self.assertIsNone(first["session"])
        self.assertEqual(first["args"][:2], ["exec", "--json"])
        self.assertEqual(second["args"][:3], ["exec", "resume", "--json"])
        thread = self.db().execute("SELECT session_id FROM agents WHERE role='lead'").fetchone()["session_id"]
        self.assertEqual(second["session"], thread)
        self.assertEqual(second["args"][-2], thread)
        for call in self.codex_calls():
            self.assertIsNone(call["model"])
            self.assertEqual(call["effort"], "high")
            self.assertFalse(any("model_instructions_file" in arg for arg in call["args"]))
            self.assertTrue(any(arg.startswith("developer_instructions=") for arg in call["args"]))
            self.assertIn("--skip-git-repo-check", call["args"])
        lead = self.db().execute("SELECT id FROM agents WHERE role='lead'").fetchone()["id"]
        self.assertEqual(first["brief"], (self.home / "briefs" / f"agent-{lead}.md").read_text())
        self.assertIn("a share of the Codex allowance", first["brief"])
        self.assertNotIn("Claude", first["brief"])
        turns = self.db().execute("SELECT * FROM turns ORDER BY id").fetchall()
        self.assertEqual({t["backend"] for t in turns}, {"codex"})
        self.assertEqual({t["model"] for t in turns}, {"fake-gpt-default"})
        lead_turns = [t for t in turns if t["agent"] == lead]
        self.assertEqual(lead_turns[0]["tool_calls"], 2)
        self.assertEqual(
            (lead_turns[0]["tokens_in"], lead_turns[0]["tokens_out"], lead_turns[0]["tokens_cached"]), (400, 80, 600)
        )
        self.assertEqual(lead_turns[0]["tokens_cache_write"], 50)
        self.assertEqual(lead_turns[1]["reason"], "no_done")
        skills = self.db().execute("SELECT skill FROM skill_uses").fetchall()
        self.assertEqual([s["skill"] for s in skills], ["greet"])
        report = self.report(prd)
        self.assertEqual(report["checks"]["rounds"][-1]["passed"], ["one"])
        heard = [hook for hook in self.hooks() if hook["role"] == "lead"]
        self.assertTrue(any(h["event"] == "UserPromptSubmit" and "Elapsed" in h["text"] for h in heard), heard)
        self.assertTrue(any("weekly 12%" in h["text"] and "(no session window)" in h["text"] for h in heard), heard)
        self.assertEqual([h for h in self.hooks() if h["role"] == "checker"], [], "a check writer has no hooks")
        status = self.hrns_ok("status")
        self.assertIn("claude:", status)
        self.assertIn("codex:", status)
        self.assertIn("Session  no session window", status)
        self.assertNotIn("hooks: off", status)

    def test_allowance(self):
        """A weekly-only reply is one weekly reading for Codex, and pacing runs on it; spend control holds Codex."""
        self.start_server()
        self.project("shop", "--agent", "codex")
        readings = self.wait_for(
            lambda: self.db().execute("SELECT * FROM usage WHERE backend='codex' AND error IS NULL").fetchall()
        )
        self.assertEqual({(r["window"], r["percent"]) for r in readings}, {("weekly", 12.0)})
        self.assertIsNone(readings[0]["reached"])
        self.assertEqual(json.loads(readings[0]["detail"])["credits"]["balance"], "0")
        self.wait_for(lambda: self.db().execute("SELECT * FROM hrns_pacing WHERE backend='codex'").fetchone())
        requests = [json.loads(line) for line in Path(str(self.log) + ".appserver").read_text().splitlines()]
        self.assertEqual([r["method"] for r in requests[:3]], ["initialize", "initialized", "account/rateLimits/read"])
        self.assertEqual(self.calls(), [], "a reading runs no turn")
        pace = self.hrns_ok("pace")
        self.assertIn("== codex", pace)
        limits = self.hrns_ok("account", "show")
        self.assertIn("codex: weekly 12%", limits)
        self.assertIn("(no session window)", limits)

        self.set_limits(percent=12, spend=True)
        self.wait_for(
            lambda: self.db().execute("SELECT 1 FROM usage WHERE backend='codex' AND reached IS NOT NULL").fetchone()
        )
        self.plan(COMMIT_AND_DONE)
        prd = self.add_prd("shop", "held-by-spend-control")
        self.wait_for(lambda: "holding: spend control reached" in self.hrns_ok("status"))
        time.sleep(2)
        self.assertEqual(self.calls(), [], "spend control holds Codex projects")
        self.set_limits(percent=12)
        self.assertEqual(self.wait_prd(prd)["outcome"], "delivered")
        holds = self.db().execute("SELECT * FROM holds WHERE reason='limit'").fetchall()
        self.assertEqual([h["backend"] for h in holds], ["codex"])

    def limited(self, codex_limited):
        """One Claude and one Codex project; one agent's account hits its limit. Returns (held PRD, other PRD).
        Readings stay at the default interval: a fresh reading below the caps ends a hold an exit showed."""
        self.env["HRNS_USAGE_INTERVAL"] = "120"
        flag = self.tmp / "claude-limited"
        self.usage.answer = lambda now: (100.0 if flag.exists() else 10.0, now + 3600, 20.0, now + 5 * 86400)
        limited_file, limited_text = (
            (str(self.limits_file), json.dumps(fake_codex.limits(100))) if codex_limited else (str(flag), "1")
        )
        self.start_server()
        self.plan(LIMITED.format(codex_limited=codex_limited, limited_file=limited_file, limited_text=limited_text))
        self.project("claudeshop")
        self.project("codexshop", "--agent", "codex")
        held_project, other_project = ("codexshop", "claudeshop") if codex_limited else ("claudeshop", "codexshop")
        held = self.add_prd(held_project, "hits-the-limit")
        self.wait_for(lambda: self.db().execute("SELECT 1 FROM turns WHERE exit_kind='limit'").fetchone())
        other = self.add_prd(other_project, "builds-anyway")
        self.assertEqual(self.wait_prd(other)["outcome"], "delivered")
        self.assertEqual(self.prd(held)["state"], "running")
        name = "codex" if codex_limited else "claude"
        holds = self.db().execute("SELECT kind, backend FROM account_holds").fetchall()
        self.assertEqual([(h["kind"], h["backend"]) for h in holds], [("limit", name)])
        status = self.hrns_ok("status")
        self.assertIn(f"{name}:\n", status)
        section = status.split(f"{name}:\n", 1)[1]
        self.assertIn("holding: limit reached", section.split("\n\n")[0])
        self.assertEqual(len(self.calls("lead")), 2, "the held lead is not started again")
        return held, other

    def test_claude_limit_holds_only_claude(self):
        self.limited(codex_limited=False)
        self.assertNotIn(
            "codex", {t["backend"] for t in self.db().execute("SELECT * FROM turns WHERE exit_kind='limit'")}
        )

    def test_codex_limit_holds_only_codex(self):
        self.limited(codex_limited=True)
        hold = self.db().execute("SELECT * FROM account_holds").fetchone()
        self.assertGreater(hold["until"], time.time() + 2.9 * 86400, "the reset time in Codex's reading")

    def test_models(self):
        """Codex runs its own default model; another agent's model is refused with the agent named."""
        self.start_server(config='\n[defaults]\nmodel = "claude-sonnet-5-5"\n')
        self.plan(COMMIT_AND_DONE)
        self.project("shop", "--agent", "codex")
        shown = self.hrns_ok("config", "show")
        self.assertIn("model = (agent's default)    # [defaults] model is for claude; codex's own default", shown)
        prd = self.add_prd("shop", "default-model")
        self.assertEqual(self.wait_prd(prd)["outcome"], "delivered")
        self.assertEqual({call["model"] for call in self.codex_calls()}, {None})

        self.set_config("projects.shop", "model", "claude-opus-5-5", reload=False)
        refused = self.hrns("config", "reload")
        self.assertEqual(refused.returncode, 1)
        self.assertIn('model = "claude-opus-5-5" in [projects.shop]', refused.stderr)
        self.assertIn("not one codex runs", refused.stderr)
        self.set_config("projects.shop", "model", "gpt-6.2-sol", reload=True)

        repo = self.make_repo("other")
        self.set_config("projects.other", "repo", str(repo), reload=False)
        self.set_config("projects.other", "model", "gpt-6.2-sol", reload=False)
        refused = self.hrns("config", "reload")
        self.assertEqual(refused.returncode, 1)
        self.assertIn("not one claude runs", refused.stderr)

    def test_pacing_settings_per_agent(self):
        self.start_server(config="\n[pacing]\ntarget = 80\n\n[pacing.codex]\ntarget = 50\n")
        self.project("shop", "--agent", "codex")
        shown = self.hrns_ok("config", "show")
        self.assertIn("[pacing.codex]\ntarget = 50", shown)
        self.wait_for(lambda: "for 50% by" in self.hrns_ok("account", "show"))
        self.assertIn("for 80% by", self.hrns_ok("account", "show"))
        self.set_config("pacing.gemini", "target", 10, reload=False)
        refused = self.hrns("config", "reload")
        self.assertEqual(refused.returncode, 1)
        self.assertIn("unknown agent in [pacing.gemini]", refused.stderr)

    def test_bench(self):
        """`hrns bench --agent codex`: the seed's skill goes to .agents/skills, and the result records the agent."""
        bench = make_bench(self.tmp, skill="write-files")
        self.start_server()
        self.plan(
            """
def turn(ctx):
    ctx.init()
    if ctx.role == "checker":
        open("one", "w").write('#!/bin/sh\\ntest -f "$1/one.txt"\\n')
        ctx.sh("hrns checks ready one")
        ctx.result("One check.")
        return
    ctx.skill("write-files")
    ctx.sh("echo 1 > one.txt && git add -A && git commit -qm one && hrns done 'one.txt is there'")
    ctx.result("Finished.")
"""
        )
        out = self.tmp / "results"
        env = {"HRNS_BENCH_WORK": str(self.tmp / "work")}
        refused = self.hrns("bench", str(bench), "--agent", "codex", "--model", "claude-opus-5-5", env=env)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("not one codex runs", refused.stdout + refused.stderr)
        self.hrns_ok("bench", str(bench), "--agent", "codex", "--out", str(out), env=env)
        repo = next((self.tmp / "work" / "hrns-bench").glob("files-*"))
        self.assertTrue((repo / ".agents" / "skills" / "write-files" / "SKILL.md").is_file())
        self.assertFalse((repo / ".claude").exists())
        done = self.hrns("bench", "wait", "--out", str(out), env=env, timeout=90)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        result = json.loads(next((out / "files").glob("*.json")).read_text())
        self.assertEqual(result["agent"], "codex")
        self.assertEqual(result["model"], "fake-gpt-default")
        self.assertEqual(result["seed"]["skills"], ["write-files"])
        self.assertEqual(result["skills"]["write-files"]["loads"], 1)
        self.assertIn("agent codex", next((out / "files").glob("*.md")).read_text())
        self.assertEqual({call["program"] for call in self.calls()}, {"codex"})
        compared = self.hrns_ok("bench", "compare", result["run"], "--out", str(out))
        self.assertIn("agent codex, lead fake-gpt-default", compared)


class ClaudeUnchanged(Harness):
    def test_command_and_brief(self):
        """With no agent set, the lead runs Claude Code with the command and brief it had before Codex. The model is
        named, as hrns named its built-in one before PRD-18."""
        self.start_server(config='[defaults]\nmodel = "claude-sonnet-5-5"\n')
        self.plan(COMMIT_AND_DONE)
        self.project("shop")
        prd = self.add_prd("shop", "claude-as-before")
        self.assertEqual(self.wait_prd(prd)["outcome"], "delivered")
        (call,) = self.calls("lead")
        brief = call["args"][call["args"].index("--append-system-prompt-file") + 1]
        self.assertEqual(
            call["args"],
            [
                "-p",
                "--output-format",
                "stream-json",
                "--verbose",
                "--model",
                "claude-sonnet-5-5",
                "--effort",
                "high",
                "--append-system-prompt-file",
                brief,
                "--permission-mode",
                "bypassPermissions",
                call["args"][-1],
            ],
        )
        shipped = (ROOT / "hrns" / "briefs" / "lead.md").read_text()
        expected = shipped.replace("{hours}", "12h").replace("{main_branch}", "main")
        self.assertEqual(call["brief"], expected)
        self.assertIn("a share of the Claude allowance", call["brief"])
        self.assertNotIn("codex", self.hrns_ok("status"))


if __name__ == "__main__":
    unittest.main()
