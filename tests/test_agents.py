# pyright: basic
"""What agents may do and see: scope, limits, workers and their news, notes tables, cut worker text, and their logs."""

import json
import subprocess
import sys
import time
import unittest
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import Harness  # noqa: E402

DONE = "date +%s%N >> f.txt && git add -A && git commit -qm f && hrns done ok"


class Agents(Harness):
    def test_agent_scope(self):
        self.start_server()
        out = self.tmp / "scope.json"
        self.plan(f"""
import json, subprocess
def run(command):
    done = subprocess.run(command, shell=True, capture_output=True, text=True)
    return {{"code": done.returncode, "out": done.stdout + done.stderr}}
def turn(ctx):
    ctx.init()
    if ctx.role == "worker":
        result = {{"worker_done": run("hrns done 'not mine'"), "worker_report": run("hrns report 'stuck'"),
                   "worker_spawn": run("hrns spawn 'more'")}}
        json.dump(result, open("{out}.worker", "w"))
        ctx.result("Worker finished.")
        return
    if ctx.n == 1:
        result = {{"prd_add": run("hrns prd add shop /etc/hostname"), "pause": run("hrns project pause shop"),
                   "status": run("hrns status")}}
        json.dump(result, open("{out}", "w"))
        ctx.sh("hrns spawn 'try things'")
        ctx.result("Waiting.")
        return
    lead_done = run("hrns done ok")
    json.dump(lead_done, open("{out}.lead", "w"))
    ctx.result("Finished.")
""")
        self.project("shop")
        prd = self.add_prd("shop", "scoped")
        self.assertEqual(self.wait_prd(prd)["outcome"], "delivered")
        lead = json.loads(out.read_text())
        for key in ("prd_add", "pause", "status"):
            self.assertNotEqual(lead[key]["code"], 0, key)
            self.assertIn("for the owner", lead[key]["out"])
        worker = json.loads(Path(f"{out}.worker").read_text())
        self.assertNotEqual(worker["worker_done"]["code"], 0)
        self.assertIn("not available to a worker", worker["worker_done"]["out"])
        self.assertNotEqual(worker["worker_spawn"]["code"], 0)
        self.assertEqual(worker["worker_report"]["code"], 0)
        self.assertEqual(json.loads(Path(f"{out}.lead").read_text())["code"], 0)
        self.assertEqual(self.prd(prd)["state"], "delivered")
        projects = self.hrns_ok("project", "list")
        self.assertNotIn("paused", projects)


