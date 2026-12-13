# pyright: basic
"""Hidden checks: rounds, failures sent back, the check writer, cut output, unreliable checks, timeouts and the
commit checked."""

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import COMMIT_AND_DONE, Harness  # noqa: E402

DONE = "date +%s%N >> f.txt && git add -A && git commit -qm f && hrns done ok"


# The lead claims done; after a round message it saves the message, fixes the product and claims done again.
CLAIM_FIX_CLAIM = """
def turn(ctx):
    ctx.init()
    if ctx.n > 1:
        open("{saved}", "a").write(ctx.prompt + "\\n=====\\n")
        {extra}
        ctx.sh("echo ok > fixed.txt && git add -A && git commit -qm fix")
    ctx.sh("{done}")
    ctx.result("Finished.")
"""


class Checks(Harness):
    def test_fixture_repair_resumes_original_checker(self):
        self.start_server()
        self.plan(r"""
from pathlib import Path

def turn(ctx):
    ctx.init()
    if ctx.role == "checker":
        if ctx.n == 1:
            Path("probe").write_text("#!/bin/sh\necho 'HRNS_SETUP_FAILURE: bad fixture'\nexit 1\n")
            ctx.sh("hrns checks ready probe")
        else:
            assert "Repair the check setup" in ctx.prompt
            Path("repair-1/probe").write_text('#!/bin/sh\ntest -f "$1/a.txt"\n')
            ctx.sh("hrns checks ready repair-1/probe")
    else:
        ctx.sh("touch a.txt && git add a.txt && git commit -qm product && hrns done ok")
    ctx.result("Done.")
""")
        self.project("shop", "--rounds", "0")
        prd = self.add_prd("shop", "repair", writer=True)
        self.assertEqual(self.wait_prd(prd)["outcome"], "delivered")
        original, repair = self.calls("checker")
        self.assertEqual((original["agent"], original["cwd"]), (repair["agent"], repair["cwd"]))
        self.assertIn("--resume", repair["args"])
        self.assertEqual(len(self.calls("lead")), 1)
        event = self.db().execute("SELECT data FROM events WHERE kind='fixture_repair' AND prd=?", (prd,)).fetchone()
        check = self.db().execute("SELECT round, commit_id FROM checks WHERE prd=?", (prd,)).fetchone()
        self.assertEqual((check["round"], check["commit_id"]), (1, json.loads(event["data"])["commit"]))

    def test_delivered_with_cli_flags(self):
        self.start_server()
        self.plan(COMMIT_AND_DONE)
        self.project("shop", "--model", "claude-opus-5-5", "--effort", "medium")
        prd = self.add_prd("shop", "a", "--checks", str(self.checks("has-a", 'test -f "$1/a.txt"\n')))
        self.assertEqual(self.wait_prd(prd)["outcome"], "delivered")
        call = self.calls("lead")[0]
        args = call["args"]
        for flag in ("-p", "--verbose", "--append-system-prompt-file"):
            self.assertIn(flag, args)
        self.assertEqual(args[args.index("--output-format") + 1], "stream-json")
        self.assertEqual(args[args.index("--model") + 1], "claude-opus-5-5")
        self.assertEqual(args[args.index("--effort") + 1], "medium")
        self.assertEqual(args[args.index("--permission-mode") + 1], "bypassPermissions")
        self.assertIn("tests you cannot see", call["brief"])
        self.assertEqual(self.usage.requests[0]["headers"]["authorization"], "Bearer token-1")
        self.assertEqual(self.usage.requests[0]["headers"]["anthropic-beta"], "oauth-2025-04-20")
        report = self.report(prd)
        self.assertEqual(report["commits_on_main"], 1)
        self.assertEqual(report["checks"]["rounds"][0]["passed"], ["has-a"])
        self.assertTrue((self.make_repo_path("shop") / ".hrns" / "reports" / f"prd-{prd}.md").exists())
        self.assertEqual(self.git(self.make_repo_path("shop"), "status", "--porcelain"), "")
        self.assertIn("Outcome:** delivered", self.hrns_ok("prd", "show", str(prd)))

    def make_repo_path(self, name):
        return self.tmp / name

    def test_failures_go_back_and_rounds_run_out(self):
        self.start_server()
        self.plan(f"""
def turn(ctx):
    ctx.init()
    if '"fixable"' in ctx.prompt or "needs-fixed" in ctx.prompt:
        if "needs-fixed" in ctx.prompt:
            assert "fixed.txt is missing" in ctx.prompt and "1 more round" in ctx.prompt, ctx.prompt
            ctx.sh("echo x > fixed.txt && git add -A && git commit -qm fix")
    ctx.sh("{DONE}")
    ctx.result("Finished.")
""")
        self.project("shop", "--rounds", "1")
        fixable = self.add_prd(
            "shop",
            "fixable",
            "--checks",
            str(self.checks("needs-fixed", 'test -f "$1/fixed.txt" || { echo "fixed.txt is missing"; exit 1; }\n')),
        )
        hopeless = self.add_prd(
            "shop", "hopeless", "--checks", str(self.checks("always-fails", 'echo "the widget is broken"; exit 1\n'))
        )
        self.assertEqual(self.wait_prd(fixable)["outcome"], "delivered")
        self.assertEqual([len(r["failed"]) for r in self.report(fixable)["checks"]["rounds"]], [1, 0])
        self.assertEqual(self.wait_prd(hopeless)["outcome"], "not delivered")
        self.assertEqual(len(self.report(hopeless)["checks"]["rounds"]), 2)
        self.assertIn("the widget is broken", (self.home / "reports" / f"prd-{hopeless}.md").read_text())

    def test_hidden_owner_checks(self):
        self.start_server()
        self.plan(f"""
def turn(ctx):
    ctx.init()
    if ctx.role == "worker":
        ctx.result("Looked.")
        return
    if ctx.n == 1:
        ctx.sh("hrns spawn 'look around'")
        ctx.result("Waiting.")
        return
    ctx.sh("{DONE}")
    ctx.result("Finished.")
""")
        repo = self.project("shop")
        checks = self.checks("probe", 'echo "checked $1"; exit 0\n')
        prd = self.add_prd("shop", "hidden", "--checks", str(checks))
        self.assertEqual(self.wait_prd(prd)["outcome"], "delivered")
        self.assertEqual({c["role"] for c in self.calls()}, {"lead", "worker"})
        self.assert_hidden([checks], repos=[repo])
        self.assertNotIn(str(checks), (self.home / "reports" / f"prd-{prd}.md").read_text())


