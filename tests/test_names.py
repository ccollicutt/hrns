# pyright: basic
"""PRD names: every PRD has a slug from its title, and every command that takes a PRD takes its number, its slug,
a prefix only its slug has, or `project/slug`."""

import json
import os
import pty
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import COMMIT_AND_DONE, ROOT, SKILL_PLAN, Harness, history  # noqa: E402

BEFORE_NAMES = "50c8ee9"  # the last commit before PRD-14 named PRDs

# The lead of a PRD whose title starts with "quick" commits and claims done; any other lead waits to be stopped.
WAITS = """
import time
def turn(ctx):
    ctx.init()
    if '"quick' in ctx.prompt:
        ctx.sh("date +%s%N >> f.txt && git add -A && git commit -qm f && hrns done ok")
        ctx.result("Finished.")
        return
    ctx.text("waiting to be stopped")
    time.sleep(120)
"""


class Names(Harness):
    def add(self, project, filename, *options):
        """`hrns prd add` with the file's own name, piped: returns the output and the PRD's number."""
        path = self.tmp / "files" / filename
        path.parent.mkdir(exist_ok=True)
        path.write_text(f"# {filename}\n\n1. There is a file out.txt.\n")
        out = self.hrns_ok(
            "prd", "add", project, str(path), "--checks", str(self.checks("passes", "exit 0\n")), *options
        )
        return out, int(out.strip().splitlines()[-1])

    def slug(self, prd_id):
        return self.prd(prd_id)["slug"]

    def in_terminal(self, *args):
        """What `hrns ARGS` prints when stdout is a terminal."""
        parent, child = pty.openpty()
        process = subprocess.Popen([sys.executable, "-m", "hrns", *args], env=self.env, stdout=child, stderr=child)
        os.close(child)
        chunks = []
        while True:
            try:
                chunk = os.read(parent, 4096)
            except OSError:
                break
            if not chunk:
                break
            chunks.append(chunk)
        process.wait(timeout=30)
        os.close(parent)
        return b"".join(chunks).decode().replace("\r\n", "\n")

    def test_slugs_from_titles(self):
        self.start_server()
        self.plan(COMMIT_AND_DONE)
        self.project("shop")
        self.project("blog")
        out, first = self.add("shop", "checkout.md")
        self.assertEqual(out, f"queued shop/checkout as PRD {first}\n{first}\n", "piped, the bare number is last")
        self.assertEqual(self.wait_prd(first)["state"], "delivered")
        self.hrns_ok("project", "pause", "shop")
        flow = self.add("shop", "checkout-flow.md", "--title", "Checkout flow")[1]
        year = self.add("shop", "year.md", "--title", "2026")[1]
        marks = self.add("shop", "marks.md", "--title", "!!!")[1]
        second = self.add("shop", "checkout.md")[1]
        retried = self.hrns_ok("prd", "retry", str(first)).strip().splitlines()
        retry = int(retried[-1])
        self.assertEqual(
            retried[0], f"queued shop/checkout-3 as PRD {retry}, a retry of PRD {first} checkout, at the front"
        )
        other = self.add("blog", "checkout.md")[1]
        self.assertEqual(
            [self.slug(prd) for prd in (first, flow, year, marks, second, retry, other)],
            ["checkout", "checkout-flow", "prd-2026", "prd", "checkout-2", "checkout-3", "checkout"],
        )
        self.assertEqual(self.prd(retry)["retry_of"], first)

        # Shown where the number is: prd show, status, prd list in a terminal and piped.
        shown = self.hrns_ok("prd", "show", str(flow)).splitlines()[0]
        self.assertEqual(shown, f'PRD {flow} checkout-flow "Checkout flow" in shop: queued')
        self.assertEqual(
            self.hrns_ok("prd", "show", str(first)).splitlines()[0][: len(f"PRD {first} checkout in")],
            f"PRD {first} checkout in",
        )
        self.assertIn(f"next: PRD {retry} checkout-3 and 4 more", self.hrns_ok("status"))
        rows = [line.split("\t") for line in self.hrns_ok("prd", "list", "shop").splitlines()]
        self.assertTrue(all(len(row) == 7 for row in rows), rows)
        self.assertEqual({row[0]: row[6] for row in rows}[str(flow)], "checkout-flow", "the slug is last")
        self.assertEqual({row[0]: row[2] for row in rows}[str(flow)], "Checkout flow", "the title keeps its place")
        self.assertEqual({row[5] for row in rows}, {"shop"}, "the project keeps its place")
        terminal = self.in_terminal("prd", "list")
        self.assertEqual(
            terminal.splitlines()[0].split(), ["ID", "NAME", "STATE", "TITLE", "WORKED", "CHECKS", "PROJECT"]
        )
        self.assertRegex(terminal, rf"(?m)^{flow}\s+checkout-flow\s+queued\s+Checkout flow\s")
        added = self.in_terminal("prd", "add", "shop", str(self.tmp / "files" / "year.md")).splitlines()
        latest = self.db().execute("SELECT max(id) FROM prds").fetchone()[0]
        self.assertEqual(added, [f"queued shop/year as PRD {latest}"], "in a terminal, no bare number")

        # Ambiguity is refused, helpfully, and changes nothing.
        before = [dict(row) for row in self.db().execute("SELECT * FROM prds ORDER BY id")]
        for command in (("show",), ("remove",), ("move", "--first")):
            ambiguous = self.hrns("prd", command[0], "checkout", *command[1:])
            self.assertEqual(ambiguous.returncode, 1, ambiguous.stderr)
            self.assertEqual(
                ambiguous.stderr,
                f"hrns: `checkout` matches 2 PRDs: shop/checkout (PRD {first}), blog/checkout (PRD {other}); "
                f"add more of the name, or the project: `hrns prd {command[0]} shop/checkout`\n",
            )
        prefix = self.hrns("prd", "show", "check")
        self.assertEqual(prefix.returncode, 1)
        self.assertIn(
            f"`check` matches 5 PRDs: shop/checkout (PRD {first}), shop/checkout-flow (PRD {flow}), ", prefix.stderr
        )
        self.assertEqual([dict(row) for row in self.db().execute("SELECT * FROM prds ORDER BY id")], before)
        self.assertTrue(self.hrns_ok("prd", "show", "shop/checkout").startswith(f"PRD {first} checkout in shop"))
        self.assertTrue(self.hrns_ok("prd", "show", "b/check").startswith(f"PRD {other} checkout in blog"))
        self.assertTrue(self.hrns_ok("prd", "show", "shop/checkout-f").startswith(f"PRD {flow} checkout-flow"))
        unknown = self.hrns("prd", "show", "shop/basket")
        self.assertEqual(
            (unknown.returncode, unknown.stderr), (1, "hrns: no PRD named shop/basket; `hrns prd list` lists them\n")
        )

        # Numbers stay numbers.
        days = self.add("shop", "days.md", "--title", f"{first} days")[1]
        self.assertEqual(self.slug(days), f"{first}-days")
        self.assertTrue(self.hrns_ok("prd", "show", str(first)).startswith(f"PRD {first} checkout in shop"))
        self.assertTrue(self.hrns_ok("prd", "show", f"{first}-d").startswith(f"PRD {days} {first}-days"))
        missing = self.hrns("prd", "show", "999")
        self.assertEqual((missing.returncode, missing.stderr), (1, "hrns: no PRD 999; `hrns prd list` lists them\n"))

    def test_every_form(self):
        self.start_server()
        self.plan(WAITS)
        self.project("work", "--on-failure", "continue")
        names = ["anchor", "bishop", "candle", "dagger"]
        ids = {name: self.add_prd("work", name) for name in names}

        def forms(name):
            prd = ids[name]
            return [str(prd), self.slug(prd), self.slug(prd)[:-1], f"work/{self.slug(prd)}", f"w/{self.slug(prd)[:-1]}"]

        # status names the running PRD and the next one.
        lead = self.wait_for(lambda: self.db().execute("SELECT id FROM agents WHERE role='lead'").fetchone())
        status = self.hrns_ok("status")
        self.assertIn(f"PRD {ids['anchor']} anchor: ", status)
        self.assertIn(f"next: PRD {ids['bishop']} bishop and 2 more", status)

        # log PRD lead
        log_file = self.home / "logs" / f"agent-{lead['id']}.jsonl"
        self.wait_for(lambda: "waiting to be stopped" in log_file.read_text())
        by_number = self.hrns_ok("log", str(ids["anchor"]), "lead", "--no-follow")
        self.assertIn("waiting to be stopped", by_number)
        for form in forms("anchor"):
            self.assertEqual(self.hrns_ok("log", form, "lead", "--no-follow"), by_number, form)
        for form in forms("anchor")[1:]:
            self.assertEqual(self.hrns_ok("log", form, "--no-follow"), by_number, form)

        # prd show
        for name in names:
            for form in forms(name):
                self.assertTrue(self.hrns_ok("prd", "show", form).startswith(f"PRD {ids[name]} {name} in work: "), form)

        # prd stop: each PRD by a different form, as each starts.
        for name, form in zip(names, ["", "bishop", "cand", "work/dagger"], strict=True):
            form = form or str(ids[name])
            self.wait_for(lambda name=name: self.prd(ids[name])["state"] == "running")
            self.assertEqual(
                self.hrns_ok("prd", "stop", form), f"PRD {ids[name]} {name} stopped. The report is written.\n"
            )
            self.assertEqual(self.wait_prd(ids[name])["outcome"], "stopped")
        self.hrns_ok("project", "pause", "work")

        # prd retry: anchor-2 and so on, each at the front.
        retries = {}
        for name, form in zip(
            ["dagger", "anchor", "bishop", "candle"], ["", "anchor", "bish", "w/candle"], strict=True
        ):
            out = self.hrns_ok("prd", "retry", form or str(ids[name])).strip().splitlines()
            retries[name] = int(out[-1])
            self.assertEqual(self.prd(retries[name])["retry_of"], ids[name], form)
            self.assertEqual(self.slug(retries[name]), f"{name}-2")
            self.assertTrue(
                out[0].startswith(f"queued work/{name}-2 as PRD {retries[name]}, a retry of PRD {ids[name]}")
            )
        self.assertTrue(
            self.hrns_ok("prd", "show", "anchor").startswith(f"PRD {ids['anchor']} anchor in"), "exact beats prefix"
        )
        ambiguous = self.hrns("prd", "show", "anch")
        self.assertEqual(ambiguous.returncode, 1)
        self.assertIn(
            f"`anch` matches 2 PRDs: work/anchor (PRD {ids['anchor']}), work/anchor-2 (PRD {retries['anchor']}); ",
            ambiguous.stderr,
        )

        # prd move, with the moved PRD and the one it goes by named every way.
        def queue():
            return [
                row["id"]
                for row in self.db().execute(
                    "SELECT id FROM prds WHERE project=(SELECT project FROM prds WHERE id=?) AND state='queued' "
                    "ORDER BY position",
                    (retries["anchor"],),
                )
            ]

        r = retries
        self.assertEqual(queue(), [r["candle"], r["bishop"], r["anchor"], r["dagger"]])
        moved = self.hrns_ok("prd", "move", str(r["dagger"]), "--before", "candle-2")
        self.assertEqual(moved, f"Queue: {r['dagger']}, {r['candle']}, {r['bishop']}, {r['anchor']}\n")
        self.hrns_ok("prd", "move", "anchor-2", "--before", "dagger-")
        self.assertEqual(queue(), [r["anchor"], r["dagger"], r["candle"], r["bishop"]])
        self.hrns_ok("prd", "move", "bishop-", "--after", "work/anchor-2")
        self.assertEqual(queue(), [r["anchor"], r["bishop"], r["dagger"], r["candle"]])
        self.hrns_ok("prd", "move", "w/candle-", "--before", str(r["bishop"]))
        self.assertEqual(queue(), [r["anchor"], r["candle"], r["bishop"], r["dagger"]])
        self.hrns_ok("prd", "move", "work/dagger-2", "--first")
        self.assertEqual(queue(), [r["dagger"], r["anchor"], r["candle"], r["bishop"]])
        refused = self.hrns("prd", "move", "dagger-2", "--before", "candle")
        self.assertEqual(refused.returncode, 1)
        self.assertIn(f"PRD {ids['candle']} is not queued in the same project", refused.stderr, "candle, not candle-2")

        # prd remove
        for name, form in zip(names, ["", "bishop-2", "candle-", "work/dagger-2"], strict=True):
            removed = self.hrns_ok("prd", "remove", form or str(r[name]))
            self.assertEqual(removed, f"PRD {r[name]} {name}-2 removed from the queue.\n")
            self.assertEqual(self.prd(r[name])["state"], "removed")
        self.assertEqual(queue(), [])
        gone = self.hrns("prd", "show", "anchor-2")
        self.assertEqual(
            (gone.returncode, gone.stderr), (1, "hrns: no PRD named anchor-2; `hrns prd list` lists them\n")
        )

    def test_upgrade(self):
        self.start_server()
        self.project("shop")
        self.hrns_ok("project", "pause", "shop")
        prds = [self.add_prd("shop", "x", "--title", title) for title in ("checkout", "checkout", "Checkout flow")]
        self.stop_server()
        db = self.db()
        db.execute("DROP INDEX prd_slug")
        db.execute("ALTER TABLE prds DROP COLUMN slug")
        db.execute("UPDATE prds SET state='delivered', outcome='delivered' WHERE id=?", (prds[0],))
        db.execute("INSERT INTO reports(prd, agent, text, created_at) VALUES(?, NULL, 'a blocker', 1)", (prds[1],))
        db.commit()
        before = {row["id"]: dict(row) for row in db.execute("SELECT * FROM prds")}
        reports = [dict(row) for row in db.execute("SELECT * FROM reports")]
        db.close()
        self.start_server()
        db = self.db()
        after = {row["id"]: dict(row) for row in db.execute("SELECT * FROM prds")}
        self.assertEqual([after[prd]["slug"] for prd in prds], ["checkout", "checkout-2", "checkout-flow"])
        self.assertEqual({prd: {k: v for k, v in row.items() if k != "slug"} for prd, row in after.items()}, before)
        self.assertEqual([dict(row) for row in db.execute("SELECT * FROM reports")], reports)
        self.assertTrue(
            self.hrns_ok("prd", "show", "checkout-2").startswith(f"PRD {prds[1]} checkout-2 in shop: queued")
        )
        self.stop_server()
        self.start_server()
        self.assertEqual([self.slug(prd) for prd in prds], ["checkout", "checkout-2", "checkout-flow"], "kept")


