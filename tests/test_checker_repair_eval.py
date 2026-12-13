# pyright: basic
"""A repeatable checker-repair eval using a real daemon and scripted agents."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import Harness  # noqa: E402

CHECK = """#!/usr/bin/env python3
import subprocess
import sys
from pathlib import Path

try:
    fixture = bytes.fromhex({fixture!r})
except ValueError as error:
    print({prefix!r} + str(error))
    sys.exit(1)

product = Path(sys.argv[1]) / "operator.py"
actual = bytes.fromhex(subprocess.check_output([sys.executable, product], text=True).strip())
if actual != fixture:
    sys.exit("product assertion: operator returned the wrong value")
"""
EXPECTED = "ab" * 32
MALFORMED = EXPECTED + "a"
SETUP = "HRNS_SETUP_FAILURE: load operator fixture: "


class CheckerRepairEval(Harness):
    def scenario(self, *, updated=EXPECTED, first_product=EXPECTED, prefix=SETUP, rounds=0, retry_runner=False):
        self.start_server()
        original = CHECK.format(fixture=MALFORMED, prefix=prefix)
        repair = CHECK.format(fixture=updated, prefix=prefix)
        self.plan(f"""
import subprocess
import sys
from pathlib import Path

def turn(ctx):
    ctx.init()
    if ctx.role == "checker":
        if ctx.n == 1:
            if {retry_runner!r}:
                assert "Initial runner instructions" in ctx.prompt
            Path("probe").write_text({original!r})
            ctx.sh("hrns checks ready probe")
        elif {retry_runner!r} and ctx.n == 2:
            ctx.result("Waiting for native Windows runner instructions.")
            return
        else:
            assert {prefix!r} in ctx.prompt
            if {retry_runner!r}:
                assert "Use the native Windows runner" in ctx.prompt
            # The copied directories can have identical timestamps. Use the draft named in this turn.
            directory = Path(ctx.prompt.split("Repair the check setup in ", 1)[1].split(" for product commit ", 1)[0])
            (directory / "probe").write_text({repair!r})
            ctx.sh("hrns checks ready " + str(directory / "probe"))
    else:
        if ctx.n > 1:
            assert "product assertion: operator returned the wrong value" in ctx.prompt
        value = {first_product!r} if ctx.n == 1 else {EXPECTED!r}
        Path("operator.py").write_text("print(" + repr(value) + ")\\n")
        assert subprocess.check_output([sys.executable, "operator.py"], text=True).strip() == value
        ctx.sh("git add operator.py && git commit -qm operator && hrns done ok")
    ctx.result("Done.")