class Agents(Harness):
    def test_check_writer(self):
        self.start_server()
        seen = self.tmp / "checker-saw.json"
        self.plan(f"""
import json, os
def turn(ctx):
    ctx.init()
    if ctx.role == "checker":
        json.dump({{"files": os.listdir("."), "prompt": ctx.prompt}}, open("{seen}", "w"))
        open("has_file", "w").write('#!/bin/sh\\ntest -f "$1/thing.txt" || {{ echo "thing.txt missing"; exit 1; }}\\n')
        ctx.sh("hrns checks ready has_file")
        ctx.result("Wrote one check.")
        return
    if ctx.role == "worker":
        ctx.result("Nothing to do.")
        return
    if ctx.n == 1:
        ctx.sh("hrns spawn 'help out'")
        ctx.sh("hrns done 'claimed early'")
        ctx.result("Claimed.")
        return
    ctx.sh("echo x > thing.txt && git add -A && git commit -qm thing && hrns done ok")
    ctx.result("Finished.")
""")
        repo = self.project("shop", readme="# Shop\n\nThe shop sells things.\n")
        (repo / "secret_code.py").write_text("print('the repository code')\n")
        self.git(repo, "add", "-A")
        self.git(repo, "commit", "-qm", "code")
        prd = self.add_prd("shop", "thing", text="# Thing\n\n1. There is a file thing.txt.\n", writer=True)
        row = self.wait_prd(prd)
        self.assertEqual(row["outcome"], "delivered", row["outcome_detail"])
        saw = json.loads(seen.read_text())
        self.assertEqual(saw["files"], [])
        self.assertIn("There is a file thing.txt", saw["prompt"])
        self.assertIn("The shop sells things", saw["prompt"])
        self.assertNotIn("the repository code", saw["prompt"])
        checker = self.calls("checker")[0]
        self.assertNotIn(str(repo), checker["cwd"])
        self.assertIn(str(self.home / "checks"), checker["cwd"])
        rounds = self.report(prd)["checks"]["rounds"]
        self.assertEqual([len(r["failed"]) for r in rounds], [1, 0])
        self.assertEqual(self.report(prd)["checks"]["source"], "writer")
        checks_path = row["checks"]
        self.assertTrue(checks_path.startswith(str(self.home / "checks")))
        self.assert_hidden([checks_path, self.home / "checks"], repos=[repo])

    def test_check_writer_writes_nothing(self):
        self.start_server()
        self.plan("""
def turn(ctx):
    ctx.init()
    if ctx.role == "checker":
        ctx.result("I could not write checks.")
        return
    ctx.sh("echo x > f.txt && git add -A && git commit -qm f && hrns done ok")
    ctx.result("Finished.")
""")
        self.project("shop")
        prd = self.add_prd("shop", "bare", writer=True)
        row = self.wait_prd(prd)
        self.assertEqual(row["outcome"], "delivered")
        self.assertIn("nothing checked it", row["outcome_detail"])
        self.assertIn("check writer wrote none", (self.home / "reports" / f"prd-{prd}.md").read_text())
        self.assertTrue(any("no checks" in line for line in self.notices()))