class AgentsSeeNoChange(Harness):
    def test_same_calls_as_before(self):
        """The same PRD, run by hrnsd from before PRD-14 and by this one, gives the backend the same calls."""
        with tempfile.TemporaryDirectory(prefix="hrns-14-") as temporary:
            tree = Path(temporary) / "tree"
            subprocess.run(
                ["git", "-C", str(ROOT), "worktree", "add", "--detach", str(tree), history(BEFORE_NAMES)],
                check=True,
                capture_output=True,
            )
            try:
                old = self.run_once({"PYTHONPATH": str(tree)}, tree)
                self.assertFalse(self.named, "the first run is hrnsd from before PRD-14")
            finally:
                subprocess.run(
                    ["git", "-C", str(ROOT), "worktree", "remove", "--force", str(tree)], capture_output=True
                )
        self.setUp()
        new = self.run_once({}, ROOT)
        self.assertTrue(self.named)
        self.assertEqual([call["role"] for call in new], ["checker", "lead", "worker", "lead"])
        original_brief, setup_instructions = new[0]["brief"].split("\nIf setup stops a check", 1)
        self.assertIn("HRNS_SETUP_FAILURE:", setup_instructions)
        new[0]["brief"] = original_brief
        self.maxDiff = None
        self.assertEqual(new, old)

    def run_once(self, env, code):
        """One PRD with a check writer, a lead and a worker; the calls the backend got, with what varies between
        runs (folders, tokens, sessions, times) replaced."""
        # A model named in the file: the hrnsd from before PRD-18 passed its built-in one when none was.
        self.start_server(env=env, config='[defaults]\nmodel = "claude-sonnet-5-5"\n')
        self.plan(SKILL_PLAN.replace('ctx.sh("hrns done', 'ctx.sh("hrns workers"); ctx.sh("hrns done'))
        self.project("shop")
        prd = self.add_prd("shop", "build", writer=True)
        self.assertEqual(self.wait_prd(prd)["outcome"], "delivered", self.server_log.read_text()[-3000:])
        self.stop_server()
        self.named = "slug" in [row[1] for row in self.db().execute("PRAGMA table_info(prds)")]
        tokens = {row["token"] for row in self.db().execute("SELECT token FROM agents")}
        calls = []
        for call in self.calls():
            text = json.dumps(
                {
                    "role": call["role"],
                    "n": call["n"],
                    "args": call["args"],
                    "cwd": call["cwd"],
                    "brief": call["brief"],
                    "env": {key: value for key, value in call["env"].items() if key.startswith("HRNS_")},
                },
                sort_keys=True,
            )
            for token in tokens:
                text = text.replace(token, "<token>")
            text = text.replace(str(self.tmp), "<tmp>").replace(str(code), "<code>").replace(self.usage.url, "<usage>")
            text = re.sub(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", "<session>", text)
            calls.append(json.loads(text))
        shutil.rmtree(self.tmp, ignore_errors=True)
        return calls


if __name__ == "__main__":
    unittest.main()