class AgentView(Harness):
    def test_limits_are_shown(self):
        self.usage.answer = lambda now: (64.0, now + 2 * 3600, 31.0, now + 3 * 86400)
        self.start_server(config="weekly_cap = 50\n[pacing]\nenabled = false\n")
        out = self.tmp / "hook.txt"
        self.plan(f"""
def turn(ctx):
    ctx.init()
    hook = ctx.sh("echo '{{\\"hook_event_name\\": \\"UserPromptSubmit\\"}}' | hrns limits --hook")
    again = ctx.sh("echo '{{\\"hook_event_name\\": \\"PostToolUse\\"}}' | hrns limits --hook")
    plain = ctx.sh("hrns limits")
    open("{out}", "w").write(hook + "\\n=====\\n" + again + "\\n=====\\n" + plain)
    ctx.sh("{DONE}")
    ctx.result("Finished.")
""")
        repo = self.project("shop")
        prd = self.add_prd("shop", "limits")
        self.wait_prd(prd)
        hook, again, plain = out.read_text().split("\n=====\n")
        context = json.loads(hook)["hookSpecificOutput"]
        self.assertEqual(context["hookEventName"], "UserPromptSubmit")
        line = context["additionalContext"]
        for part in (
            "Elapsed",
            "of 12h working time",
            "deadline",
            "session 64% of 90% cap, resets",
            "UTC",
            "weekly 31% of 50% cap",
        ):
            self.assertIn(part, line)
        self.assertEqual(again.strip(), "", "the hook repeats only after 5 minutes, a 10% step or news")
        self.assertIn("session 64% of 90% cap", plain)
        settings = json.loads((repo / ".claude" / "settings.local.json").read_text())
        for event in ("UserPromptSubmit", "PostToolUse"):
            self.assertIn("limits --hook", settings["hooks"][event][0]["hooks"][0]["command"])

    def test_stale_reading_is_shown(self):
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        from hrns import store
        from hrns.limits import limits_line

        db = store.connect(self.tmp / "unit.db")
        now = time.time()
        db.execute(
            "INSERT INTO usage(window,percent,resets_at,observed_at) VALUES('session',40,?,?)", (now + 3600, now - 1000)
        )
        prd: Any = {"settings": json.dumps({"hours": 12}), "started_at": now - 60, "worked": 60, "work_since": None}
        self.assertIn("stale: read", limits_line(db, prd, now))

    def test_workers_and_news(self):
        self.start_server()
        hooks = self.tmp / "lead-hooks.txt"
        spawns = self.tmp / "spawns.txt"
        self.plan(f"""
import time
def turn(ctx):
    ctx.init()
    if ctx.role == "worker":
        time.sleep(1)
        ctx.sh("date +%s%N > w.txt && git add -A && git commit -qm w")
        ctx.result("Worker wrote its file on " + ctx.sh("git branch --show-current").strip())
        return
    if ctx.n == 1:
        a = ctx.sh("hrns spawn 'write file one'")
        b = ctx.sh("hrns spawn 'write file two'")
        open("{spawns}", "w").write(a + b)
        ctx.result("Waiting for workers.")
        return
    open("{hooks}", "a").write(ctx.sh("echo '{{}}' | hrns limits --hook") + "\\n")
    if ctx.sh("hrns workers").count("finished") == 2:
        ctx.sh("hrns done ok")
    ctx.result("Turn over.")
""")
        repo = self.project("shop", "--workers", "1")
        prd = self.add_prd("shop", "parallel")
        self.assertEqual(self.wait_prd(prd)["outcome"], "delivered")
        spawned = spawns.read_text()
        self.assertIn(f"started on branch hrns/p{prd}-w2", spawned)
        self.assertIn("queued", spawned)
        workers = self.db().execute("SELECT * FROM agents WHERE role='worker' ORDER BY id").fetchall()
        self.assertEqual([w["state"] for w in workers], ["finished", "finished"])
        self.assertGreaterEqual(workers[1]["started_at"], workers[0]["ended_at"])
        news = hooks.read_text()
        self.assertIn(f"Worker 2 (hrns/p{prd}-w2) finished: Worker wrote its file on hrns/p{prd}-w2", news)
        self.assertIn(f"Worker 3 (hrns/p{prd}-w3) finished", news)
        worker_calls = self.calls("worker")
        self.assertTrue(all(".hrns/worktrees/p" in c["cwd"] for c in worker_calls))
        self.assertIn("write file one", worker_calls[0]["brief"])
        self.assertIn(f"hrns/p{prd}-w2", self.git(repo, "branch", "--list"))

    def test_notes_tables_persist_across_prds(self):
        self.start_server()
        self.plan(f"""
import os, sqlite3
def turn(ctx):
    ctx.init()
    db = sqlite3.connect(os.environ["HRNS_DB"])
    db.execute("CREATE TABLE IF NOT EXISTS notes(t)")
    db.execute("INSERT INTO notes VALUES (1)")
    db.commit()
    ctx.sh("touch called")
    if '"first"' in ctx.prompt:
        ctx.sh("hrns report 'need a real API key for the weather service'")
    ctx.sh("{DONE}")
    ctx.result("Finished.")
""")  # noqa: S608  # a fake agent's plan, not SQL built from input
        repo = self.project("shop")
        first = self.add_prd("shop", "first")
        second = self.add_prd("shop", "second")
        self.wait_prd(first)
        self.wait_prd(second)
        self.assertEqual(self.report(first)["agent_tables"], [{"name": "notes", "rows": 1}])
        self.assertEqual(self.report(second)["agent_tables"], [{"name": "notes", "rows": 2}])
        self.assertIn("notes: 2 rows", (self.home / "reports" / f"prd-{second}.md").read_text())
        self.assertEqual(self.calls("lead")[0]["env"]["HRNS_DB"], str(repo / ".hrns" / "notes.db"))
        self.assertEqual(self.report(first)["blockers"][0]["text"], "need a real API key for the weather service")
        self.assertTrue(any("blocker" in line for line in self.notified.read_text().splitlines()))
        self.assertNotIn("hrns_", " ".join(t["name"] for t in self.report(second)["agent_tables"]))


