# pyright: basic
"""The allowance: one hold for every project, taking turns, priority, and the holds for the session, the week,
sign-in and unknown exits."""

import json
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import COMMIT_AND_DONE, Harness  # noqa: E402

DONE = "date +%s%N >> f.txt && git add -A && git commit -qm f && hrns done ok"


class Allowance(Harness):
    def limit_until(self, reset_file):
        """The usage endpoint reads the session at 100% from when an agent writes a reset time to the file until
        then: the reading after its failed turn shows the limit (PRD-18)."""

        def answer(now):
            if reset_file.exists() and now < int(reset_file.read_text()):
                return (100.0, int(reset_file.read_text()), 20.0, now + 5 * 86400)
            return (10.0, now + 3600, 20.0, now + 5 * 86400)

        self.usage.answer = answer

    def test_shared_hold(self):
        self.start_server()
        reset_file = self.tmp / "reset"
        self.limit_until(reset_file)
        self.plan(f"""
import time
def turn(ctx):
    ctx.init()
    if ctx.n == 1 and '"alpha"' in ctx.prompt:
        reset = int(time.time()) + 4
        open("{reset_file}", "w").write(str(reset))
        ctx.result("You've hit your session limit · resets " + time.strftime("%H:%M:%S", time.gmtime(reset)) + " (UTC)",
                   error=True)
        return 1
    if ctx.n == 1:
        time.sleep(2)
        ctx.sh("echo working")
        ctx.result("Partway.")
        return
    ctx.sh("date +%s%N >> f.txt && git add -A && git commit -qm f && hrns done ok")
    ctx.result("Finished.")
""")
        self.project("a")
        self.project("b")
        pb = self.add_prd("b", "beta")
        self.wait_for(lambda: self.db().execute("SELECT 1 FROM agents WHERE state='running'").fetchone())
        pa = self.add_prd("a", "alpha")
        for prd in (pa, pb):
            self.assertEqual(self.wait_prd(prd)["outcome"], "delivered")
        reset = int(reset_file.read_text())
        leads = self.calls("lead")
        self.assertEqual(len(leads), 4)
        by_agent = {}
        for call in leads:
            by_agent.setdefault(call["agent"], []).append(call)
        self.assertEqual(len(by_agent), 2)
        for first, second in by_agent.values():
            self.assertLess(first["time"], reset - 2, "both leads were working when the limit hit")
            self.assertGreaterEqual(second["time"], reset, "neither project resumed before the reset")
            self.assertEqual(
                second["session"],
                json.loads((self.home / "logs" / f"agent-{self.agent_id(first)}.jsonl").read_text().splitlines()[0])[
                    "session_id"
                ],
            )
        self.assertNotEqual(*[calls[1]["session"] for calls in by_agent.values()])

    def agent_id(self, call):
        return self.db().execute("SELECT id FROM agents WHERE token=?", (call["agent"],)).fetchone()[0]

    def hold_launches_until_usage(self):
        state = {"up": False}
        self.usage.answer = lambda now: (10.0, now + 3600, 20.0, now + 86400) if state["up"] else 503
        self.start_server({"HRNS_USAGE_INTERVAL": "1"})
        return state

    def test_taking_turns(self):
        state = self.hold_launches_until_usage()
        self.set_config("account", "max_agents", 1)
        self.plan("""
def turn(ctx):
    ctx.init()
    if ctx.n == 1:
        ctx.sh("echo step one")
        ctx.result("Partway.")
        return
    ctx.sh("date +%s%N >> f.txt && git add -A && git commit -qm f && hrns done ok")
    ctx.result("Finished.")
""")
        self.project("one")
        self.project("two")
        p1 = self.add_prd("one", "p1")
        p2 = self.add_prd("two", "p2")
        status = self.hrns_ok("status")
        self.assertIn("no usage reading", status)
        state["up"] = True
        self.wait_prd(p1)
        self.wait_prd(p2)
        order = [call["cwd"].split("/")[-1] for call in self.calls("lead")]
        self.assertEqual(order, ["one", "two", "one", "two"])
        starts = self.db().execute("SELECT started_at, ended_at FROM turns ORDER BY id").fetchall()
        for earlier, later in zip(starts, starts[1:], strict=False):
            self.assertGreaterEqual(later["started_at"], earlier["ended_at"], "never more than one agent at once")

    def test_priority_goes_first(self):
        state = self.hold_launches_until_usage()
        self.set_config("account", "max_agents", 1)
        self.plan(COMMIT_AND_DONE)
        self.project("low", "--priority", "0")
        self.project("high", "--priority", "1")
        low = self.add_prd("low", "low1")
        high = self.add_prd("high", "high1")
        time.sleep(1)
        state["up"] = True
        self.wait_prd(low)
        self.wait_prd(high)
        self.assertEqual([call["cwd"].split("/")[-1] for call in self.calls("lead")], ["high", "low"])

    def test_working_time_excludes_holds(self):
        self.start_server()
        reset_file = self.tmp / "reset"
        self.limit_until(reset_file)
        unit = 1.0
        self.plan(f"""
import time
def turn(ctx):
    ctx.init()
    if ctx.n == 1:
        ctx.sh("echo start")
        reset = int(time.time() + {3 * unit}) + 1
        open("{reset_file}", "w").write(str(reset))
        ctx.result("You've hit your session limit · resets " + time.strftime("%H:%M:%S", time.gmtime(reset)) + " (UTC)",
                   error=True)
        return 1
    ctx.sh("date +%s%N >> f.txt && git add -A && git commit -qm f && hrns done ok")
    ctx.result("Finished.")
""")
        self.project("timed", "--hours", str(2 * unit / 3600))
        prd = self.add_prd("timed", "t1")
        row = self.wait_prd(prd)
        self.assertEqual(row["outcome"], "delivered", row["outcome_detail"])
        report = self.report(prd)
        self.assertGreaterEqual(report["hold_seconds"]["limit"], 3 * unit)
        self.assertLess(report["working_seconds"], 2 * unit)
        self.assertGreater(report["seconds"], 2 * unit)


