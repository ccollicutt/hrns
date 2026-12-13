# pyright: basic
"""`hrns status` and `hrns watch`: what a person sees of the account, the projects and the agents."""

import json
import re
import signal
import subprocess
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import COMMIT_AND_DONE, Harness  # noqa: E402


def clock(stamp):
    return time.strftime("%H:%M:%S", time.gmtime(stamp))


class Watching(Harness):
    def test_status(self):
        reset = int(time.time()) + 40
        limited = self.tmp / "limited"  # alpha's failure comes with a reading of the session at 100% (PRD-18)
        self.usage.answer = lambda now: (100.0 if limited.exists() else 10.0, reset, 20.0, now + 5 * 86400)
        self.start_server(config="[pacing]\nenabled = false\n")
        self.plan(f"""
import time
def turn(ctx):
    ctx.init()
    if '"alpha"' in ctx.prompt:
        open("{limited}", "w").write("1")
        ctx.result("You've hit your session limit · resets {clock(reset)} (UTC)", error=True)
        return 1
    ctx.sh("echo busy")
    time.sleep(30)
""")
        self.project("a")
        self.project("b")
        pb = self.add_prd("b", "beta")
        self.wait_for(lambda: self.db().execute("SELECT 1 FROM agents WHERE state='running'").fetchone())
        pa = self.add_prd("a", "alpha")
        self.wait_for(
            lambda: self.db().execute("SELECT 1 FROM holds WHERE reason='limit' AND ended_at IS NULL").fetchone()
        )
        self.wait_for(lambda: "[Bash]" in self.hrns_ok("status"))
        status = self.hrns_ok("status")
        lines = status.splitlines()
        self.assertTrue(lines[1].startswith("Session  100% of 90% cap · resets"), lines[1])
        self.assertTrue(lines[0].startswith("Week     20% of 100% cap"), lines[0])
        self.assertEqual(lines[2], "Agents   1 running, 6 allowed")
        self.assertIn(f"holding: limit reached, resets {time.strftime('%H:%M', time.gmtime(reset))} UTC", status)
        self.assertRegex(status, r"a \(priority 0\)\n  PRD \d+ alpha: holding")
        self.assertRegex(status, r"b \(priority 0\)\n  PRD \d+ beta: working")
        self.assertRegex(status, r"(?m)^  lead \[\d+\]\s+running\s+\S+\s+\[Bash\]")
        self.hrns_ok("prd", "stop", str(pa))
        self.hrns_ok("prd", "stop", str(pb))
        self.assertEqual(self.prd(pb)["outcome"], "stopped")
        self.assertIn("Outcome:** stopped", (self.home / "reports" / f"prd-{pb}.md").read_text())

    def test_watch(self):
        self.start_server()
        self.plan(COMMIT_AND_DONE)
        self.project("shop")
        self.project("other")
        with self.db() as db:
            for index in range(21):
                for project in ("shop", "other"):
                    db.execute(
                        """INSERT INTO events(project, kind, data, created_at)
                        SELECT id, 'history', ?, ? FROM projects WHERE name=?""",
                        (json.dumps({"text": f"{project} event {index}"}), time.time(), project),
                    )
        watcher = subprocess.Popen(
            [sys.executable, "-m", "hrns", "watch", "shop"],
            env=self.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.processes.append(watcher)
        time.sleep(0.5)
        prd = self.add_prd("shop", "watched", "--checks", str(self.checks("ok", 'test -f "$1/watched.txt"\n')))
        self.wait_prd(prd)
        time.sleep(0.3)
        watcher.send_signal(signal.SIGINT)
        out, _ = watcher.communicate(timeout=10)
        history = [line.rsplit(": ", 1)[1] for line in out.splitlines() if " history " in line]
        self.assertEqual(history, [f"shop event {index}" for index in range(1, 21)], out)
        kinds = [line.split(" ")[1] for line in out.splitlines() if line.strip()]
        self.assertEqual(kinds[:20], ["history"] * 20, out)
        wanted = ["prd_started", "agent_started", "done", "agent_exited", "check_result", "prd_ended"]
        positions = [kinds.index(kind) for kind in wanted]
        self.assertEqual(positions, sorted(positions), out)
        self.assertIn("check round 1: 1 of 1 passed", out)
        log = self.hrns_ok("log", "1", "--no-follow")
        self.assertIn("== session", log)
        self.assertIn("[Bash]", log)


class Status(Harness):
    def test_agents_numbered_in_status(self):
        prd, lead, workers = self.workers_running()
        status = self.hrns_ok("status")
        shown = self.hrns_ok("prd", "show", str(prd))
        numbers = {}
        for line in shown.splitlines():
            match = re.match(r"\s+(lead|checker|worker \d+ \(\S+\)) \[(\d+)\]", line)
            if match:
                numbers[match[1].split()[0]] = numbers.get(match[1].split()[0], []) + [int(match[2])]
        agent_lines = [line for line in status.splitlines() if re.match(r"\s+(lead|checker|worker) \[", line)]
        self.assertEqual(len(agent_lines), 3, status)
        for line in agent_lines:
            self.assertRegex(line, r"\[(\d+)\]")
        found = {int(number) for line in agent_lines for number in re.findall(r"\[(\d+)\]", line)}
        self.assertEqual(found, {lead, *workers})
        self.assertEqual(found, {n for ids in numbers.values() for n in ids}, shown)
        for worker in workers:
            self.assertIn(f"worker [{worker}] (p{prd}-w{worker})", status)
        self.go.touch()

    def test_states_agree(self):
        self.start_server()
        self.plan(COMMIT_AND_DONE)
        self.project("shop")
        started = self.tmp / "checks-started"
        prd = self.add_prd("shop", "slow", "--checks", str(self.checks("slow", f"touch {started}\nsleep 6\n")))
        self.wait_for(started.exists)
        status = self.hrns_ok("status")
        self.assertRegex(status, r"(?m)^Agents\s+0 running, \d+ allowed$")
        self.assertRegex(status, r"(?m)^\s+lead \[\d+\]\s+waiting for checks\s")
        self.assertIn(f"PRD {prd} slow: running hidden checks · worked", status)
        self.assertNotRegex(status, r"(?m)^\s+lead \[\d+\]\s+running\s")
        self.assertEqual(self.wait_prd(prd)["outcome"], "delivered")

    def test_status_fits(self):
        self.start_server()
        go = self.tmp / "go"
        self.plan(f"""
import os, time
def turn(ctx):
    ctx.init()
    ctx.text("A long latest line: " + "lorem ipsum dolor " * 20)
    while not os.path.exists("{go}"):
        time.sleep(0.1)
    ctx.result("Turn over.")
""")
        self.project("bench-rust-hello-windows-20261211-130540-d195d9", "--model", "claude-sonnet-5-5")
        self.add_prd("bench-rust-hello-windows-20261211-130540-d195d9", "rust-hello-windows-with-a-long-title")
        self.wait_for(lambda: "lorem" in self.hrns_ok("status"))
        status = self.hrns("status", env={"COLUMNS": "80"}).stdout
        lines = status.splitlines()
        self.assertEqual([line.split()[0] for line in lines[:3]], ["Week", "Session", "Agents"])
        after = lines[lines.index("") + 1 :]
        self.assertTrue(after)
        for line in after:
            self.assertLessEqual(len(line), 80, line)
        lead = next(line for line in after if re.match(r"\s+lead \[", line))
        self.assertTrue(lead.endswith("…"), lead)
        self.assertIn("sonnet-5-5", lead)
        self.assertNotIn("claude-sonnet", lead)
        self.assertRegex(status, r"tokens \d+ in · \d+ out · \d+ cache read · \d+ cache write")
        piped = self.hrns_ok("status")
        lead = next(line for line in piped.splitlines() if re.match(r"\s+lead \[", line))
        self.assertLessEqual(len(lead), 120)
        self.assertIn("lorem ipsum dolor", self.hrns_ok("prd", "show", "1"))
        self.assertIn(
            ("lorem ipsum dolor " * 20).strip(), self.hrns_ok("prd", "show", "1"), "prd show keeps the full line"
        )
        go.touch()


if __name__ == "__main__":
    unittest.main()
