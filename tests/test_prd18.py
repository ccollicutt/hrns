# pyright: basic
"""PRD-18: hrns passes a model only when one is named and records the one that ran, passes efforts through, learns
about limits and sign-in from the allowance reading rather than the agent's words, and names windows by length.

Each test is one of the PRD's acceptance checks, end to end through hrnsd and the hrns CLI with the fake agents,
except checks 8 and 14, which read the code."""

import json
import re
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fake_codex  # noqa: E402

FAKE_CODEX = Path(__file__).resolve().parent / "fake_codex.py"
from harness import ROOT, Harness, make_bench  # noqa: E402

# The check writer writes one check; the lead spawns a worker, runs `hrns workers` once it has finished (saving
# what it printed), and claims done.
WITH_A_WORKER = """
def turn(ctx):
    ctx.init()
    if ctx.role == "checker":
        open("ok", "w").write("#!/bin/sh\\nexit 0\\n")
        ctx.sh("hrns checks ready ok")
        ctx.result("One check.")
        return
    if ctx.role == "worker":
        ctx.sh("echo w > w.txt && git add -A && git commit -qm w")
        ctx.result("Wrote w.txt.")
        return
    if ctx.n == 1:
        ctx.sh("hrns spawn 'write w.txt'")
        ctx.result("Waiting for the worker.")
        return
    ctx.sh("hrns workers > {workers}")
    ctx.sh("git merge -q --no-edit $(git branch --list 'hrns/*' --format='%(refname:short)' | head -1)")
    ctx.sh("hrns done ok")
    ctx.result("Finished.")
"""

# The lead waits for the test's go-ahead file before it prints anything, then builds.
WAITS_FIRST = """
import os, time
def turn(ctx):
    while not os.path.exists("{go}"):
        time.sleep(0.1)
    ctx.init()
    ctx.sh("echo hi > built.txt && git add -A && git commit -qm built && hrns done 'built it'")
    ctx.result("Finished.")
"""

COMMIT_AND_DONE = """
def turn(ctx):
    ctx.init()
    ctx.sh("echo hi > built.txt && git add -A && git commit -qm built && hrns done 'built it'")
    ctx.result("Finished.")
"""

# The first turn does some work, creates the flag file (which the test's usage endpoint or limits file watches) and
# fails with a message no pattern would read as a limit; the next turn builds.
FAILS = """
import os, json
def turn(ctx):
    ctx.init()
    if ctx.n == 1:
        ctx.sh("echo working")
        {before_failing}
        open("{flag}", "w").write("1")
        ctx.result({message!r}, error=True)
        return 1
    ctx.sh("echo hi > built.txt && git add -A && git commit -qm built && hrns done 'built it'")
    ctx.result("Finished.")
"""

# An agent that refuses the effort it was given, as Codex refuses one it doesn't know.
REFUSES_EFFORT = """
def turn(ctx):
    ctx.init()
    if ctx.effort == "ultra":
        ctx.result("unknown variant `ultra`, expected one of `minimal`, `low`, `medium`, `high`", error=True)
        return 1
    ctx.sh("echo hi > built.txt && git add -A && git commit -qm built && hrns done 'built it'")
    ctx.result("Finished.")
"""


def model_arg(call, flag):
    return call["args"][call["args"].index(flag) + 1] if flag in call["args"] else None