""")
        repo = self.project("shop", "--rounds", str(rounds), "--on-failure", "pause")
        if retry_runner:
            directory = repo / ".hrns"
            directory.mkdir(exist_ok=True)
            (directory / "checker.md").write_text("Initial runner instructions.\n")
        prd = self.add_prd("shop", "operator", writer=True)
        return prd, repo

    def repair_evidence(self, prd):
        before, after = self.calls("checker")
        self.assertEqual((before["agent"], before["cwd"]), (after["agent"], after["cwd"]))
        self.assertIn("--resume", after["args"])
        event = self.db().execute("SELECT data FROM events WHERE kind='fixture_repair' AND prd=?", (prd,)).fetchone()
        return json.loads(event["data"])

    def test_local_pass_with_broken_fixture_delivers_same_commit(self):
        prd, repo = self.scenario()
        self.assertEqual(self.wait_prd(prd)["outcome"], "delivered")
        evidence = self.repair_evidence(prd)
        check = self.db().execute("SELECT round, commit_id FROM checks WHERE prd=?", (prd,)).fetchone()
        self.assertEqual((check["round"], check["commit_id"]), (1, evidence["commit"]))
        self.assertEqual(self.git(repo, "rev-parse", "HEAD").strip(), evidence["commit"])
        self.assertEqual(len(self.calls("lead")), 1)

    def test_repaired_fixture_exposes_real_product_failure(self):
        prd, repo = self.scenario(first_product="cd" * 32, rounds=1)
        self.assertEqual(self.wait_prd(prd)["outcome"], "delivered")
        evidence = self.repair_evidence(prd)
        self.assertEqual(len(self.calls("lead")), 2)
        rows = self.db().execute("SELECT round, passed, commit_id FROM checks WHERE prd=? ORDER BY round", (prd,))
        head = self.git(repo, "rev-parse", "HEAD").strip()
        self.assertEqual([tuple(row) for row in rows], [(1, 0, evidence["commit"]), (2, 1, head)])
        self.assertNotEqual(head, evidence["commit"])

    def test_persistent_fixture_failure_pauses_queue(self):
        prd, _ = self.scenario(updated="z")
        later = self.add_prd("shop", "later")
        outcome = self.wait_prd(prd)
        self.assertEqual(outcome["outcome"], "not delivered")
        self.assertIn("check setup blocked", outcome["outcome_detail"])
        self.repair_evidence(prd)
        self.assertEqual(len(self.calls("lead")), 1)
        self.assertEqual(self.prd(later)["state"], "queued")
        self.assertIn("paused", self.hrns_ok("project", "list"))

    def test_unmarked_fixture_failure_remains_a_normal_check_failure(self):
        prd, _ = self.scenario(prefix="fixture error: ")
        outcome = self.wait_prd(prd)
        self.assertEqual(outcome["outcome"], "not delivered")
        self.assertIn("1 of 1 checks still failed", outcome["outcome_detail"])
        self.assertEqual(len(self.calls("checker")), 1)

    def test_explicit_repair_reopens_attempt_and_resumes_paused_project(self):
        prd, repo = self.scenario(prefix="fixture error: ")
        self.assertEqual(self.wait_prd(prd)["outcome"], "not delivered")
        next_prd = self.add_prd("shop", "later", "--checks", str(self.checks("later", "sleep 5; exit 0\n")))
        self.assertEqual(self.prd(next_prd)["state"], "queued")
        original_commit = self.git(repo, "rev-parse", "HEAD").strip()
        self.hrns_ok("prd", "repair-checks", str(prd))
        self.assertEqual(self.wait_prd(prd)["outcome"], "delivered")
        self.assertEqual(self.repair_evidence(prd)["commit"], original_commit)
        rows = self.db().execute("SELECT round, passed, commit_id FROM checks WHERE prd=? ORDER BY round", (prd,))
        self.assertEqual([tuple(row) for row in rows], [(1, 0, original_commit), (2, 1, original_commit)])
        lead_turns = (
            self.db()
            .execute(
                "SELECT count(*) FROM turns t JOIN agents a ON a.id=t.agent WHERE a.prd=? AND a.role='lead'", (prd,)
            )
            .fetchone()[0]
        )
        self.assertEqual(lead_turns, 1)
        self.wait_for(lambda: self.prd(next_prd)["started_at"] is not None)
        self.assertGreaterEqual(self.prd(next_prd)["started_at"], self.prd(prd)["ended_at"])

    def test_second_manual_repair_loads_updated_project_runner_instructions(self):
        prd, repo = self.scenario(prefix="fixture error: ", retry_runner=True)
        self.assertEqual(self.wait_prd(prd)["outcome"], "not delivered")
        self.hrns_ok("prd", "repair-checks", str(prd))
        self.assertIn("checker could not repair", self.wait_prd(prd)["outcome_detail"])
        (repo / ".hrns" / "checker.md").write_text("Use the native Windows runner.\n")
        self.hrns_ok("prd", "repair-checks", str(prd))
        self.assertEqual(self.wait_prd(prd)["outcome"], "delivered")
        self.assertEqual(len({call["agent"] for call in self.calls("checker")}), 1)