class Truncation(Harness):
    def test_worker_text_cut(self):
        hook, listing, full = self.tmp / "hook.txt", self.tmp / "listing.txt", self.tmp / "full.txt"
        self.start_server()
        self.plan(f"""
def turn(ctx):
    ctx.init()
    if ctx.role == "worker":
        ctx.sh("echo w > w.txt && git add -A && git commit -qm w")
        ctx.result("W" * 3000)
        return
    if ctx.n == 1:
        ctx.sh("hrns spawn 'write a long summary'")
        ctx.result("Waiting.")
        return
    open("{hook}", "w").write(ctx.sh("echo '{{}}' | hrns limits --hook"))
    open("{listing}", "w").write(ctx.sh("hrns workers"))
    open("{full}", "w").write(ctx.sh("hrns workers --full 2"))
    ctx.sh("{DONE}")
    ctx.result("Finished.")
""")
        self.project("shop")
        prd = self.add_prd("shop", "wordy")
        self.assertEqual(self.wait_prd(prd)["outcome"], "delivered")
        news = json.loads(hook.read_text())["hookSpecificOutput"]["additionalContext"]
        self.assertIn("finished: " + "W" * 2000 + "\n[cut; full text: hrns workers --full 2]", news)
        self.assertNotIn("W" * 2001, news)
        self.assertIn("W" * 300 + "\n[cut; full text: hrns workers --full 2]", listing.read_text())
        self.assertNotIn("W" * 301, listing.read_text())
        self.assertEqual(full.read_text().strip(), "W" * 3000)
        self.assertIn("[cut; full text: hrns workers --full 2]", self.calls("lead")[1]["args"][-1])


class Logs(Harness):
    def test_log_by_role(self):
        prd, lead, workers = self.workers_running()
        out = self.hrns_ok("log", str(prd), "lead", "--no-follow")
        self.assertIn("[Bash]", out)
        self.assertIn("== result: Waiting for workers.", out)
        refused = self.hrns("log", str(prd), "worker")
        self.assertEqual(refused.returncode, 1, refused.stderr)
        self.assertIn(
            f"PRD {prd} has workers {workers[0]} and {workers[1]}: run `hrns log {workers[0]}`", refused.stderr
        )
        bad = self.hrns("log", "abc")
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn("no PRD named abc", bad.stderr)
        self.assertNotIn("Traceback", bad.stderr)
        self.go.touch()

    def test_log_stops(self):
        prd, lead, workers = self.workers_running()
        follower = subprocess.Popen(
            [sys.executable, "-m", "hrns", "log", str(workers[0])],
            env=self.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.processes.append(follower)
        time.sleep(1)
        self.assertIsNone(follower.poll(), "it keeps following while the agent runs")
        self.go.touch()
        self.wait_for(
            lambda: self.db().execute("SELECT state FROM agents WHERE id=?", (workers[0],)).fetchone()[0] == "finished",
            interval=0.05,
        )
        finished = time.time()
        out, err = follower.communicate(timeout=10)
        self.assertLessEqual(time.time() - finished, 2.0, "exits within 2 seconds of the agent finishing")
        self.assertEqual(follower.returncode, 0, err)
        self.assertEqual(out.strip().splitlines()[-1], f"== agent {workers[0]} finished")
        self.assertIn("worker waiting for the go-ahead", out)


if __name__ == "__main__":
    unittest.main()
