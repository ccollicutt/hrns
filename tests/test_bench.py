# pyright: basic
"""`hrns bench`: runs through the server, scores, comparisons, another seed and other briefs."""

import json
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import ROOT, SKILL_PLAN, Harness, make_bench  # noqa: E402

BENCH_SCORER = """#!/usr/bin/env python3
import argparse, json, pathlib
parser = argparse.ArgumentParser()
parser.add_argument("--product", required=True)
args = parser.parse_args()
product = pathlib.Path(args.product)
results = {str(n): {"passed": (product / name).is_file()} for n, name in ((1, "one.txt"), (2, "two.txt"))}
print(json.dumps({"runs": True, "passed": sum(r["passed"] for r in results.values()), "total": 2,
                  "requirements": results}))
"""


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


SHIPPED = ROOT / "hrns" / "briefs"
PLAN = SKILL_PLAN


def files(repo):
    """The files the run's repository started with: its first commit."""

    def git(*args):
        return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout

    first = git("rev-list", "--max-parents=0", "HEAD").split()[0]
    return sorted(git("ls-tree", "-r", "--name-only", first).split())


def default_lead(result):
    """The skill loads the report recorded for the run's lead, whatever its agent ID."""
    return next(iter(result["skills"].values()))["agents"]


class Bench(Harness):
    def make_bench(self):
        bench = self.tmp / "benchmarks" / "files"
        (bench / "reference").mkdir(parents=True)
        (bench / "PRD.md").write_text("# Files\n\n1. There is one.txt.\n2. There is two.txt.\n")
        (bench / "score").write_text(BENCH_SCORER)
        (bench / "score").chmod(0o755)
        (bench / "reference" / "one.txt").write_text("1")
        (bench / "reference" / "two.txt").write_text("2")
        return bench

    def test_bench_through_the_server(self):
        self.start_server()
        bench = self.make_bench()
        self.plan(BENCH_PLAN)
        out = self.tmp / "results"
        env = {"HRNS_BENCH_WORK": str(self.tmp / "work")}
        queued = self.hrns_ok("bench", str(bench), "--runs", "2", "--label", "base", "--out", str(out), env=env)
        self.assertEqual(queued.count("queued as project"), 2)
        projects = self.db().execute("SELECT * FROM projects WHERE name LIKE 'bench-files-%'").fetchall()
        self.assertEqual([json.loads(p["overrides"])["priority"] for p in projects], [-1, -1])
        result = self.hrns("bench", "wait", "--out", str(out), env=env, timeout=90)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        runs = sorted((out / "files").glob("*.json"))
        self.assertEqual(len(runs), 2)
        repos = []
        for path in runs:
            data = json.loads(path.read_text())
            self.assertEqual((data["score"]["passed"], data["score"]["total"]), (1, 2))
            self.assertEqual(data["escaped_requirements"], ["2"])
            self.assertEqual(data["outcome"], "delivered")
            self.assertEqual(data["hrns_checks"], {"source": "writer", "passed": 1, "total": 1, "rounds": 1})
            self.assertIn("Hrns's own checks", path.with_suffix(".md").read_text())
            repos.append(Path(data["repository"]))
        compare = self.hrns_ok("bench", "compare", *map(str, runs))
        self.assertIn("base: 2 runs", compare)
        self.assertIn("score: 1 (spread 0; 1 1)", compare)
        self.assertNotIn("bench-files", self.hrns_ok("project", "list"))
        self.assert_hidden([bench / "score", bench], repos=repos)

    def test_broken_reference(self):
        self.start_server()
        bench = self.make_bench()
        (bench / "reference" / "two.txt").unlink()
        self.plan(BENCH_PLAN)
        result = self.hrns(
            "bench",
            str(bench),
            "--runs",
            "2",
            "--out",
            str(self.tmp / "results"),
            env={"HRNS_BENCH_WORK": str(self.tmp / "work")},
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("reference does not pass", result.stdout)
        self.assertEqual(self.db().execute("SELECT count(*) FROM projects").fetchone()[0], 0)


class Skills(Harness):
    def bench(self, *options, label="run"):
        env = {"HRNS_BENCH_WORK": str(self.tmp / "work")}
        self.hrns_ok("bench", str(self.benchmark), "--label", label, "--out", str(self.out), *options, env=env)
        result = self.hrns("bench", "wait", "--out", str(self.out), env=env, timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        done = sorted((self.out / "files").glob("*.json"), key=lambda path: path.stat().st_mtime)
        return json.loads(done[-1].read_text())

    def setUp(self):
        super().setUp()
        self.benchmark = make_bench(self.tmp)
        self.out = self.tmp / "results"
        skill = self.benchmark / "seed" / ".claude" / "skills" / "windows-testing"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("---\nname: windows-testing\ndescription: Test on Windows.\n---\n")
        (self.benchmark / "seed" / "README.md").write_text("# Files\n")

    def test_seed_override(self):
        self.start_server()
        self.plan(PLAN)
        bare = self.bench("--seed", "none")
        self.assertEqual(files(bare["repository"]), ["PRD.md"])
        self.assertEqual(bare["seed"], {"hash": None, "skills": []})
        other = self.tmp / "other-seed"
        (other / ".claude" / "skills" / "deploying").mkdir(parents=True)
        (other / ".claude" / "skills" / "deploying" / "SKILL.md").write_text("---\nname: deploying\n---\n")
        (other / "Makefile").write_text("all:\n")
        seeded = self.bench("--seed", str(other))
        self.assertEqual(files(seeded["repository"]), [".claude/skills/deploying/SKILL.md", "Makefile", "PRD.md"])
        self.assertEqual(seeded["seed"]["skills"], ["deploying"])
        self.assertRegex(seeded["seed"]["hash"], r"^[0-9a-f]{12}$")
        default = self.bench()
        self.assertEqual(
            files(default["repository"]), [".claude/skills/windows-testing/SKILL.md", "PRD.md", "README.md"]
        )
        self.assertEqual(default["seed"]["skills"], ["windows-testing"])
        self.assertNotEqual(default["seed"]["hash"], seeded["seed"]["hash"])
        self.assertEqual(default["skills"], {"windows-testing": {"loads": 1, "agents": default_lead(default)}})

    def test_seed_hash_changes(self):
        self.start_server()
        self.plan(PLAN)
        seed = self.benchmark / "seed"
        first = self.bench("--seed", str(seed))
        (seed / ".claude" / "skills" / "windows-testing" / "SKILL.md").write_text(
            "---\nname: windows-testing\ndescription: Test on Windows, now with more detail.\n---\n"
        )
        second = self.bench("--seed", str(seed))
        self.assertNotEqual(first["seed"]["hash"], second["seed"]["hash"])
        self.assertEqual(first["seed"]["skills"], second["seed"]["skills"])

    def test_brief_variants(self):
        self.start_server()
        self.plan(PLAN)
        variant = self.tmp / "variant"
        variant.mkdir()
        (variant / "lead.md").write_text("You are the variant lead. Build it on {main_branch}.\n")
        varied = self.bench("--briefs", str(variant), label="briefs")
        leads = self.calls("lead")
        workers = self.calls("worker")
        self.assertTrue(leads and workers)
        self.assertEqual(leads[0]["brief"], "You are the variant lead. Build it on main.\n")
        shipped_worker = (SHIPPED / "worker.md").read_text().split("{task}")[0]
        self.assertTrue(workers[0]["brief"].startswith(shipped_worker), "workers keep the shipped brief")
        default = self.bench(label="briefs")
        self.assertNotEqual(varied["briefs"]["lead.md"], default["briefs"]["lead.md"])
        self.assertEqual(varied["briefs"]["worker.md"], default["briefs"]["worker.md"])
        self.assertEqual(default["briefs"], json.loads(json.dumps(default["briefs"])))
        compare = self.hrns_ok("bench", "compare", varied["run"], default["run"], "--out", str(self.out))
        self.assertIn("briefs #1: 1 run", compare)
        self.assertIn("briefs #2: 1 run", compare)


if __name__ == "__main__":
    unittest.main()