class ClaudeModels(Harness):
    def test_18_01_no_model_passed_claude(self):
        """No model in the configuration: the check writer, lead and worker start without --model."""
        self.start_server()
        self.plan(WITH_A_WORKER.format(workers=self.tmp / "workers.txt"))
        self.project("shop")
        prd = self.add_prd("shop", "defaults", writer=True)
        self.assertEqual(self.wait_prd(prd)["outcome"], "delivered")
        roles = {call["role"] for call in self.calls()}
        self.assertEqual(roles, {"checker", "lead", "worker"})
        for call in self.calls():
            self.assertNotIn("--model", call["args"], call["role"])
            self.assertEqual(model_arg(call, "--effort"), "high")

    def test_18_02_named_model_passed_claude(self):
        """[defaults] model passes --model; worker_model alone sets only the workers'."""
        self.start_server(config='\n[defaults]\nmodel = "claude-opus-5-5"\n')
        self.plan(WITH_A_WORKER.format(workers=self.tmp / "workers.txt"))
        self.project("shop")
        prd = self.add_prd("shop", "named")
        self.assertEqual(self.wait_prd(prd)["outcome"], "delivered")
        self.assertEqual({model_arg(call, "--model") for call in self.calls()}, {"claude-opus-5-5"})
        turns = self.db().execute("SELECT model, model_requested FROM turns").fetchall()
        self.assertEqual({(t["model"], t["model_requested"]) for t in turns}, {("claude-opus-5-5", "claude-opus-5-5")})

        self.log.write_text("")
        self.config_file.write_text(f'[account]\nnotify = "{self.notify_cmd}"\n[defaults]\nworker_model = "claude-w"\n')
        self.hrns_ok("config", "reload")
        self.plan(WITH_A_WORKER.format(workers=self.tmp / "workers2.txt"))
        self.project("other")
        prd = self.add_prd("other", "workers-only")
        self.assertEqual(self.wait_prd(prd)["outcome"], "delivered")
        by_role = {call["role"]: model_arg(call, "--model") for call in self.calls()}
        self.assertEqual(by_role, {"lead": None, "worker": "claude-w"})

    def test_18_03_model_that_ran_recorded_claude(self):
        """With no model set, status, workers, log, the report and turns.model show the fake's default."""
        go = self.tmp / "go"
        workers = self.tmp / "workers.txt"
        self.start_server()
        self.plan(
            f"""
import os, time
def turn(ctx):
    ctx.init()
    if ctx.role == "worker":
        ctx.sh("echo w > w.txt && git add -A && git commit -qm w")
        ctx.result("Wrote w.txt.")
        return
    if ctx.n == 1:
        ctx.sh("hrns spawn 'write w.txt'")
        ctx.result("Waiting for the worker.")
        return
    ctx.sh("hrns workers > {workers}")
    ctx.text("waiting for the test")
    while not os.path.exists("{go}"):
        time.sleep(0.1)
    ctx.sh("hrns done ok")
    ctx.result("Finished.")
"""
        )
        self.project("shop")
        prd = self.add_prd("shop", "recorded")
        self.wait_for(lambda: workers.exists() and workers.read_text().strip())
        self.assertIn("\tfake-claude-default\t", workers.read_text())
        status = self.wait_for(lambda: (lambda s: s if "waiting for the test" in s else None)(self.hrns_ok("status")))
        lead_line = next(line for line in status.splitlines() if line.strip().startswith("lead ["))
        self.assertIn("fake-claude-default", lead_line)
        go.touch()
        self.assertEqual(self.wait_prd(prd)["outcome"], "delivered")
        log = self.hrns_ok("log", str(prd), "lead", "--no-follow")
        self.assertIn("== model fake-claude-default", log)
        turns = self.db().execute("SELECT model, model_requested FROM turns").fetchall()
        self.assertEqual({(t["model"], t["model_requested"]) for t in turns}, {("fake-claude-default", None)})
        report = self.report(prd)
        self.assertEqual(report["model"], "fake-claude-default")
        self.assertEqual(report["worker_model"], "fake-claude-default")
        self.assertIsNone(report["model_requested"])
        self.assertEqual({a["model"] for a in report["agents"]}, {"fake-claude-default"})
        markdown = (self.home / "reports" / f"prd-{prd}.md").read_text()
        self.assertIn("lead 1 (fake-claude-default, effort high)", markdown)
        self.assertTrue(any("started on default" in e for e in self.event_texts("agent_started")))
        self.assertTrue(any("runs fake-claude-default (claude default)" in e for e in self.event_texts("agent_model")))

    def test_18_03_model_changes_between_turns(self):
        """When the agent's default changes mid-run, the report lists each model with its turns."""
        self.start_server()
        self.plan(
            """
def turn(ctx):
    if ctx.n == 1:
        ctx.model = "fake-claude-old"
    ctx.init()
    if ctx.n == 1:
        ctx.sh("echo working")
        ctx.result("Not done yet.")
        return
    ctx.sh("echo hi > built.txt && git add -A && git commit -qm built && hrns done 'built it'")
    ctx.result("Finished.")
"""
        )
        self.project("shop")
        prd = self.add_prd("shop", "changed")
        self.assertEqual(self.wait_prd(prd)["outcome"], "delivered")
        lead = next(a for a in self.report(prd)["agents"] if a["role"] == "lead")
        self.assertEqual(lead["model"], "fake-claude-default")
        self.assertEqual(
            lead["models"], [{"model": "fake-claude-old", "turns": 1}, {"model": "fake-claude-default", "turns": 1}]
        )
        markdown = (self.home / "reports" / f"prd-{prd}.md").read_text()
        self.assertIn("fake-claude-old for 1 turn, fake-claude-default for 1 turn", markdown)

    def test_18_04_default_before_first_report(self):
        """While the agent hasn't printed its first line, status shows `default` for it."""
        go = self.tmp / "go"
        self.start_server()
        self.plan(WAITS_FIRST.format(go=go))
        self.project("shop")
        prd = self.add_prd("shop", "before")
        status = self.wait_for(lambda: (lambda s: s if "lead [" in s else None)(self.hrns_ok("status")))
        lead_line = next(line for line in status.splitlines() if line.strip().startswith("lead ["))
        self.assertIn("running  default", lead_line)
        go.touch()
        self.assertEqual(self.wait_prd(prd)["outcome"], "delivered")

    def event_texts(self, kind):
        return [
            json.loads(row["data"])["text"]
            for row in self.db().execute("SELECT data FROM events WHERE kind=?", (kind,)).fetchall()
        ]

    def test_18_09_efforts_pass_through_config(self):
        """Any one-word effort loads; one with spaces is refused when the file loads."""
        self.start_server()
        self.set_config("defaults", "effort", "ultra")
        self.assertIn('effort = "ultra"', self.hrns_ok("config", "show") + self.config_file.read_text())
        self.set_config("defaults", "effort", "two words", reload=False)
        refused = self.hrns("config", "reload")
        self.assertEqual(refused.returncode, 1)
        self.assertIn('effort = "two words" in [defaults] must be one word of letters', refused.stderr)
        refused = self.hrns("config", "check")
        self.assertNotEqual(refused.returncode, 0)

    def test_18_10_limit_from_the_reading(self):
        """A failure no pattern would read as a limit, with the weekly window at 100%, holds until its reset."""
        flag = self.tmp / "flag"
        reset = time.time() + 3600
        self.usage.answer = lambda now: (10.0, now + 3600, 100.0 if flag.exists() else 20.0, reset)
        self.start_server({"HRNS_USAGE_INTERVAL": "600"})
        self.plan(FAILS.format(flag=flag, message="Something odd went wrong (code 7)", before_failing="pass"))
        self.project("shop")
        prd = self.add_prd("shop", "limited")
        hold = self.wait_for(
            lambda: self.db().execute("SELECT * FROM account_holds WHERE kind='limit'").fetchone(), timeout=30
        )
        self.assertAlmostEqual(hold["until"], reset, delta=2)
        self.assertIn("weekly 100%", hold["evidence"])
        self.assertIn("Something odd went wrong", hold["evidence"])
        turn = self.db().execute("SELECT * FROM turns ORDER BY id").fetchone()
        self.assertEqual(turn["exit_kind"], "limit")
        status = self.hrns_ok("status")
        self.assertIn("holding: limit reached", status)
        self.assertIn("weekly 100%", status)
        time.sleep(2)
        self.assertEqual(len(self.calls("lead")), 1, "nothing starts during the hold")
        self.hrns_ok("prd", "stop", str(prd))

    def test_18_10_same_failure_below_the_limit(self):
        """The same failure with the weekly window at 40% is an ordinary failure: resumed, no hold."""
        flag = self.tmp / "flag"
        self.usage.answer = lambda now: (10.0, now + 3600, 40.0, now + 3600)
        self.start_server()
        self.plan(FAILS.format(flag=flag, message="Something odd went wrong (code 7)", before_failing="pass"))
        self.project("shop")
        prd = self.add_prd("shop", "ordinary")
        self.assertEqual(self.wait_prd(prd)["outcome"], "delivered")
        kinds = [t["exit_kind"] for t in self.db().execute("SELECT * FROM turns ORDER BY id")]
        self.assertEqual(kinds[0], "error")
        self.assertIsNone(self.db().execute("SELECT * FROM account_holds").fetchone())
        self.assertEqual(len(self.calls("lead")), 2)

    def test_18_12_signin_from_the_reading(self):
        """A failed turn whose reading is refused with 401, after the renewal, is a sign-in hold."""
        flag = self.tmp / "flag"
        self.usage.answer = lambda now: 401 if flag.exists() else (10.0, now + 3600, 20.0, now + 86400)
        self.start_server({"HRNS_USAGE_INTERVAL": "600"})
        self.plan(FAILS.format(flag=flag, message="Something odd went wrong", before_failing="pass"))
        self.project("shop")
        prd = self.add_prd("shop", "signin")
        self.wait_for(
            lambda: self.db().execute("SELECT 1 FROM holds WHERE reason='signin' AND ended_at IS NULL").fetchone()
        )
        renewals = [json.loads(line) for line in self.log.read_text().splitlines() if '"renew"' in line]
        self.assertGreaterEqual(len(renewals), 1, "the backend's renewal had its try first")
        hold = self.db().execute("SELECT * FROM account_holds WHERE kind='signin'").fetchone()
        self.assertIn("HTTP 401", hold["evidence"])
        self.assertIn("sign-in", self.hrns_ok("status"))
        self.wait_for(lambda: any("login" in n for n in self.notices()))
        flag.unlink()
        self.write_credentials("token-2")
        self.assertEqual(self.wait_prd(prd)["outcome"], "delivered")

    def test_18_12_signin_words_with_a_good_reading(self):
        """Output with "401" or "log in" and a good reading is not a sign-in hold."""
        flag = self.tmp / "flag"
        self.start_server()
        message = "API Error: 401 unauthorized; please log in again"
        self.plan(FAILS.format(flag=flag, message=message, before_failing="print('stderr: log in', flush=True)"))
        self.project("shop")
        prd = self.add_prd("shop", "words")
        self.assertEqual(self.wait_prd(prd)["outcome"], "delivered")
        self.assertIsNone(self.db().execute("SELECT * FROM account_holds").fetchone())
        self.assertIsNone(self.db().execute("SELECT * FROM holds WHERE reason='signin'").fetchone())
        kinds = [t["exit_kind"] for t in self.db().execute("SELECT * FROM turns ORDER BY id")]
        self.assertEqual(kinds, ["error", "normal"])

    def test_18_13_no_reading(self):
        """With the usage endpoint unreachable, a failed turn is unknown, backs off, and status says why."""
        flag = self.tmp / "flag"
        self.usage.answer = lambda now: 503 if flag.exists() else (10.0, now + 3600, 20.0, now + 86400)
        self.start_server({"HRNS_USAGE_INTERVAL": "600", "HRNS_BACKOFF_BASE": "600"})
        self.plan(FAILS.format(flag=flag, message="Something odd went wrong", before_failing="pass"))
        self.project("shop")
        prd = self.add_prd("shop", "unreachable")
        hold = self.wait_for(
            lambda: self.db().execute("SELECT * FROM account_holds WHERE kind='unknown'").fetchone(), timeout=30
        )
        self.assertAlmostEqual(hold["until"] - hold["observed_at"], 600, delta=5)
        turn = self.wait_for(lambda: self.db().execute("SELECT * FROM turns WHERE ended_at IS NOT NULL").fetchone())
        self.assertEqual(turn["exit_kind"], "unknown")
        status = self.hrns_ok("status")
        self.assertIn("the usage reading failed: HTTP 503", status)
        time.sleep(2)
        self.assertEqual(len(self.calls("lead")), 1, "hrns backs off")
        self.hrns_ok("prd", "stop", str(prd))


