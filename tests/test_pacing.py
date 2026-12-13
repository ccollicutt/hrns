# pyright: basic
"""Pacing the week's allowance, with a test clock that runs a week in seconds."""

import json
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import ROOT, Harness  # noqa: E402

sys.path.insert(0, str(ROOT))
from hrns.pacing import WEEK, target_now  # noqa: E402

DAY = 86400


# A lead whose first turn waits for a file, then commits without claiming done; its next turn claims done.
WAIT_THEN_DONE = """
import os, time
def turn(ctx):
    ctx.init()
    if ctx.n == 1:
        for _ in range(600):
            if os.path.exists("{go}"):
                break
            time.sleep(0.05)
        ctx.sh("echo one > one.txt && git add -A && git commit -qm one")
        ctx.result("Partway.")
        return
    ctx.sh("echo two > two.txt && git add -A && git commit -qm two && hrns done ok")
    ctx.result("Finished.")
"""


class Pace(Harness):
    def paced(self, speed, weekly, session=lambda v: (20.0, v + 3 * 3600), interval=120, stale=900, config=""):
        """Start hrnsd on a fast clock with scripted readings: weekly(v) and session(v) give (percent, reset)."""
        self.now = self.clock(speed)
        self.usage.answer = lambda real: (*session(self.now(real)), *weekly(self.now(real)))
        self.start_server({"HRNS_USAGE_INTERVAL": str(interval), "HRNS_STALE_SECONDS": str(stale)}, config=config)

    def changes(self):
        return self.db().execute("SELECT * FROM hrns_pacing ORDER BY id").fetchall()

    def readings(self, window="weekly"):
        return self.db().execute("SELECT count(*) FROM usage WHERE window=? AND error IS NULL", (window,)).fetchone()[0]

    def test_behind_catches_up(self):
        reset = {}
        state = {"weekly": 50.0}
        self.paced(600, lambda v: (state["weekly"], reset.setdefault("at", v + 4 * DAY)))
        self.wait_for(lambda: self.changes() and self.changes()[-1]["allowed"] == 0)
        self.assertEqual(self.changes()[-1]["reason"], "far ahead")
        state["weekly"] = 10.0
        row = self.wait_for(lambda: (lambda rows: rows[-1] if rows[-1]["allowed"] == 6 else None)(self.changes()))
        self.assertEqual(row["reason"], "behind")
        self.assertAlmostEqual(row["target_now"], 90 * 3 / 7, delta=0.5)
        self.assertLess(row["at"] - self.changes()[-2]["at"], 600, "catching up is not limited to a step per 10 min")
        status = self.hrns_ok("status")
        self.assertIn("Week     10% used, target now 39%", status)
        self.assertRegex(status, r"(?m)^Agents   \d+ running, 6 allowed$")

    def test_on_pace_holds_steady(self):
        reset = {}
        self.paced(600, lambda v: (target_now(90, reset.setdefault("at", v + 4 * DAY), v) + 0.5, reset["at"]))
        self.wait_for(lambda: self.readings() >= 10)
        rows = self.changes()
        self.assertEqual([(row["allowed"], row["reason"]) for row in rows], [(6, "on pace")])
        self.assertIn("on pace", self.hrns_ok("status"))

    def test_ahead_slows_down(self):
        reset = {}
        self.paced(600, lambda v: (target_now(90, reset.setdefault("at", v + 4 * DAY), v) + 8, reset["at"]))
        self.wait_for(lambda: [row["allowed"] for row in self.changes()] == [5, 4, 3, 2, 1], timeout=20)
        count = self.readings()
        self.wait_for(lambda: self.readings() >= count + 8)
        rows = self.changes()
        self.assertEqual([row["allowed"] for row in rows], [5, 4, 3, 2, 1], "never below 1")
        self.assertTrue(all(row["reason"] == "ahead" for row in rows))
        for before, after in zip(rows, rows[1:], strict=False):
            self.assertGreaterEqual(after["at"] - before["at"], 600, "at most one step down per 10 minutes")

    def test_far_ahead_holds(self):
        reset, state = {}, {"lead": 0.5}
        go = self.tmp / "go"
        self.paced(600, lambda v: (target_now(90, reset.setdefault("at", v + 4 * DAY), v) + state["lead"], reset["at"]))
        self.plan(WAIT_THEN_DONE.format(go=go))
        self.project("shop")
        prd = self.add_prd("shop", "paced")
        self.wait_for(lambda: self.calls("lead"))
        state["lead"] = 15
        self.wait_for(
            lambda: self.db().execute("SELECT 1 FROM holds WHERE reason='pace' AND ended_at IS NULL").fetchone()
        )
        self.assertEqual(self.changes()[-1]["allowed"], 0)
        self.assertIn("holding: 15 points ahead of pace", self.hrns_ok("status"))
        go.touch()
        self.wait_for(lambda: self.db().execute("SELECT 1 FROM turns WHERE ended_at IS NOT NULL").fetchone())
        time.sleep(2)
        self.assertEqual(len(self.calls("lead")), 1, "no agent starts or resumes while far ahead")
        turn = self.db().execute("SELECT * FROM turns").fetchone()
        self.assertEqual(turn["exit_kind"], "normal", "the running agent finished its turn; it was not stopped")
        caught_up = time.time()
        state["lead"] = 3
        self.assertEqual(self.wait_prd(prd)["outcome"], "delivered")
        second = self.calls("lead")[1]
        self.assertGreater(second["time"], caught_up)
        self.assertIn("Hrns paused new work for", second["args"][-1])
        self.assertEqual(self.changes()[-1]["allowed"], 1)

    def test_target_reached(self):
        go = self.tmp / "go"
        state = {"weekly": 85.0}
        start = time.time()
        self.now = self.clock(600)
        weekly_reset = self.now(start) + 3600

        def weekly(v):
            if v < weekly_reset:
                return state["weekly"], weekly_reset
            return 1.0, weekly_reset + WEEK

        self.usage.answer = lambda real: (20.0, self.now(real) + 3 * 3600, *weekly(self.now(real)))
        self.start_server({"HRNS_USAGE_INTERVAL": "120"})
        self.plan(WAIT_THEN_DONE.format(go=go))
        self.project("shop")
        prd = self.add_prd("shop", "all-week", "--hours", "none")
        self.wait_for(lambda: self.calls("lead"))
        state["weekly"] = 90.0
        self.wait_for(
            lambda: self.db().execute("SELECT 1 FROM holds WHERE reason='weekly' AND ended_at IS NULL").fetchone()
        )
        go.touch()
        self.assertEqual(self.wait_prd(prd, timeout=60)["outcome"], "delivered")
        first, second = self.calls("lead")
        self.assertGreaterEqual(self.now(second["time"]), weekly_reset, "nothing started before the weekly reset")
        self.assertIn("--resume", second["args"])
        self.assertIsNone(json.loads(self.prd(prd)["settings"])["hours"])
        self.assertIn("weekly target reached", [row["reason"] for row in self.changes()])

    def test_session_ceiling_still_binds(self):
        start = time.time()
        self.now = self.clock(600)
        session_reset = self.now(start) + 1800
        weekly_reset = self.now(start) + 4 * DAY
        self.usage.answer = lambda real: (
            *((90.0, session_reset) if self.now(real) < session_reset else (10.0, session_reset + 5 * 3600)),
            5.0,
            weekly_reset,
        )
        self.start_server({"HRNS_USAGE_INTERVAL": "120"})
        self.plan("""
def turn(ctx):
    ctx.init()
    ctx.sh("echo x > x.txt && git add -A && git commit -qm x && hrns done ok")
    ctx.result("Finished.")
""")
        self.project("shop")
        prd = self.add_prd("shop", "behind")
        self.assertEqual(self.wait_prd(prd, timeout=60)["outcome"], "delivered")
        self.assertGreaterEqual(self.now(self.calls("lead")[0]["time"]), session_reset)
        holds = self.db().execute("SELECT * FROM holds WHERE reason='session'").fetchall()
        self.assertEqual(len(holds), 1)
        self.assertIn("session ceiling", [row["reason"] for row in self.changes()])

    def test_manual_use_counts(self):
        reset, state = {}, {"extra": 0.0}
        self.paced(
            600, lambda v: (target_now(90, reset.setdefault("at", v + 4 * DAY), v) + state["extra"], reset["at"])
        )
        self.wait_for(lambda: self.readings() >= 3)
        self.assertEqual(self.changes()[-1]["allowed"], 6)
        state["extra"] = 15.0
        row = self.wait_for(lambda: (lambda rows: rows[-1] if rows[-1]["allowed"] < 6 else None)(self.changes()))
        self.assertGreater(row["lead"], 14)
        self.assertEqual(self.db().execute("SELECT count(*) FROM agents").fetchone()[0], 0, "no Hrns agent ran")
        self.assertIn("15 points ahead", self.hrns_ok("status"))

    def test_session_cost_learned(self):
        count = {"n": 0}
        reset = time.time() + 4 * DAY

        def answer(real):
            count["n"] = min(count["n"] + 1, 13)
            return 10.0 + count["n"], real + 3600, 20.0 + 0.08 * count["n"], reset

        self.usage.answer = answer
        self.start_server({"HRNS_USAGE_INTERVAL": "0.2"})
        self.wait_for(lambda: self.readings() >= 16)
        status = self.hrns_ok("status")
        weekly = 20.0 + 0.08 * 13
        self.assertIn("cost per session 8%", status)
        self.assertIn(f"≈ {(90 - weekly) / 8:.1f} sessions left", status)
        self.assertIn("Session cost: 8.0% of the week per full session", self.hrns_ok("pace"))

    def test_all_week_on_one_project(self):
        start = time.time()
        self.now = self.clock(100000)
        v0 = self.now(start)
        # Starting the server and adding the PRD takes up to about two days at this speed: the reset comes after.
        sessions = [v0 + 3 * DAY, v0 + 5 * DAY]
        weekly_reset = v0 + 4 * DAY

        def session(v):
            for reset in sessions:
                if reset - 5 * 3600 <= v < reset:
                    return 95.0, reset
            return 10.0, v - v % 18000 + 18000

        def weekly(v):
            if v < weekly_reset:
                return 30.0, weekly_reset
            return 2.0 + (v - weekly_reset) / DAY * 5, weekly_reset + WEEK

        self.usage.answer = lambda real: (*session(self.now(real)), *weekly(self.now(real)))
        self.start_server({"HRNS_USAGE_INTERVAL": "3600", "HRNS_STALE_SECONDS": str(4 * 3600)})
        self.plan("""
def turn(ctx):
    ctx.init()
    ctx.sh(f"echo {ctx.n} > n.txt && git add -A && git commit -qm 'turn {ctx.n}'")
    ctx.result("More to do.")
""")
        self.project("shop")
        prd = self.add_prd("shop", "forever", "--hours", "none")
        end = weekly_reset + WEEK
        self.wait_for(lambda: self.now() > end + 3600, timeout=40)
        row = self.prd(prd)
        self.assertEqual(row["state"], "running")
        self.assertIsNone(row["outcome"])
        holds = self.db().execute("SELECT * FROM holds WHERE reason='session' ORDER BY id").fetchall()
        self.assertGreaterEqual(len(holds), 2, "two scripted session holds")
        self.assertTrue(
            self.db()
            .execute("SELECT 1 FROM usage WHERE window='weekly' AND abs(resets_at-?)<60", (weekly_reset + WEEK,))
            .fetchone(),
            "the weekly reset was read",
        )
        launches = [self.now(call["time"]) for call in self.calls("lead")]
        self.assertTrue(any(t < weekly_reset for t in launches) and any(t > weekly_reset for t in launches))
        self.assertTrue(any(t > end - DAY for t in launches), "still working late in the second week")
        self.hrns_ok("prd", "stop", str(prd))

    def test_idle_notice(self):
        reset = {}
        self.paced(21600, lambda v: (50.0, reset.setdefault("at", v + 3 * DAY)), interval=3600, stale=4 * 3600)
        idle = "Queue empty with 40% of the week left at current pace"
        self.wait_for(lambda: idle in "\n".join(self.notices()))
        time.sleep(1.5)
        self.assertEqual(len([line for line in self.notices() if idle in line]), 1, "one notice, not one per reading")
        self.wait_for(lambda: len([line for line in self.notices() if idle in line]) == 2, timeout=15)
        sent = [
            row["created_at"]
            for row in self.db().execute(
                "SELECT * FROM events WHERE kind='notice' AND data LIKE '%Queue empty%' ORDER BY id"
            )
        ]
        self.assertGreaterEqual(sent[1] - sent[0], DAY)
        self.assertLess(sent[1] - sent[0], DAY + 3 * 3600)

    def test_pacing_off(self):
        reset = {}
        self.paced(
            600,
            lambda v: (60.0, reset.setdefault("at", v + 6 * DAY)),
            config="weekly_cap = 50\n[pacing]\nenabled = false\n",
        )
        self.plan("""
def turn(ctx):
    ctx.init()
    ctx.result("Finished.")
""")
        self.project("shop")
        self.add_prd("shop", "capped", "--hours", "none")
        self.wait_for(lambda: self.readings() >= 5)
        self.assertEqual({(row["allowed"], row["reason"]) for row in self.changes()}, {(6, "pacing off")})
        hold = self.db().execute("SELECT * FROM holds WHERE ended_at IS NULL").fetchone()
        self.assertEqual(hold["reason"], "weekly")
        self.assertIn("weekly 60% of 50% cap", hold["detail"])
        self.assertEqual(self.calls(), [])
        self.assertIn(", 6 allowed", self.hrns_ok("status"))
        self.assertNotIn("target now", self.hrns_ok("status"))

    def test_agents_see_the_pace(self):
        reset = time.time() + 4 * DAY
        self.usage.answer = lambda real: (41.0, real + 3600, target_now(90, reset, real), reset)
        self.start_server()
        out = self.tmp / "hook.txt"
        self.plan(f"""
def turn(ctx):
    ctx.init()
    open("{out}", "w").write(ctx.sh("echo '{{}}' | hrns limits --hook"))
    ctx.sh("echo x > x.txt && git add -A && git commit -qm x && hrns done ok")
    ctx.result("Finished.")
""")
        self.project("shop")
        prd = self.add_prd("shop", "no-deadline", "--hours", "none")
        self.wait_prd(prd)
        line = json.loads(out.read_text())["hookSpecificOutput"]["additionalContext"]
        when = time.strftime("%a %d %b %H:%M", time.gmtime(reset)) + " UTC"
        self.assertRegex(line, r"^Elapsed \d+s · session 41% of 90% cap, resets")
        self.assertIn(f"weekly {target_now(90, reset, time.time()):.0f}% (on pace for 90% by {when})", line)
        self.assertNotIn("deadline", line)
        self.assertNotIn("working time", line)
        brief = self.calls("lead")[0]["brief"]
        self.assertIn(
            "This work runs for as long as it takes; Hrns paces it across the week. Use the time to get it right.",
            brief,
        )
        self.assertNotIn("{hours}", brief)


if __name__ == "__main__":
    unittest.main()
