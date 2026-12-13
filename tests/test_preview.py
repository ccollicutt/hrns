# pyright: basic
"""Owner previews use the initial turn inputs without starting or changing the run."""

import json
import socket
from pathlib import Path

from harness import Harness


class Preview(Harness):
    def test_queued_preview_matches_initial_turns(self):
        self.start_server()
        repo = self.project("shop")
        self.hrns_ok("project", "pause", "shop")
        (repo / "CLAUDE.md").write_text("Lead project instructions\n")
        (repo / ".hrns").mkdir(exist_ok=True)
        (repo / ".hrns" / "checker.md").write_text("Run `windows-test-runner` for acceptance.\n")
        skill = repo / ".claude" / "skills" / "test-on-windows" / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text("---\nname: windows-testing\ndescription: >-\n  Run tests\n  on Windows.\n---\n")
        prd = self.add_prd("shop", "cart", writer=True)
        before = dict(self.prd(prd))
        queued = self.hrns_ok("prd", "list", "shop")

        both = self.hrns_ok("prd", "preview", "shop/ca")
        lead = self.hrns_ok("prd", "preview", str(prd), "--role", "lead")
        checker = self.hrns_ok("prd", "preview", str(prd), "--role", "checker")
        for view in (lead, checker):
            self.assertIn("There is a file cart.txt.", view)
        self.assertIn("## Lead (claude)", both)
        self.assertIn("## Checker (claude)", both)
        self.assertIn("windows-testing — Run tests on Windows.", lead)
        self.assertIn(str(skill), lead)
        self.assertIn(str(repo / "CLAUDE.md"), lead)
        self.assertIn("Pending", checker)
        self.assertIn("windows-test-runner", checker)
        self.assertNotIn("windows-test-runner", lead)
        self.assertNotIn("windows-testing", checker)
        self.assertNotIn("## Lead", checker)
        self.assertNotIn("## Checker", lead)
        self.assertEqual(dict(self.prd(prd)), before)
        self.assertEqual(self.hrns_ok("prd", "list", "shop"), queued)
        self.assertEqual(self.calls(), [])
        self.assertFalse((self.home / "briefs").exists())
        self.assertFalse((self.home / "checks").exists())
        self.assertEqual(self.db().execute("SELECT count(*) FROM agents").fetchone()[0], 0)

        self.plan(
            """
from pathlib import Path

def turn(ctx):
    ctx.init()
    if ctx.role == "checker":
        Path("written-check").write_text("#!/bin/sh\\nexit 0\\n")
        ctx.sh("hrns checks ready written-check")
    else:
        ctx.sh("hrns done 'Finished.'")
    ctx.result()
"""
        )
        self.hrns_ok("project", "resume", "shop")
        self.wait_prd(prd)
        for role, view in (("lead", lead), ("checker", checker)):
            call = self.calls(role)[0]
            self.assertIn(f"Brief:\n{call['brief']}\nInitial prompt:\n{call['args'][-1]}\n\n### PRD and checks", view)
        self.assertFalse(Path(self.calls("checker")[0]["cwd"], ".claude").exists())
        self.assertIn(
            "Checker-written checks.\n- written-check",
            self.hrns_ok("prd", "preview", str(prd), "--role", "checker"),
        )

        token = self.calls("lead")[0]["agent"]
        denied = self.hrns("prd", "preview", str(prd), env={"HRNS_AGENT": token})
        self.assertNotEqual(denied.returncode, 0)
        self.assertIn("for the owner", denied.stderr)
        with socket.socket(socket.AF_UNIX) as conn:
            conn.connect(self.env["HRNS_SOCKET"])
            conn.sendall((json.dumps({"op": "prd.preview", "args": {"id": prd}, "agent": token}) + "\n").encode())
            with conn.makefile("r") as stream:
                reply = json.loads(stream.readline())
        self.assertFalse(reply["ok"])
        self.assertIn("for the owner", reply["error"])

    def test_owner_checks_and_current_backend(self):
        self.start_server()
        repo = self.project("shop")
        self.hrns_ok("project", "pause", "shop")
        checks = self.checks("hidden-check", "# private script body\nexit 0\n")
        (checks / "fixture.txt").write_text("Support fixture\n")
        prd = self.add_prd("shop", "cart", "--checks", str(checks))
        self.set_config("projects.shop", "agent", "codex")
        (repo / "AGENTS.md").write_text("Project instructions\n")
        skill = repo / ".agents" / "skills" / "review" / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text('---\nname: inspect-build\ndescription: "Inspect build output"\n---\n')
        lead = self.hrns_ok("prd", "preview", str(prd), "--role", "lead")
        checker = self.hrns_ok("prd", "preview", str(prd), "--role", "checker")
        self.assertIn("## Lead (codex)", lead)
        self.assertIn("the Codex allowance", lead)
        self.assertIn(str(repo / "AGENTS.md"), lead)
        self.assertIn("inspect-build — Inspect build output", lead)
        self.assertNotIn("hidden-check", lead)
        self.assertNotIn(str(checks), lead)
        self.assertIn("Owner-supplied checks", checker)
        self.assertIn("- hidden-check", checker)
        self.assertNotIn("fixture.txt", checker)
        self.assertNotIn("private script body", checker)
