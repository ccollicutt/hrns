# pyright: basic
"""Models and effort by role: the lead, the workers and the check writer, and in bench runs."""

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import Harness, make_bench  # noqa: E402

OPUS, SONNET = "claude-opus-5-5", "claude-sonnet-5-5"


# The lead spawns one worker and waits for it; the check writer (when there is one) writes one check that passes.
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
    ctx.sh("hrns done ok")
    ctx.result("Finished.")
"""


def models(calls):
    return [
        (
            call["role"],
            call["args"][call["args"].index("--model") + 1] if "--model" in call["args"] else None,
            call["args"][call["args"].index("--effort") + 1],
        )
        for call in calls
    ]


BENCH_PLAN = """
def turn(ctx):
    ctx.init()
    if ctx.role == "checker":
        open("one", "w").write('#!/bin/sh\\ntest -f "$1/one.txt"\\n')
        ctx.sh("hrns checks ready one")
        ctx.result("One check.")
        return
    ctx.sh("echo 1 > one.txt && git add -A && git commit -qm one && hrns done 'both files are there'")
    ctx.result("Finished.")
"""


class Models(Harness):
    def test_models_by_role(self):
        self.start_server(config=f'[defaults]\nmodel = "{OPUS}"\nworker_model = "{SONNET}"\n')
        self.plan(WITH_A_WORKER)
        self.project("shop")
        prd = self.add_prd("shop", "roles", writer=True)
        self.assertEqual(self.wait_prd(prd)["outcome"], "delivered")
        launched = models(self.calls())
        self.assertIn(("checker", OPUS, "high"), launched)
        self.assertIn(("lead", OPUS, "high"), launched)
        self.assertIn(("worker", SONNET, "high"), launched)
        self.assertEqual(
            {(role, model) for role, model, _ in launched}, {("checker", OPUS), ("lead", OPUS), ("worker", SONNET)}
        )
        turns = (
            self.db().execute("SELECT a.role, t.model, t.effort FROM turns t JOIN agents a ON a.id=t.agent").fetchall()
        )
        self.assertEqual(
            {(t["role"], t["model"], t["effort"]) for t in turns},
            {("checker", OPUS, "high"), ("lead", OPUS, "high"), ("worker", SONNET, "high")},
        )
        report = self.report(prd)
        self.assertEqual(
            {(a["role"], a["model"]) for a in report["agents"]}, {("checker", OPUS), ("lead", OPUS), ("worker", SONNET)}
        )
        self.assertIn("## Agents", (self.home / "reports" / f"prd-{prd}.md").read_text())

    def test_one_model_by_default(self):
        self.start_server()
        self.plan(WITH_A_WORKER)
        self.project("plain")
        self.project("opus", "--model", OPUS)
        first = self.add_prd("plain", "defaults", writer=True)
        self.assertEqual(self.wait_prd(first)["outcome"], "delivered")
        self.assertEqual(
            set(models(self.calls())),
            {("checker", None, "high"), ("lead", None, "high"), ("worker", None, "high")},
        )
        count = len(self.calls())
        second = self.add_prd("opus", "all-opus", writer=True)
        self.assertEqual(self.wait_prd(second)["outcome"], "delivered")
        self.assertEqual({model for _, model, _ in models(self.calls()[count:])}, {OPUS})
        self.assertEqual({role for role, _, _ in models(self.calls()[count:])}, {"checker", "lead", "worker"})

    def test_bench_split(self):
        self.start_server(config=f'[defaults]\nmodel = "{OPUS}"\nworker_model = "{SONNET}"\n')
        bench = make_bench(self.tmp)
        self.plan(BENCH_PLAN)
        out = self.tmp / "results"
        env = {"HRNS_BENCH_WORK": str(self.tmp / "work")}
        self.hrns_ok("bench", str(bench), "--label", "split", "--worker-model", OPUS, "--out", str(out), env=env)
        self.hrns_ok("bench", str(bench), "--label", "split", "--out", str(out), env=env)
        result = self.hrns("bench", "wait", "--out", str(out), env=env, timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        runs = [json.loads(path.read_text()) for path in sorted((out / "files").glob("*.json"))]
        self.assertEqual(sorted((r["model"], r["worker_model"]) for r in runs), [(OPUS, OPUS), (OPUS, SONNET)])
        self.assertTrue(all(r["effort"] == r["worker_effort"] == "high" for r in runs))
        self.assertNotIn("claude-opus", self.config_file.read_text().split("[defaults]")[0])
        compare = self.hrns_ok("bench", "compare", *[r["run"] for r in runs], "--out", str(out))
        self.assertIn("split #1: 1 run", compare)
        self.assertIn("split #2: 1 run", compare)
        self.assertIn(f"workers {OPUS} high", compare)
        self.assertIn(f"workers {SONNET} high", compare)


if __name__ == "__main__":
    unittest.main()
