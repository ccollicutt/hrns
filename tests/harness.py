# pyright: basic
"""Shared test setup: a real hrnsd on a temporary socket and database, a fake `claude`, a fake usage endpoint."""

import ast
import collections
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
FAKE = Path(__file__).resolve().parent / "fake_claude.py"
BEFORE_BACKENDS = "75dc38a"  # the last commit before PRD-08 built the backend seam
GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}


def iso(stamp):
    return datetime.fromtimestamp(stamp, UTC).isoformat()


class UsageServer:
    """Answers with self.answer(now): (session%, reset, weekly%, reset), or an int HTTP status."""

    def __init__(self):
        self.requests = []
        self.answer: Any = lambda now: (10.0, now + 3600, 20.0, now + 5 * 86400)
        server = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                server.requests.append(
                    {"time": time.time(), "headers": {k.lower(): v for k, v in self.headers.items()}}
                )
                answer = server.answer(time.time())
                if isinstance(answer, int):
                    self.send_response(answer)
                    self.end_headers()
                    return
                session, session_reset, weekly, weekly_reset = answer
                body = json.dumps(
                    {
                        "five_hour": {
                            "utilization": round(session),
                            "utilization_precise": session,
                            "resets_at": iso(session_reset),
                        },
                        "seven_day": {"utilization": weekly, "resets_at": iso(weekly_reset)},
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}/usage"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class Harness(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="dt-")).resolve()
        self.home = self.tmp / "home"
        self.config = self.tmp / "claude-config"
        self.config.mkdir()
        self.write_credentials()
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        (bin_dir / "claude").symlink_to(FAKE)
        FAKE.chmod(0o755)
        self.usage = UsageServer()
        self.addCleanup(self.usage.close)
        self.plan_file = self.tmp / "plan.py"
        self.log = self.tmp / "calls.jsonl"
        self.log.touch()
        self.notified = self.tmp / "notified.txt"
        notify = self.tmp / "notify.sh"
        notify.write_text(f"#!/bin/sh\nprintf '%s\\n' \"$1\" >> {self.notified}\n")
        notify.chmod(0o755)
        self.notify_cmd = str(notify)
        self.env = {
            **os.environ,
            **GIT_ENV,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "CLAUDE_CONFIG_DIR": str(self.config),
            "HRNS_HOME": str(self.home),
            "HRNS_SOCKET": str(self.tmp / "d.sock"),
            "HRNS_USAGE_URL": self.usage.url,
            "HRNS_STOP_GRACE": "2",
            "HRNS_CONFIG": str(self.tmp / "config.toml"),
            "FAKE_PLAN": str(self.plan_file),
            "FAKE_LOG": str(self.log),
            "FAKE_STATE": str(self.tmp / "fake"),
            "PYTHONPATH": str(ROOT),
        }
        self.config_file = self.tmp / "config.toml"
        for key in ("HRNS_AGENT", "HRNS_DB", "CLAUDECODE", "HRNS_CLOCK"):
            self.env.pop(key, None)
        self.server: Any = None
        self.processes = []
        self.server_log = self.tmp / "hrnsd.log"

    def tearDown(self):
        for process in [*self.processes, self.server]:
            if process and process.poll() is None:
                process.kill()
                process.wait()
        subprocess.run(["pkill", "-f", str(self.tmp)], capture_output=True)

    # ----- the server -----

    def start_server(self, env=None, config="", command=None, write_config=True):
        """Start hrnsd. Unless the test wrote its own, the configuration file sets the notify command and `config`.
        With write_config=False there is no file, so hrnsd writes one from its database (PRD-04's first start)."""
        if write_config and not self.config_file.exists():
            self.config_file.write_text(f'[account]\nnotify = "{self.notify_cmd}"\n' + config)
        self.server_env = {**self.env, **(env or {})}
        log = open(self.server_log, "a")  # noqa: SIM115  # stays open while hrnsd runs; closed by the cleanup
        self.addCleanup(log.close)
        self.server = subprocess.Popen(
            command or [sys.executable, "-m", "hrns.server"], env=self.server_env, cwd=self.tmp, stdout=log, stderr=log
        )
        self.wait_for(lambda: self.hrns("server", "status").returncode in (0, 1, 3, 4) and self.ping(), timeout=15)
        return self.server

    def clock(self, speed):
        """Run the server's clock `speed` times faster (HRNS_CLOCK). Returns now(real=None): the server's time."""
        start = time.time()
        self.env["HRNS_CLOCK"] = f"{start},{speed}"
        return lambda real=None: start + ((time.time() if real is None else real) - start) * speed

    def set_config(self, table, key, value, reload=True):
        """Set one key in a table of the configuration file, as a person editing it would, then reload."""
        lines = self.config_file.read_text().splitlines()
        text = f"{key} = {json.dumps(value)}"
        header = next((i for i, line in enumerate(lines) if line.strip() == f"[{table}]"), None)
        if header is None:
            lines += ["", f"[{table}]", text]
        else:
            end = next((i for i in range(header + 1, len(lines)) if lines[i].startswith("[")), len(lines))
            found = next((i for i in range(header + 1, end) if re.match(rf"\s*{key}\s*=", lines[i])), None)
            if found is None:
                lines.insert(header + 1, text)
            else:
                lines[found] = text
        self.config_file.write_text("\n".join(lines) + "\n")
        if reload and self.server and self.server.poll() is None:
            self.hrns_ok("config", "reload")

    def ping(self):
        sys.path.insert(0, str(ROOT))
        os.environ["HRNS_SOCKET"] = self.env["HRNS_SOCKET"]
        from hrns import client

        try:
            client.request("ping")
            return True
        except client.NotRunning:
            return False

    def kill_server(self):
        self.server.kill()
        self.server.wait()

    def stop_server(self):
        self.hrns_ok("server", "stop")
        self.server.wait(timeout=30)

    def hrns(self, *args, env=None, timeout=60, input=None):
        return subprocess.run(
            [sys.executable, "-m", "hrns", *args],
            env={**self.env, **(env or {})},
            capture_output=True,
            text=True,
            timeout=timeout,
            cwd=self.tmp,
            input=input,
        )

    def hrns_ok(self, *args, **kwargs):
        result = self.hrns(*args, **kwargs)
        server = self.server_log.read_text()[-3000:] if self.server_log.exists() else ""
        self.assertEqual(result.returncode, 0, f"hrns {' '.join(args)}: {result.stdout}{result.stderr}\n{server}")
        return result.stdout

    def workers_running(self):
        """A PRD whose lead has started two workers that are both running. Returns (PRD, lead, workers)."""
        self.go = self.tmp / "go"
        self.start_server()
        self.plan(TWO_WORKERS.format(go=self.go))
        self.project("shop", "--workers", "2")
        prd = self.add_prd("shop", "parallel")
        rows = self.wait_for(
            lambda: (
                lambda r: r
                if len([a for a in r if a["role"] == "worker" and a["state"] == "running"]) == 2
                and any(a["role"] == "lead" and a["state"] != "running" for a in r)
                else None
            )(self.db().execute("SELECT * FROM agents WHERE prd=? ORDER BY id", (prd,)).fetchall())
        )
        lead = next(a["id"] for a in rows if a["role"] == "lead")
        return prd, lead, [a["id"] for a in rows if a["role"] == "worker"]

    # ----- fixtures -----

    def write_credentials(self, token="token-1"):
        (self.config / ".credentials.json").write_text(
            json.dumps({"claudeAiOauth": {"accessToken": token, "expiresAt": int((time.time() + 3600) * 1000)}})
        )

    def git(self, repo, *args):
        return subprocess.run(
            ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, env={**os.environ, **GIT_ENV}
        ).stdout

    def make_repo(self, name, readme=None):
        repo = self.tmp / name
        repo.mkdir()
        self.git(repo, "init", "--quiet", "-b", "main")
        (repo / "README.md").write_text(readme or f"# {name}\n")
        self.git(repo, "add", "README.md")
        self.git(repo, "commit", "--quiet", "-m", "start")
        return repo

    def project(self, name, *options, readme=None):
        """Add a project with `hrns project add`; settings the CLI no longer takes go in its table in the file."""
        repo = self.make_repo(name, readme)
        cli, settings = [], {}
        for flag, value in zip(options[::2], options[1::2], strict=True):
            if flag in ("--branch", "--priority", "--agent"):
                cli += [flag, value]
            else:
                key = flag[2:].replace("-", "_")
                settings[key] = (
                    value
                    if key in ("model", "effort", "on_failure", "worker_model", "worker_effort") or value == "none"
                    else float(value)
                    if key == "hours"
                    else int(value)
                )
        self.hrns_ok("project", "add", name, "--repo", str(repo), *cli)
        for key, value in settings.items():
            self.set_config(f"projects.{name}", key, value, reload=False)
        if settings:
            self.hrns_ok("config", "reload")
        return repo

    def prd_file(self, name, text=None):
        path = self.tmp / "prds" / f"{name}.md"
        path.parent.mkdir(exist_ok=True)
        path.write_text(text or f"# {name}\n\n1. There is a file {name}.txt.\n")
        return path

    def checks(self, name, script):
        folder = self.tmp / "checks" / name
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / name
        path.write_text("#!/bin/sh\n" + script)
        path.chmod(0o755)
        return folder

    def add_prd(self, project, name, *options, text=None, writer=False):
        """Queue a PRD. Unless a test is about the check writer, it gets a check that always passes."""
        if not writer and "--checks" not in options:
            options = (*options, "--checks", str(self.checks("always-passes", "exit 0\n")))
        out = self.hrns_ok("prd", "add", project, str(self.prd_file(name, text)), "--title", name, *options)
        return int(out.strip().splitlines()[-1])

    def plan(self, code):
        self.plan_file.write_text(code)

    # ----- reading results -----

    def db(self):
        db = sqlite3.connect(str(self.home / "hrns.db"), timeout=30)
        db.row_factory = sqlite3.Row
        return db

    def prd(self, prd_id):
        return self.db().execute("SELECT * FROM prds WHERE id=?", (prd_id,)).fetchone()

    def wait_prd(self, prd_id, timeout=45):
        """Wait until the PRD has ended and its report is written."""
        report = self.home / "reports" / f"prd-{prd_id}.json"
        return self.wait_for(
            lambda: (lambda row: row if row["state"] not in ("queued", "running") and report.exists() else None)(
                self.prd(prd_id)
            ),
            timeout=timeout,
        )

    def report(self, prd_id):
        return json.loads((self.home / "reports" / f"prd-{prd_id}.json").read_text())

    def calls(self, role=None):
        calls = [json.loads(line) for line in self.log.read_text().splitlines() if line.strip()]
        calls = [call for call in calls if not call.get("renew")]
        return [call for call in calls if role is None or call["role"] == role]

    def notices(self):
        path = self.home / "notices.log"
        return path.read_text().splitlines() if path.exists() else []

    def wait_for(self, condition, timeout=30, interval=0.2):
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                value = condition()
            except (sqlite3.Error, OSError, ValueError, KeyError, IndexError, TypeError):
                value = None
            if value:
                return value
            time.sleep(interval)
        server = self.server_log.read_text()[-4000:] if self.server_log.exists() else ""
        self.fail(f"timed out waiting\n{server}")

    def assert_hidden(self, paths, roles=("lead", "worker"), repos=()):
        """No lead's or worker's environment, brief or worktree names any of the paths."""
        paths = [str(path) for path in paths]
        for call in self.calls():
            if call["role"] not in roles:
                continue
            for path in paths:
                for key, value in call["env"].items():
                    self.assertNotIn(path, value, f"{key} names {path}")
                self.assertNotIn(path, call["brief"])
                self.assertNotIn(path, " ".join(call["args"]))
        for repo in repos:
            found = subprocess.run(
                ["grep", "-rlF", *sum((["-e", p] for p in paths), []), str(repo)], capture_output=True, text=True
            )
            self.assertEqual(found.stdout, "", "a worktree file names a hidden path")


COMMIT_AND_DONE = """
def turn(ctx):
    ctx.init()
    name = ctx.prompt.split('"')[1] if ctx.n == 1 and '"' in ctx.prompt else "x"
    ctx.sh(f"echo hi > {name}.txt && git add -A && git commit -qm {name}")
    ctx.sh("hrns done 'built it'")
    ctx.result("Finished.")
"""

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


def make_bench(root, skill=None):
    """A small benchmark: a PRD, a scorer and a reference that passes it. With a skill, a seed that holds it."""
    bench = Path(root) / "benchmarks" / "files"
    if skill:
        folder = bench / "seed" / ".claude" / "skills" / skill
        folder.mkdir(parents=True)
        (folder / "SKILL.md").write_text(f"---\nname: {skill}\ndescription: A test skill.\n---\n\nWrite the files.\n")
    (bench / "reference").mkdir(parents=True)
    (bench / "PRD.md").write_text("# Files\n\n1. There is one.txt.\n2. There is two.txt.\n")
    (bench / "score").write_text(BENCH_SCORER)
    (bench / "score").chmod(0o755)
    (bench / "reference" / "one.txt").write_text("1")
    (bench / "reference" / "two.txt").write_text("2")
    return bench


# The lead starts two workers and ends its turn; each worker waits for the test's go-ahead file, then finishes.
TWO_WORKERS = """
import os, time
def turn(ctx):
    ctx.init()
    if ctx.role == "worker":
        ctx.text("worker waiting for the go-ahead")
        while not os.path.exists("{go}"):
            time.sleep(0.1)
        ctx.sh("echo w > w.txt && git add -A && git commit -qm w")
        ctx.result("Worker done.")
        return
    if ctx.n == 1:
        ctx.sh("hrns spawn 'part one'")
        ctx.sh("hrns spawn 'part two'")
        ctx.result("Waiting for workers.")
        return
    while not os.path.exists("{go}"):
        time.sleep(0.1)
    ctx.result("Turn over.")
"""

# A lead that loads a skill, spawns a worker that writes one.txt, and claims done once it has finished.
SKILL_PLAN = """
def turn(ctx):
    ctx.init()
    if ctx.role == "checker":
        open("one", "w").write('#!/bin/sh\\ntest -f "$1/one.txt"\\n')
        ctx.sh("hrns checks ready one")
        ctx.result("One check.")
        return
    if ctx.role == "worker":
        ctx.sh("echo 1 > one.txt && git add -A && git commit -qm one")
        ctx.result("Wrote one.txt.")
        return
    if ctx.n == 1:
        ctx.skill("windows-testing")
        ctx.sh("hrns spawn 'write one.txt'")
        ctx.result("Waiting for the worker.")
        return
    ctx.sh("git merge -q --no-edit $(git branch --list 'hrns/*' --format='%(refname:short)' | head -1)")
    ctx.sh("hrns done 'one.txt is there'")
    ctx.result("Finished.")
"""


# ----- the repository's own history and tools -----


def history(rev):
    """`rev`, a commit in this repository's history; the test is skipped when it isn't there. The public
    repository has its own history, without the working commits these tests compare (PRD-12)."""
    found = subprocess.run(["git", "-C", str(ROOT), "cat-file", "-e", f"{rev}^{{commit}}"], capture_output=True)
    if found.returncode != 0:
        raise unittest.SkipTest(f"no commit {rev} in this repository's history")
    return rev


def module_at(rev, path):
    """A module from an older commit, loaded from its source (it must have no relative imports)."""
    history(rev)
    source = subprocess.run(
        ["git", "-C", str(ROOT), "show", f"{rev}:{path}"], capture_output=True, text=True, check=True
    ).stdout
    module = types.ModuleType(f"old_{Path(path).stem}")
    module.__file__ = str(ROOT / path)
    exec(compile(source, f"{rev}:{path}", "exec"), module.__dict__)  # noqa: S102  # this repository's own history
    return module


def old_database(path, projects=(), holds=(), readings=()):
    """A database as hrnsd made it before PRD-08, with projects, account holds and usage readings."""
    old = module_at(BEFORE_BACKENDS, "hrns/store.py")
    db = old.connect(path)
    for project in projects:
        db.execute(
            """INSERT INTO projects(name,repo,branch,model,effort,workers,hours,rounds,priority,on_failure,
            created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (*project, time.time()),
        )
    for hold in holds:
        db.execute("INSERT INTO account_holds(kind,until,observed_at,evidence,signature) VALUES(?,?,?,?,?)", hold)
    for reading in readings:
        db.execute("INSERT INTO usage(window,percent,resets_at,observed_at) VALUES(?,?,?,?)", reading)
    db.close()


def run(command, cwd=ROOT, env=None, timeout=600):
    environment = {k: v for k, v in os.environ.items() if k not in ("VIRTUAL_ENV", "PYTEST_ADDOPTS")}
    environment["PYRIGHT_PYTHON_IGNORE_WARNINGS"] = "1"
    return subprocess.run(
        command, cwd=cwd, env={**environment, **(env or {})}, capture_output=True, text=True, timeout=timeout
    )


def commit(subject):
    """The newest commit whose subject starts with `subject`. The test is skipped when there is none: the public
    repository has its own history, without the working commits these tests compare (PRD-12)."""
    found = run(["git", "log", "--format=%H", "-n", "1", f"--grep=^{re.escape(subject)}"]).stdout.strip()
    if not found:
        raise unittest.SkipTest(f"no commit {subject!r} in this repository's history")
    return found


class Same(ast.NodeTransformer):
    """What PRD-10's fixes changed without changing a value: the loop variable `l` became `n` (E741), and an
    f-string with no placeholders became a plain string (F541)."""

    def visit_Name(self, node):
        if node.id == "l":
            node.id = "n"
        return node

    def visit_JoinedStr(self, node):
        parts = [value for value in node.values if isinstance(value, ast.Constant)]
        if len(parts) == len(node.values):
            return ast.Constant(value="".join(str(part.value) for part in parts))
        return self.generic_visit(node)


def assertions(source):
    """Every assertion in a test file, as a multiset of their syntax trees: layout and comments don't count."""
    found = collections.Counter()
    for node in ast.walk(Same().visit(ast.parse(source))):
        call = (
            isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr.startswith("assert")
        )
        if call or isinstance(node, ast.Assert):
            found[ast.dump(node)] += 1
    return found


def same_assertions(test, before, after):
    """The test files that existed at `before` assert the same things at `after`."""
    files = run(["git", "ls-tree", "--name-only", before, "tests/"]).stdout.split()
    files = [name for name in files if re.match(r"tests/test_.*\.py$", name)]
    test.assertTrue(files)
    for name in files:
        old = run(["git", "show", f"{before}:{name}"]).stdout
        new = run(["git", "show", f"{after}:{name}"]).stdout
        test.assertEqual(assertions(old), assertions(new), f"{name} changed an assertion")


class Clone(unittest.TestCase):
    """A fresh clone of this repository's HEAD, for `make` targets that write files."""

    def setUp(self):
        self.repo = Path(tempfile.mkdtemp(prefix="hrns-clone-")) / "repo"
        cloned = run(["git", "clone", "--quiet", str(ROOT), str(self.repo)])
        self.assertEqual(cloned.returncode, 0, cloned.stderr)
        self.addCleanup(run, ["rm", "-rf", str(self.repo.parent)])

    def make(self, *targets, env=None):
        return run(["make", "--no-print-directory", *targets], cwd=self.repo, env=env)
