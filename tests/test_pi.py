# pyright: basic
"""pi as a third agent (PRD-19): its lines read as events, a PRD built with it, its command, its hooks through the
shipped extension, no allowance to read, failures judged by `pi auth check`, models passed as written, the bench."""

import json
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import ROOT, Harness, make_bench  # noqa: E402

sys.path.insert(0, str(ROOT))
from hrns.agents import Turn  # noqa: E402
from hrns.backends import get  # noqa: E402

FAKE_PI = Path(__file__).resolve().parent / "fake_pi.py"
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "pi-skill-load.jsonl"
EXTENSION = ROOT / "hrns" / "backends" / "pi_hook.ts"

# The check writer writes one check; the lead reads a skill and commits in its first turn, which ends without
# `hrns done`, so hrns resumes it; the second turn retries a request, as pi does itself, and claims done.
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
    ctx.retry("overloaded_error")
    ctx.sh("hrns done 'one.txt is there'")
    ctx.result("Finished.")
"""

COMMIT_AND_DONE = """
def turn(ctx):
    ctx.init()
    ctx.sh(f"echo hi > built-{ctx.agent}.txt && git add -A && git commit -qm built && hrns done 'built it'")
    ctx.result("Finished.")
"""

# The lead's first turn runs a command, then its request fails; later turns build.
FAILS_FIRST = """
def turn(ctx):
    ctx.init()
    if ctx.role == "lead" and ctx.n == 1:
        ctx.sh("true")
        ctx.result("401 Unauthorized", error=True)
        return 0
    ctx.sh("echo hi > built.txt && git add -A && git commit -qm built && hrns done 'built it'")
    ctx.result("Finished.")
"""

# pi refuses a model it can't find before the turn starts: nothing on stdout, exit 1.
UNKNOWN_MODEL = """
import sys
def turn(ctx):
    print('Error: Model "x/y" not found. Use --list-models to see available models.', file=sys.stderr)
    return 1