class CodexModels(Harness):
    """Codex projects, with the fake `codex` and its app-server, as test_codex.py sets them up."""

    def setUp(self):
        super().setUp()
        (self.tmp / "bin" / "codex").symlink_to(FAKE_CODEX)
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

    def test_18_01_no_model_passed_codex(self):
        """A Codex project's check writer, lead and worker start without -m and run the fake's default."""
        self.start_server()
        self.plan(WITH_A_WORKER.format(workers=self.tmp / "workers.txt"))
        self.project("shop", "--agent", "codex")
        prd = self.add_prd("shop", "defaults", writer=True)
        self.assertEqual(self.wait_prd(prd)["outcome"], "delivered")
        calls = self.codex_calls()
        self.assertEqual({call["role"] for call in calls}, {"checker", "lead", "worker"})
        for call in calls:
            self.assertNotIn("-m", call["args"], call["role"])
            self.assertIsNone(call["model"])
        # Check 3 for Codex: the model read from the session file.
        turns = self.db().execute("SELECT model, model_requested FROM turns").fetchall()
        self.assertEqual({(t["model"], t["model_requested"]) for t in turns}, {("fake-gpt-default", None)})
        self.assertIn("\tfake-gpt-default\t", (self.tmp / "workers.txt").read_text())
        self.assertIn("== model fake-gpt-default", self.hrns_ok("log", str(prd), "lead", "--no-follow"))
        report = self.report(prd)
        self.assertEqual((report["model"], report["worker_model"]), ("fake-gpt-default", "fake-gpt-default"))
        self.assertEqual({a["model"] for a in report["agents"]}, {"fake-gpt-default"})

    def test_18_02_named_model_passed_codex(self):
        """A Codex project's own model is passed with -m."""
        self.start_server()
        self.plan(COMMIT_AND_DONE)
        self.project("shop", "--agent", "codex", "--model", "gpt-x")
        prd = self.add_prd("shop", "named")
        self.assertEqual(self.wait_prd(prd)["outcome"], "delivered")
        self.assertEqual({call["model"] for call in self.codex_calls()}, {"gpt-x"})
        self.assertEqual({model_arg(call, "-m") for call in self.codex_calls()}, {"gpt-x"})
        self.assertEqual(self.report(prd)["model"], "gpt-x")

    def test_18_05_session_file_missing(self):
        """Without a session file the turn finishes normally, the model shows `default` and the log says why."""
        self.env["FAKE_CODEX_NO_SESSION"] = "1"
        self.start_server()
        self.plan(COMMIT_AND_DONE)
        self.project("shop", "--agent", "codex")
        prd = self.add_prd("shop", "no-session-file")
        self.assertEqual(self.wait_prd(prd)["outcome"], "delivered")
        turn = self.db().execute("SELECT * FROM turns").fetchone()
        self.assertEqual(turn["exit_kind"], "normal")
        self.assertIsNone(turn["model"])
        self.assertIsNone(self.db().execute("SELECT model FROM agents").fetchone()["model"])
        log = self.hrns_ok("log", str(prd), "lead", "--no-follow")
        self.assertIn("hrns: the model that ran is unknown: no session file for thread", log)
        markdown = (self.home / "reports" / f"prd-{prd}.md").read_text()
        self.assertIn("lead 1 (default, effort high)", markdown)

    def test_18_05_default_in_status_without_session_file(self):
        go = self.tmp / "go"
        self.env["FAKE_CODEX_NO_SESSION"] = "1"
        self.start_server()
        self.plan(
            f"""
import os, time
def turn(ctx):
    ctx.init()
    ctx.text("waiting for the test")
    while not os.path.exists("{go}"):
        time.sleep(0.1)
    ctx.sh("echo hi > built.txt && git add -A && git commit -qm built && hrns done 'built it'")
    ctx.result("Finished.")
"""
        )
        self.project("shop", "--agent", "codex")
        prd = self.add_prd("shop", "status-default")
        status = self.wait_for(lambda: (lambda s: s if "waiting for the test" in s else None)(self.hrns_ok("status")))
        self.assertIn("running  default", status)
        go.touch()
        self.assertEqual(self.wait_prd(prd)["outcome"], "delivered")

    def test_18_06_other_agents_model(self):
        """A [defaults] model for Claude is dropped for a Codex project; one on its own table is refused."""
        self.start_server(config='\n[defaults]\nmodel = "claude-sonnet-5-5"\n')
        self.plan(COMMIT_AND_DONE)
        self.project("shop", "--agent", "codex")
        shown = self.hrns_ok("config", "show")
        self.assertIn("model = (agent's default)    # [defaults] model is for claude; codex's own default", shown)
        prd = self.add_prd("shop", "dropped")
        self.assertEqual(self.wait_prd(prd)["outcome"], "delivered")
        for call in self.codex_calls():
            self.assertNotIn("-m", call["args"])
        self.set_config("projects.shop", "model", "claude-opus-5-5", reload=False)
        refused = self.hrns("config", "reload")
        self.assertEqual(refused.returncode, 1)
        self.assertIn(
            "the model claude-opus-5-5 is not one codex runs; give a gpt-* model or leave it out", refused.stderr
        )
        self.assertNotRegex(refused.stderr, r"gpt-[0-9]")

    def test_18_09_effort_reaches_codex(self):
        """effort = "ultra" reaches Codex as model_reasoning_effort=ultra; a refusal stops the PRD unresumed."""
        self.start_server(config='\n[defaults]\neffort = "ultra"\n')
        self.plan(REFUSES_EFFORT)
        self.project("shop", "--agent", "codex")
        prd = self.add_prd("shop", "ultra")
        row = self.wait_prd(prd)
        self.assertEqual(row["outcome"], "refused")
        self.assertIn("unknown variant `ultra`", row["outcome_detail"])
        (call,) = self.codex_calls()
        self.assertIn("model_reasoning_effort=ultra", call["args"])
        self.assertEqual(call["effort"], "ultra")
        time.sleep(1)
        self.assertEqual(len(self.codex_calls()), 1, "not resumed into the same error")
        self.assertIn("unknown variant `ultra`", self.hrns_ok("prd", "show", str(prd)))
        self.assertTrue(any("unknown variant `ultra`" in n for n in self.notices()))
        self.assertIn("refused", self.hrns_ok("prd", "list"))

    def test_18_09_refusal_shown_in_status(self):
        """status shows the refusal while the project's next PRD waits behind nothing."""
        self.start_server(config='\n[defaults]\neffort = "ultra"\n')
        self.plan(REFUSES_EFFORT)
        self.project("shop", "--agent", "codex")
        prd = self.add_prd("shop", "ultra")
        self.wait_prd(prd)
        self.assertIn("unknown variant `ultra`", self.hrns_ok("status"))

    def test_18_11_spend_limit(self):
        """A reading with spendControlReached and windows under 100% makes a limit hold after a failed turn."""
        flag = self.tmp / "flag"
        self.set_limits(percent=12)
        spend = json.dumps(fake_codex.limits(12, spend=True))
        before = f"open({str(self.limits_file)!r}, 'w').write({spend!r})"
        self.env["HRNS_USAGE_INTERVAL"] = "600"
        self.start_server()
        self.plan(FAILS.format(flag=flag, message="stream disconnected", before_failing=before))
        self.project("shop", "--agent", "codex")
        prd = self.add_prd("shop", "spend")
        hold = self.wait_for(
            lambda: self.db().execute("SELECT * FROM account_holds WHERE kind='limit' AND backend='codex'").fetchone()
        )
        self.assertIn("spend control reached", hold["evidence"])
        turn = self.wait_for(lambda: self.db().execute("SELECT * FROM turns WHERE ended_at IS NOT NULL").fetchone())
        self.assertEqual(turn["exit_kind"], "limit")
        self.hrns_ok("prd", "stop", str(prd))

    def test_18_12_codex_signin_from_the_reading(self):
        """The app-server refusing the read for authentication, after a failed turn, is a sign-in hold."""
        flag = self.tmp / "flag"
        self.set_limits(percent=12)
        error = {"error": {"code": -32600, "message": "authentication required: not signed in"}}
        before = f"open({str(self.limits_file)!r}, 'w').write({json.dumps(error)!r})"
        self.env["HRNS_USAGE_INTERVAL"] = "600"
        self.start_server()
        self.plan(FAILS.format(flag=flag, message="stream disconnected", before_failing=before))
        self.project("shop", "--agent", "codex")
        prd = self.add_prd("shop", "signin")
        hold = self.wait_for(
            lambda: self.db().execute("SELECT * FROM account_holds WHERE kind='signin' AND backend='codex'").fetchone()
        )
        self.assertIn("authentication required", hold["evidence"])
        self.assertIn("sign-in", self.hrns_ok("status"))
        self.hrns_ok("prd", "stop", str(prd))

    def windows(self, *windows):
        """A rate-limits reply with the given (usedPercent, windowDurationMins) windows."""
        named = dict(zip(("primary", "secondary"), windows, strict=False))
        limits = {
            "limitId": "codex",
            **{
                key: {"usedPercent": p, "windowDurationMins": m, "resetsAt": int(time.time()) + m * 60}
                for key, (p, m) in named.items()
            },
            "spendControlReached": False,
            "rateLimitReachedType": None,
        }
        self.limits_file.write_text(json.dumps({"rateLimits": limits, "rateLimitsByLimitId": {"codex": limits}}))

    def test_18_15_windows_by_length(self):
        """A 60-minute and a 20160-minute window are the session and the week; a 1440-minute one alone a session."""
        self.windows((33, 60), (44, 20160))
        self.start_server()
        self.project("shop", "--agent", "codex")
        shown = self.wait_for(
            lambda: (lambda s: s if "codex: session 33%" in s else None)(self.hrns_ok("account", "show"))
        )
        self.assertRegex(shown, r"codex: session 33% of 90% cap.* · weekly 44%")
        self.assertNotIn("window-", shown)
        self.assertIn("Week     44% used", self.hrns_ok("pace"))
        rows = self.db().execute("SELECT DISTINCT window FROM usage WHERE backend='codex' AND error IS NULL")
        self.assertEqual({r["window"] for r in rows}, {"session", "weekly"})

        self.windows((55, 1440))
        shown = self.wait_for(
            lambda: (lambda s: s if "codex: session 55%" in s else None)(self.hrns_ok("account", "show"))
        )
        self.assertNotIn("window-", shown)
        self.assertNotIn("not paced", self.hrns_ok("pace"))

    def test_18_07_bench(self):
        """`hrns bench --agent codex` without --model records the model that ran; compare keeps models apart; a
        result from before PRD-18 still loads and compares."""
        bench = make_bench(self.tmp)
        self.start_server()
        self.plan(
            """
def turn(ctx):
    ctx.init()
    ctx.sh("echo 1 > one.txt && echo 2 > two.txt && git add -A && git commit -qm both && hrns done 'both'")
    ctx.result("Finished.")
"""
        )
        out = self.tmp / "results"
        env = {"HRNS_BENCH_WORK": str(self.tmp / "work")}
        self.hrns_ok(
            "bench",
            str(bench),
            "--agent",
            "codex",
            "--out",
            str(out),
            "--checks",
            str(self.checks("ok", "exit 0\n")),
            env=env,
        )
        done = self.hrns("bench", "wait", "--out", str(out), env=env, timeout=90)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertRegex(done.stdout, r"run \S+: lead on fake-gpt-default \(codex default\)")
        path = next((out / "files").glob("*.json"))
        result = json.loads(path.read_text())
        self.assertEqual(result["model"], "fake-gpt-default")
        self.assertIsNone(result["model_requested"])
        self.assertIsNone(result["worker_model_requested"])

        other = {**result, "run": "later", "model": "fake-gpt-newer"}
        (out / "files" / "later.json").write_text(json.dumps(other))
        compared = self.hrns_ok("bench", "compare", str(path), str(out / "files" / "later.json"))
        self.assertIn("(no label) #1: 1 run", compared)
        self.assertIn("(no label) #2: 1 run", compared)
        self.assertIn("lead fake-gpt-default", compared)
        self.assertIn("lead fake-gpt-newer", compared)

        old = {k: v for k, v in result.items() if not k.endswith("_requested")}
        old.update(run="old", model="gpt-6.2-sol")
        (out / "files" / "old.json").write_text(json.dumps(old))
        compared = self.hrns_ok("bench", "compare", str(out / "files" / "old.json"), str(path))
        self.assertIn("lead gpt-6.2-sol", compared)
        self.assertIn("(no label) #2: 1 run", compared)