class Truncation(Harness):
    def test_check_output_cut(self):
        saved, full = self.tmp / "round.txt", self.tmp / "full.txt"
        self.start_server()
        self.plan(
            CLAIM_FIX_CLAIM.format(
                saved=saved, done=DONE, extra=f'open("{full}", "w").write(ctx.sh("hrns check-output long"))'
            )
        )
        self.project("shop")
        checks = self.checks(
            "long",
            'test -f "$1/fixed.txt" && exit 0\n# THE-CHECK-BODY\n'
            "python3 -c \"print('H' * 3000 + 'T' * 2000, end='')\"\nexit 1\n",
        )
        prd = self.add_prd("shop", "noisy", "--checks", str(checks))
        self.assertEqual(self.wait_prd(prd)["outcome"], "delivered")
        message = saved.read_text()
        self.assertIn("[first 3000 characters omitted; full output: hrns check-output long]\n" + "T" * 2000, message)
        self.assertNotIn("H", message.split("### long")[1].split("=====")[0])
        self.assertEqual(full.read_text().rstrip("\n"), "H" * 3000 + "T" * 2000)
        self.assertNotIn("THE-CHECK-BODY", full.read_text())


class CheckRuns(Harness):
    def test_check_writer_limit(self):
        self.start_server({"HRNS_CHECK_TIMEOUT": "300"})
        self.plan(f"""
def turn(ctx):
    ctx.init()
    if ctx.role == "checker":
        open("ok", "w").write("#!/bin/sh\\nexit 0\\n")
        ctx.sh("hrns checks ready ok")
        ctx.result("One check.")
        return
    ctx.sh("{DONE}")
    ctx.result("Finished.")
""")
        self.project("shop")
        self.wait_prd(self.add_prd("shop", "written", writer=True))
        brief = self.calls("checker")[0]["brief"]
        self.assertIn("Each check is stopped after 5 minutes.", brief)
        self.assertNotIn("few minutes", brief)

    def two_checks(self, first, second):
        folder = self.checks(*first)
        name, script = second
        (folder / name).write_text("#!/bin/sh\n" + script)
        (folder / name).chmod(0o755)
        return folder

    def counter(self, name):
        path = self.tmp / f"{name}.count"
        return path, f"n=$(cat {path} 2>/dev/null || echo 0); n=$((n+1)); echo $n > {path}\n"

    def test_unreliable_check(self):
        saved = self.tmp / "round.txt"
        count, bump = self.counter("flaky")
        self.start_server()
        self.plan(CLAIM_FIX_CLAIM.format(saved=saved, done=DONE, extra="pass"))
        self.project("shop")
        checks = self.two_checks(
            (
                "flaky",
                bump + 'if [ "$n" -eq 1 ]; then echo "flaky: first run failed"; exit 1; fi\n'
                'echo "flaky: run $n passed"\n',
            ),
            ("needs-fixed", 'test -f "$1/fixed.txt" || { echo "fixed.txt is missing"; exit 1; }\n'),
        )
        prd = self.add_prd("shop", "flaky", "--checks", str(checks))
        self.assertEqual(self.wait_prd(prd)["outcome"], "delivered")
        message = saved.read_text()
        self.assertIn("1 of 2 checks failed", message)
        self.assertIn("### needs-fixed", message)
        self.assertNotIn("### flaky", message)
        self.assertIn(
            "Unreliable: flaky. This check gave different results on the same commit; the check may be at "
            "fault. It is counted as passed.",
            message,
        )
        notices = [line for line in self.notices() if "flaky" in line and "failed and then passed" in line]
        self.assertEqual(len(notices), 1, self.notices())
        row = self.db().execute("SELECT * FROM checks WHERE name='flaky' AND round=1").fetchone()
        self.assertEqual((row["status"], row["passed"]), ("unreliable", 1))
        text = (self.home / "reports" / f"prd-{prd}.md").read_text()
        self.assertIn("### Unreliable: flaky", text)
        self.assertIn("flaky: first run failed", text)
        self.assertIn("flaky: run 2 passed", text)

    def test_real_failure(self):
        saved = self.tmp / "round.txt"
        count, bump = self.counter("broken")
        self.start_server()
        self.plan(CLAIM_FIX_CLAIM.format(saved=saved, done=DONE, extra=f'ctx.sh("cat {count} > {self.tmp}/runs")'))
        self.project("shop")
        checks = self.checks("broken", bump + 'test -f "$1/fixed.txt" || { echo "the widget is broken"; exit 1; }\n')
        prd = self.add_prd("shop", "broken", "--checks", str(checks))
        self.assertEqual(self.wait_prd(prd)["outcome"], "delivered")
        self.assertEqual((self.tmp / "runs").read_text().strip(), "2", "a failing check runs twice")
        message = saved.read_text()
        self.assertIn(
            "The finished work was checked (round 1). 1 of 1 checks failed. 2 more rounds of checks remain "
            "after this one is fixed. Fix the failures below, then run `hrns done` again.\n",
            message,
        )
        self.assertIn("### broken\n```\nthe widget is broken\n\n```", message)
        self.assertNotIn("Unreliable", message)
        row = self.db().execute("SELECT * FROM checks WHERE round=1").fetchone()
        self.assertEqual((row["status"], row["passed"], row["rerun_exit"]), ("failed", 0, 1))

    def test_timeout_not_rerun(self):
        saved = self.tmp / "round.txt"
        count, bump = self.counter("slow")
        self.start_server({"HRNS_CHECK_TIMEOUT": "1"})
        self.plan(CLAIM_FIX_CLAIM.format(saved=saved, done=DONE, extra=f'ctx.sh("cat {count} > {self.tmp}/runs")'))
        self.project("shop")
        checks = self.checks("slow", bump + 'test -f "$1/fixed.txt" && exit 0\nsleep 5\n')
        prd = self.add_prd("shop", "slow", "--checks", str(checks))
        self.assertEqual(self.wait_prd(prd)["outcome"], "delivered")
        self.assertEqual((self.tmp / "runs").read_text().strip(), "1", "a timeout is not rerun")
        message = saved.read_text()
        self.assertIn("### slow (timed out; not rerun)", message)
        self.assertIn("(timed out after 1 seconds)", message)
        row = self.db().execute("SELECT * FROM checks WHERE round=1").fetchone()
        self.assertEqual(row["status"], "timeout")
        self.assertIsNone(row["rerun_exit"])

    def test_commit_recorded(self):
        self.start_server()
        self.plan(f"""
def turn(ctx):
    ctx.init()
    ctx.sh("{DONE}")
    ctx.result("Finished.")
""")
        repo = self.project("shop")
        checks = self.two_checks(("one", "exit 0\n"), ("two", 'git -C "$1" rev-parse HEAD\n'))
        prd = self.add_prd("shop", "pinned", "--checks", str(checks))
        self.wait_prd(prd)
        head = self.git(repo, "rev-parse", "main").strip()
        rows = self.db().execute("SELECT * FROM checks ORDER BY name").fetchall()
        self.assertEqual([row["commit_id"] for row in rows], [head, head])
        self.assertEqual(rows[1]["output"].strip(), head, "the clone the check ran on is that commit")
        self.assertEqual(self.report(prd)["checks"]["rounds"][0]["commit"], head)
        self.assertIn(f"Round 1 on {head[:10]}", (self.home / "reports" / f"prd-{prd}.md").read_text())


if __name__ == "__main__":
    unittest.main()