"""


def events_of(lines):
    turn = Turn()
    parse = get("pi").turn_parser(lambda data: None)
    found = []
    for line in lines:
        events = parse(line)
        found += events
        turn.feed(events)
    return turn, found


class Parsing(unittest.TestCase):
    def test_recorded_turn(self):
        """A real pi 1.6.0 turn: a skill read, a bash call, text, agent_end."""
        turn, found = events_of(FIXTURE.read_text().splitlines())
        turn.finish(0)
        self.assertEqual(turn.session_id, "01a26af6-dbdc-7124-9e7d-e4606e10177b")
        self.assertEqual(turn.tool_calls, 2)
        self.assertEqual([e["name"] for e in found if e["kind"] == "tool"], ["read", "bash"])
        self.assertEqual(turn.skills, ["greet"])
        self.assertEqual(turn.model, "mo/inkling-pi")
        self.assertEqual([e["name"] for e in found if e["kind"] == "model"], ["mo/inkling-pi"], "once per turn")
        self.assertIn("Bonjour from the greet skill.", turn.final_message())
        self.assertFalse(turn.is_error)
        self.assertEqual(
            turn.tokens,
            {"input": 545 + 43 + 11, "output": 93 + 33 + 51, "cache_read": 1193 + 1830 + 1905, "cache_write": 0},
        )
        self.assertEqual(turn.cost, 0.0)

    def test_error_and_retry(self):
        """A last message that stopped on an error ends the turn as one; an agent_end pi will retry ends nothing."""
        failed = {"role": "assistant", "content": [], "stopReason": "error", "errorMessage": "Connection refused"}
        retried = json.dumps({"type": "agent_end", "messages": [failed], "willRetry": True})
        retry = json.dumps(
            {"type": "auto_retry_start", "attempt": 1, "delayMs": 2000, "errorMessage": "Connection refused"}
        )
        turn, found = events_of([retried, retry])
        self.assertEqual([e["kind"] for e in found], ["other"])
        self.assertIn("Connection refused", found[0]["line"])
        self.assertIsNone(turn.result_text)
        turn, found = events_of([json.dumps({"type": "agent_end", "messages": [failed], "willRetry": False})])
        self.assertTrue(turn.is_error)
        self.assertEqual(turn.result_text, "Connection refused")

    def test_exit_without_agent_end(self):
        turn = Turn()
        turn.stderr = ['Error: Model "x/y" not found. Use --list-models to see available models.']
        turn.finish(1)
        turn.no_result("pi")
        self.assertTrue(turn.is_error)
        self.assertEqual(turn.result_text, turn.stderr[0])

    def test_cost(self):
        message = {
            "role": "assistant",
            "content": [{"type": "text", "text": "hi"}],
            "provider": "openai",
            "model": "gpt-x",
            "usage": {"input": 10, "output": 5, "cacheRead": 0, "cacheWrite": 0, "cost": {"total": 0.0125}},
        }
        line = json.dumps({"type": "message_end", "message": message})
        turn, _ = events_of([line, line])
        self.assertAlmostEqual(turn.cost, 0.025)
        self.assertEqual(turn.model, "openai/gpt-x")


class Pi(Harness):
    def setUp(self):
        super().setUp()
        (self.tmp / "bin" / "pi").symlink_to(FAKE_PI)
        FAKE_PI.chmod(0o755)
        self.pi_dir = self.tmp / "pi-agent"
        self.pi_dir.mkdir()
        (self.pi_dir / "auth.json").write_text("{}")
        self.auth_file = self.tmp / "pi-auth.json"
        self.env.update(
            {
                "PI_CODING_AGENT_DIR": str(self.pi_dir),
                "FAKE_PI_AUTH": str(self.auth_file),
                "HRNS_USAGE_INTERVAL": "1",
                "PI_SESSION_ID": "the-parent-session",
                "PI_CODING_AGENT": "true",
            }
        )

    def pi_calls(self, role=None):
        return [call for call in self.calls(role) if call.get("program") == "pi"]

    def hooks(self):
        path = Path(str(self.log) + ".hooks")
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def auth_checks(self):
        path = Path(str(self.log) + ".auth")
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def value(self, call, flag):
        return call["args"][call["args"].index(flag) + 1] if flag in call["args"] else None

    def test_prd_with_pi(self):
        """A PRD built by pi: the check writer, a skill, a resume with the first turn's session, the brief appended,
        pi's own default model (none passed), its tokens, the hook's text at the start and after a tool, and a retry
        pi made itself."""
        self.start_server()
        self.plan(RESUMED)
        repo = self.project("shop", "--agent", "pi")
        skill = repo / ".agents" / "skills" / "greet"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("---\nname: greet\ndescription: Greet.\n---\n")
        prd = self.add_prd("shop", "built-by-pi", writer=True)
        row = self.wait_prd(prd)
        self.assertEqual(row["outcome"], "delivered", self.server_log.read_text()[-3000:])
        self.assertEqual(self.calls(), self.pi_calls(), "only pi ran")
        first, second = self.pi_calls("lead")
        self.assertIsNone(first["session"])
        session = self.db().execute("SELECT session_id FROM agents WHERE role='lead'").fetchone()["session_id"]
        self.assertEqual(second["session"], session)
        for call in self.pi_calls():
            args = call["args"]
            self.assertEqual(args[:3], ["-p", "--mode", "json"])
            self.assertNotIn("--model", args)
            self.assertNotIn("--provider", args)
            self.assertNotIn("--approve", args)
            self.assertEqual(call["effort"], "high")
            self.assertEqual(call["extensions"], [str(EXTENSION)])
            self.assertEqual(self.value(call, "--skill"), ".agents/skills")
            self.assertEqual(args[-2], "--")
            self.assertEqual(call["env"].get("PI_SKIP_VERSION_CHECK"), "1")
            self.assertNotIn("PI_SESSION_ID", call["env"])
            self.assertNotIn("PI_CODING_AGENT", call["env"])
        lead = self.db().execute("SELECT id FROM agents WHERE role='lead'").fetchone()["id"]
        self.assertEqual(self.value(first, "--append-system-prompt"), str(self.home / "briefs" / f"agent-{lead}.md"))
        self.assertEqual(first["brief"], (self.home / "briefs" / f"agent-{lead}.md").read_text())
        self.assertIn("a share of the pi allowance", first["brief"])
        turns = self.db().execute("SELECT * FROM turns ORDER BY id").fetchall()
        self.assertEqual({t["backend"] for t in turns}, {"pi"})
        self.assertEqual({t["model"] for t in turns}, {"fake/default"})
        self.assertEqual({t["exit_kind"] for t in turns}, {"normal"})
        lead_turns = [t for t in turns if t["agent"] == lead]
        self.assertEqual(lead_turns[0]["tool_calls"], 2)
        messages = 4  # the hook's echo at the start, two tool calls and the last text
        self.assertEqual(
            (lead_turns[0]["tokens_in"], lead_turns[0]["tokens_out"], lead_turns[0]["tokens_cached"]),
            (500 * messages, 50 * messages, 1000 * messages),
        )
        self.assertIsNone(lead_turns[0]["cost"])
        self.assertEqual(lead_turns[1]["reason"], "no_done")
        skills = self.db().execute("SELECT skill FROM skill_uses").fetchall()
        self.assertEqual([s["skill"] for s in skills], ["greet"])
        heard = [hook for hook in self.hooks() if hook["role"] == "lead"]
        self.assertTrue(any(h["event"] == "before_agent_start" and "Elapsed" in h["text"] for h in heard), heard)
        self.assertTrue(any("pi: not metered" in h["text"] for h in heard), heard)
        self.assertEqual([h for h in self.hooks() if h["role"] == "checker"], [], "a check writer has no hooks")
        log = (self.home / "logs" / f"agent-{lead}.jsonl").read_text()
        self.assertIn("[hook before_agent_start] Elapsed", log)
        self.assertNotIn('"message_update"', log, "streamed chunks are not kept")
        shown = self.hrns_ok("log", str(lead))
        self.assertIn("pi retries (attempt 1", shown)
        self.assertIn("[skill greet]", shown)
        self.assertEqual(shown.count("== model fake/default"), 1, "named in every message, shown once")
        self.assertEqual(self.auth_checks(), [], "no turn failed")

    def test_pi_alone(self):
        """With pi the only agent in use there is no account to read: the scheduler still runs the queue."""
        self.start_server(config='\n[defaults]\nagent = "pi"\n')
        self.plan(COMMIT_AND_DONE)
        self.project("shop")
        prd = self.add_prd("shop", "pi-alone")
        self.assertEqual(self.wait_prd(prd)["outcome"], "delivered", self.server_log.read_text()[-3000:])
        self.assertEqual(self.hrns_ok("status").splitlines()[0], "pi: not metered")
        self.assertEqual(self.usage.requests, [], "nothing is read")
        self.assertNotIn("error", self.server_log.read_text())

    def test_models(self):
        """A pi model is passed as written and the model pi reports is recorded; a [defaults] Claude model is not
        a pi project's."""
        self.start_server(config='\n[defaults]\nmodel = "claude-sonnet-5-5"\n')
        self.plan(COMMIT_AND_DONE)
        self.project("shop", "--agent", "pi")
        shown = self.hrns_ok("config", "show")
        self.assertIn("model = (pi's default)    # [defaults] model is for claude; pi's own default", shown)
        prd = self.add_prd("shop", "default-model")
        self.assertEqual(self.wait_prd(prd)["outcome"], "delivered")
        self.assertEqual({call["model"] for call in self.pi_calls()}, {None})
        for model, ran in (
            ("mo/inkling-pi", "mo/inkling-pi"),
            ("anthropic/claude-opus-5-5", "anthropic/claude-opus-5-5"),
            ("claude-opus-5-5", "fake/claude-opus-5-5"),
        ):
            self.set_config("projects.shop", "model", model)
            prd = self.add_prd("shop", f"model-{model.replace('/', '-')}")
            self.assertEqual(self.wait_prd(prd)["outcome"], "delivered")
            call = self.pi_calls("lead")[-1]
            self.assertEqual(self.value(call, "--model"), model)
            self.assertNotIn("--provider", call["args"])
            turn = self.db().execute("SELECT * FROM turns ORDER BY id DESC LIMIT 1").fetchone()
            self.assertEqual((turn["model"], turn["model_requested"]), (ran, model))
            self.assertEqual(self.report(prd)["model"], ran)

    def test_not_metered(self):
        """One Claude and one pi project: readings for Claude only. A Claude limit doesn't hold pi, and pacing
        never does."""
        flag = self.tmp / "claude-full"
        self.usage.answer = lambda now: (100.0 if flag.exists() else 10.0, now + 3600, 20.0, now + 5 * 86400)
        self.start_server()
        self.plan(COMMIT_AND_DONE)
        self.project("claudeshop")
        self.project("pishop", "--agent", "pi")
        self.wait_for(lambda: self.db().execute("SELECT 1 FROM usage WHERE backend='claude'").fetchone())
        status = self.hrns_ok("status")
        self.assertIn("pi: not metered", status)
        self.assertIn("claude:", status)
        self.assertIn("pi: not metered", self.hrns_ok("pace"))
        self.assertIn("pi: not metered", self.hrns_ok("account", "show"))
        flag.write_text("1")
        self.wait_for(lambda: "holding: session 100%" in self.hrns_ok("status"))
        held = self.add_prd("claudeshop", "held")
        built = self.add_prd("pishop", "builds-anyway")
        self.assertEqual(self.wait_prd(built)["outcome"], "delivered")
        self.assertEqual(self.prd(held)["state"], "running")
        self.assertEqual(self.calls("lead"), self.pi_calls("lead"), "the Claude lead is held")
        db = self.db()
        self.assertIsNone(db.execute("SELECT 1 FROM usage WHERE backend='pi'").fetchone())
        self.assertIsNone(db.execute("SELECT 1 FROM hrns_pacing WHERE backend='pi'").fetchone())
        self.assertIsNone(db.execute("SELECT 1 FROM holds WHERE backend='pi'").fetchone())
        self.assertEqual(self.report(built)["usage_change"], "not metered")
        self.assertIn("not metered", (self.home / "reports" / f"prd-{built}.md").read_text())

    def test_signin_from_auth_check(self):
        """A failed turn with `pi auth check` answering invalid holds pi for its sign-in until auth.json changes."""
        self.auth_file.write_text(json.dumps({"status": "invalid", "reason": "invalid_state"}))
        self.start_server()
        self.plan(FAILS_FIRST)
        self.project("shop", "--agent", "pi")
        prd = self.add_prd("shop", "signin")
        self.wait_for(lambda: self.db().execute("SELECT 1 FROM turns WHERE exit_kind='signin'").fetchone())
        (check,) = self.auth_checks()
        self.assertEqual(check["args"], ["--model", "fake/default", "--json"])
        self.wait_for(lambda: "sign-in failed" in self.hrns_ok("status"))
        hold = self.db().execute("SELECT * FROM account_holds").fetchone()
        self.assertEqual((hold["kind"], hold["backend"]), ("signin", "pi"))
        self.assertIn('"status": "invalid"', hold["evidence"])
        time.sleep(2)
        self.assertEqual(len(self.pi_calls("lead")), 1, "held until the sign-in changes")
        self.auth_file.unlink()
        (self.pi_dir / "auth.json").write_text('{"mo": {"type": "api_key"}}')
        self.assertEqual(self.wait_prd(prd)["outcome"], "delivered")
        self.assertIsNone(self.db().execute("SELECT 1 FROM account_holds WHERE kind='limit'").fetchone())
        self.assertTrue(any("pi auth check --model" in line for line in self.notices()), self.notices())

    def test_ordinary_failure_when_ready(self):
        """The same failure with `pi auth check` ready is an ordinary failure: resumed, no hold for a limit."""
        self.start_server()
        self.plan(FAILS_FIRST)
        self.project("shop", "--agent", "pi")
        self.set_config("projects.shop", "model", "mo/inkling-pi")
        prd = self.add_prd("shop", "ordinary")
        self.assertEqual(self.wait_prd(prd)["outcome"], "delivered")
        (check,) = self.auth_checks()
        self.assertEqual(check["args"], ["--model", "mo/inkling-pi", "--json"])
        kinds = [
            t["exit_kind"]
            for t in self.db().execute(
                "SELECT * FROM turns WHERE agent IN (SELECT id FROM agents WHERE role='lead') ORDER BY id"
            )
        ]
        self.assertEqual(kinds, ["error", "normal"])
        self.assertIsNone(self.db().execute("SELECT 1 FROM account_holds").fetchone())

    def test_unknown_model(self):
        """pi refuses a model it can't find: the PRD stops on its first turn with pi's message, and isn't resumed."""
        self.start_server()
        self.plan(UNKNOWN_MODEL)
        self.project("shop", "--agent", "pi")
        self.set_config("projects.shop", "model", "x/y")
        prd = self.add_prd("shop", "unknown-model")
        row = self.wait_prd(prd)
        self.assertEqual(row["outcome"], "refused")
        self.assertIn('Error: Model "x/y" not found', row["outcome_detail"])
        self.assertEqual(len(self.pi_calls("lead")), 1)
        self.assertEqual(self.auth_checks(), [], "no session started, so no account was reached")
        self.assertIsNone(self.db().execute("SELECT 1 FROM account_holds").fetchone())
        self.assertIn('Model "x/y" not found', self.hrns_ok("status"))

    def test_bench(self):
        """`hrns bench --agent pi`: the seed's skill goes to .agents/skills; the result records the agent, the model
        that ran, its cost and no usage."""
        bench = make_bench(self.tmp, skill="write-files")
        self.env["FAKE_PI_COST"] = "0.01"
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
        self.hrns_ok("bench", str(bench), "--agent", "pi", "--model", "mo/inkling-pi", "--out", str(out), env=env)
        repo = next((self.tmp / "work" / "hrns-bench").glob("files-*"))
        self.assertTrue((repo / ".agents" / "skills" / "write-files" / "SKILL.md").is_file())
        self.assertFalse((repo / ".claude").exists())
        done = self.hrns("bench", "wait", "--out", str(out), env=env, timeout=90)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        result = json.loads(next((out / "files").glob("*.json")).read_text())
        self.assertEqual(result["agent"], "pi")
        self.assertEqual(result["model"], "mo/inkling-pi")
        self.assertEqual(result["usage_change"], "not metered")
        self.assertGreater(result["cost"], 0)
        self.assertEqual(result["skills"]["write-files"]["loads"], 1)
        markdown = next((out / "files").glob("*.md")).read_text()
        self.assertIn("agent pi", markdown)
        self.assertIn("not metered, cost", markdown)
        self.assertEqual({call["program"] for call in self.calls()}, {"pi"})
        compared = self.hrns_ok("bench", "compare", result["run"], "--out", str(out))
        self.assertIn("agent pi, lead mo/inkling-pi", compared)
        self.assertIn("cost", compared)


if __name__ == "__main__":
    unittest.main()