class Code(unittest.TestCase):
    def test_18_08_no_model_names_in_code(self):
        found = []
        for path in sorted((ROOT / "hrns").rglob("*")):
            if path.is_file() and path.suffix in (".py", ".md", ".toml", ".json", ""):
                for number, line in enumerate(path.read_text(errors="replace").splitlines(), 1):
                    if re.search(r"claude-(opus|sonnet|haiku)-[0-9]|gpt-[0-9]", line):
                        found.append(f"{path.relative_to(ROOT)}:{number}: {line.strip()}")
        self.assertEqual(found, [])

    def test_18_14_no_error_patterns(self):
        self.assertFalse((ROOT / "hrns" / "faults.py").exists())
        for path in sorted((ROOT / "hrns" / "backends").glob("*.py")):
            text = path.read_text()
            for name in ("LIMIT", "SIGNIN"):
                self.assertIsNone(re.search(rf"^{name}\s*[:=]", text, re.M), f"{path.name} has a {name} list")

    def test_18_15_window_names(self):
        from hrns.backends import window_names

        self.assertEqual(window_names([(60, "session"), (20160, "weekly")]), ["session", "weekly"])
        self.assertEqual(window_names([(1440, "session")]), ["session"])
        self.assertEqual(window_names([(10080, "session")]), ["weekly"])
        self.assertEqual(window_names([(300, "session"), (1440, "weekly")]), ["session", "weekly"])
        self.assertEqual(window_names([(10080, "x"), (40320, "y")]), ["session", "weekly"])
        self.assertEqual(window_names([(300, "a"), (300, "b")]), ["session", "session"])
        self.assertEqual(window_names([(None, "five_hour")]), ["five_hour"])


if __name__ == "__main__":
    unittest.main()