class Holds(Harness):
    def test_session_hold_and_resume(self):
        moments = {}

        def answer(now):
            if "start" not in moments:
                moments["start"] = now
            if now - moments["start"] < 1.0:
                return (5.0, now + 3600, 10.0, now + 86400)
            if "reset" not in moments:
                moments["reset"] = now + 3
            if now < moments["reset"]:
                return (92.0, moments["reset"], 10.0, now + 86400)
            return (5.0, now + 5 * 3600, 10.0, now + 86400)

        self.usage.answer = answer
        self.start_server({"HRNS_USAGE_INTERVAL": "1"})
        self.plan(f"""
import time
def turn(ctx):
    ctx.init()
    if ctx.n == 1:
        time.sleep(1.5)
        ctx.sh("echo working")
        ctx.result("Partway.")
        return
    ctx.sh("{DONE}")
    ctx.result("Finished.")
""")
        self.project("shop")
        prd = self.add_prd("shop", "held")
        self.assertEqual(self.wait_prd(prd)["outcome"], "delivered")
        first, second = self.calls("lead")
        self.assertGreaterEqual(second["time"], moments["reset"])
        self.assertIn("--resume", second["args"])
        self.assertEqual(second["session"], self.db().execute("SELECT session_id FROM agents").fetchone()[0])
        hold = self.db().execute("SELECT * FROM holds WHERE reason='session'").fetchone()
        self.assertIn("session 92% of 90% cap", hold["detail"])
        self.assertIsNotNone(hold["ended_at"])

    def test_no_reading_no_launch(self):
        self.usage.answer = lambda now: 503
        self.start_server({"HRNS_USAGE_INTERVAL": "1", "HRNS_STALE_SECONDS": "2"})
        self.plan(COMMIT_AND_DONE)
        self.project("shop")
        prd = self.add_prd("shop", "waiting")
        time.sleep(3)
        status = self.hrns_ok("status")
        self.assertIn("reading missing", status)
        self.assertIn("HTTP 503", status)
        self.assertEqual(self.calls(), [])
        self.hrns_ok("prd", "stop", str(prd))
        self.assertIn("no_reading", self.report(prd)["hold_seconds"])

    def test_status_shows_a_hold_before_the_first_tick(self):
        def slow_failure(now):
            time.sleep(3)
            return 503

        self.usage.answer = slow_failure
        self.start_server()
        self.project("shop")
        status = self.hrns_ok("status")
        self.assertIn("holding: no usage reading yet", status)
        self.assertIn("shop (priority 0): idle", status)

    def test_weekly_cap_past_the_wall_clock_limit(self):
        self.usage.answer = lambda now: (10.0, now + 3600, 60.0, now + 6 * 86400)
        self.start_server(config="weekly_cap = 50\n[pacing]\nenabled = false\n")
        self.plan(COMMIT_AND_DONE)
        self.project("shop", "--hours", "1")
        prd = self.add_prd("shop", "capped")
        row = self.wait_prd(prd)
        self.assertEqual(row["outcome"], "out of allowance")
        self.assertEqual(self.calls(), [])
        notices = self.notices()
        self.assertEqual(len([n for n in notices if "holding at the weekly cap" in n]), 1, notices)
        self.assertEqual(len([n for n in notices if "ended: out of allowance" in n]), 1, notices)

    def test_config_reload_requeues_allowance_failure_once(self):
        self.usage.answer = lambda now: (10.0, now + 3600, 60.0, now + 6 * 86400)
        self.start_server(config="weekly_cap = 50\n[pacing]\nenabled = false\n")
        self.plan(COMMIT_AND_DONE)
        self.project("shop", "--hours", "1")
        prd = self.add_prd("shop", "capped")
        self.assertEqual(self.wait_prd(prd)["outcome"], "out of allowance")

        self.hrns_ok("config", "reload")
        self.assertEqual(self.db().execute("SELECT count(*) FROM prds").fetchone()[0], 1)

        self.set_config("account", "weekly_cap", 80)
        retry = self.db().execute("SELECT id FROM prds WHERE retry_of=?", (prd,)).fetchone()[0]
        self.hrns_ok("config", "reload")
        self.assertEqual(self.prd(retry)["state"], "queued")
        self.hrns_ok("project", "resume", "shop")
        self.assertEqual(self.wait_prd(retry)["outcome"], "delivered")
        self.assertEqual(self.db().execute("SELECT count(*) FROM prds").fetchone()[0], 2)

    def test_config_reload_requeues_on_agent_change(self):
        self.usage.answer = lambda now: (10.0, now + 3600, 60.0, now + 6 * 86400)
        self.start_server(config="weekly_cap = 50\n[pacing]\nenabled = false\n")
        self.project("shop", "--hours", "1")
        prd = self.add_prd("shop", "capped")
        self.assertEqual(self.wait_prd(prd)["outcome"], "out of allowance")
        self.hrns_ok("project", "pause", "shop")

        self.set_config("projects.shop", "agent", "codex", reload=False)
        self.assertIn("a retry of", self.hrns_ok("config", "reload"))
        retry = self.db().execute("SELECT state FROM prds WHERE retry_of=?", (prd,)).fetchone()
        self.assertEqual(retry["state"], "queued")

    def test_server_start_requeues_after_agent_change(self):
        self.usage.answer = lambda now: (10.0, now + 3600, 60.0, now + 6 * 86400)
        self.start_server(config="weekly_cap = 50\n[pacing]\nenabled = false\n")
        self.project("shop", "--hours", "1")
        prd = self.add_prd("shop", "capped")
        self.assertEqual(self.wait_prd(prd)["outcome"], "out of allowance")
        self.hrns_ok("project", "pause", "shop")
        self.stop_server()

        self.set_config("projects.shop", "agent", "codex", reload=False)
        self.start_server()
        retry = self.db().execute("SELECT state FROM prds WHERE retry_of=?", (prd,)).fetchone()
        self.assertEqual(retry["state"], "queued")

    def test_signin(self):
        signed_out = self.tmp / "signed-out"  # the reading after the failed turn is refused with 401 (PRD-18)
        self.usage.answer = lambda now: 401 if signed_out.exists() else (10.0, now + 3600, 20.0, now + 86400)
        self.start_server()
        self.plan(f"""
def turn(ctx):
    ctx.init()
    if ctx.n == 1:
        open("{signed_out}", "w").write("1")
        ctx.result("Invalid API key · Please run /login", error=True)
        return 1
    ctx.sh("{DONE}")
    ctx.result("Finished.")
""")
        self.project("shop")
        prd = self.add_prd("shop", "signin-test")
        self.wait_for(
            lambda: self.db().execute("SELECT 1 FROM holds WHERE reason='signin' AND ended_at IS NULL").fetchone()
        )
        time.sleep(2)
        self.assertEqual(len(self.calls()), 1)
        self.assertIn("sign-in", self.hrns_ok("status"))
        signed_out.unlink()
        self.write_credentials("token-2")
        self.assertEqual(self.wait_prd(prd)["outcome"], "delivered")
        self.assertEqual(len(self.calls()), 2)
        self.assertEqual(len([n for n in self.notices() if "login" in n]), 1)

    def test_unknown_fast_exits(self):
        self.start_server({"HRNS_BACKOFF_BASE": "2"})
        self.plan("""
def turn(ctx):
    print("segfault-ish mystery output", flush=True)
    return 1
""")
        self.project("shop")
        prd = self.add_prd("shop", "mystery")
        holds = self.wait_for(
            lambda: (lambda rows: rows if len(rows) >= 2 else None)(
                self.db().execute("SELECT * FROM holds WHERE reason='unknown' ORDER BY id").fetchall()
            ),
            timeout=40,
        )
        self.assertAlmostEqual(holds[0]["expected_end"] - holds[0]["started_at"], 2, delta=1)
        self.assertAlmostEqual(holds[1]["expected_end"] - holds[1]["started_at"], 4, delta=1)
        calls = self.calls()
        self.assertGreaterEqual(len(calls), 6)
        self.assertGreaterEqual(calls[3]["time"] - calls[2]["time"], 1.5)
        event = self.db().execute("SELECT data FROM events WHERE kind='unknown_exits'").fetchone()
        self.assertIn("segfault-ish mystery output", json.loads(event["data"])["messages"][0])
        self.hrns_ok("prd", "stop", str(prd))


if __name__ == "__main__":
    unittest.main()
