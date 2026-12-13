# pyright: basic
"""The `hrns` CLI: help, piped and terminal output, errors without tracebacks, removed commands, and no server."""

import argparse
import os
import pty
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import COMMIT_AND_DONE, ROOT, Harness  # noqa: E402

sys.path.insert(0, str(ROOT))
from hrns import cli  # noqa: E402


class Commands(Harness):
    def test_not_running_and_unit(self):
        result = self.hrns("status")
        self.assertEqual(result.returncode, 3)
        self.assertIn("hrnsd is not running", result.stderr)
        unit = self.hrns_ok("server", "install", "--dry-run")
        self.assertIn("Restart=on-failure", unit)
        self.assertIn("loginctl enable-linger", unit)
        self.assertIn("hrns.service", unit)
        self.assertNotEqual(self.hrns("done", "x").returncode, 0)


class Models(Harness):
    def test_old_commands_are_gone(self):
        self.start_server()
        self.project("shop")
        for command in (("project", "set", "shop", "model=x"), ("account", "set", "max-agents=2")):
            result = self.hrns(*command)
            self.assertEqual(result.returncode, 1, command)
            self.assertIn(str(self.config_file), result.stderr)
            self.assertIn("hrns config reload", result.stderr)
        self.assertNotIn("--model", self.hrns_ok("project", "add", "--help"))


class Help(Harness):
    def test_help(self):
        for asked, same in ((("help",), ("--help",)), (("help", "spawn"), ("spawn", "--help"))):
            first, second = self.hrns(*asked), self.hrns(*same)
            self.assertEqual((first.returncode, second.returncode), (0, 0))
            self.assertEqual(first.stdout, second.stdout)
        spawn = " ".join(self.hrns("spawn", "--help").stdout.split())
        for words in (
            "its own git worktree and a branch",
            "finishes with a summary",
            "returns at once",
            "the request is queued",
        ):
            self.assertIn(words, spawn)
        for command in ("spawn", "workers", "done", "report", "limits", "checks", "check-output"):
            text = " ".join(self.hrns(command, "--help").stdout.split()).lower()
            self.assertIn(" use it ", text, command)
            self.assertNotRegex(text, r"\b(always|never)\b", command)

    def test_help_is_complete(self):
        top = cli.parser()
        commands = next(a for a in top._actions if isinstance(a, argparse._SubParsersAction))
        walked = []

        def walk(name, parser):
            walked.append(name)
            self.assertIn("examples:", parser.epilog or "", f"`hrns {name}` has no examples")
            for action in parser._actions:
                if isinstance(action, argparse._HelpAction):
                    continue
                if isinstance(action, argparse._SubParsersAction):
                    for sub, subparser in action.choices.items():
                        walk(f"{name} {sub}", subparser)
                    continue
                self.assertTrue(action.help, f"`hrns {name}` {action.dest} has no help")
                if not action.option_strings or action.nargs != 0:
                    metavar = action.metavar or ""
                    self.assertTrue(metavar and metavar == metavar.upper(), f"`hrns {name}` {action.dest}: {metavar}")

        for name, subparser in commands.choices.items():
            if name not in cli.AGENT_COMMANDS:
                walk(name, subparser)
        self.assertIn("prd move", walked)
        self.assertIn("server logs", walked)
        for command in ("log", "watch", "bench", "prd add", "project add", "status", "account show"):
            shown = self.hrns_ok("help", *command.split())
            self.assertIn("examples:", shown)
        bench = self.hrns_ok("help", "bench")
        for form in ("hrns bench BENCH [options]", "hrns bench wait [RUN...]", "hrns bench compare RUN..."):
            self.assertIn(form, bench)
        self.assertIn("runs to build, default 1", bench)
        overview = self.hrns_ok("help")
        self.assertIn("log AGENT_ID", overview)
        self.assertIn("log PRD ROLE", overview)
        wide = self.hrns("help", "prd", "add", env={"COLUMNS": "200"}).stdout
        self.assertLessEqual(max(len(line) for line in wide.splitlines()), 100)


class Lists(Harness):
    def test_pipes_unchanged(self):
        self.start_server()
        self.plan(COMMIT_AND_DONE)
        self.project("shop")
        first = self.add_prd("shop", "first")
        self.wait_prd(first)
        self.hrns_ok("project", "pause", "shop")
        second = self.add_prd("shop", "second", "--hours", "2")
        piped = self.hrns_ok("prd", "list")  # stdout is a pipe, as with `hrns prd list | cat`
        rows = [line.split("\t") for line in piped.splitlines()]
        self.assertEqual([row[0] for row in rows], [str(first), str(second)], "no header, one row per PRD")
        for row in rows:
            self.assertEqual(len(row), 7, row)
            self.assertRegex(row[3], r"^worked ")
            self.assertRegex(row[4], r"^(checks|no checks)")
            self.assertEqual(row[5], "shop", "the project column is added at the end")
            self.assertEqual(row[6], row[2], "then the PRD's name")
        self.assertEqual(rows[0][1:3], ["delivered", "first"])
        self.assertEqual(rows[1][1:4], ["queued", "second", "worked 0s of 2h"])
        projects = self.hrns_ok("project", "list").splitlines()
        self.assertEqual(len(projects), 1)
        self.assertEqual(projects[0].split("\t")[0], "shop")
        self.assertEqual(len(projects[0].split("\t")), 5)
        terminal = self.in_terminal("prd", "list")
        self.assertEqual(
            terminal.splitlines()[0].split(), ["ID", "NAME", "STATE", "TITLE", "WORKED", "CHECKS", "PROJECT"]
        )
        self.assertNotIn("\t", terminal)
        self.assertEqual(self.in_terminal("project", "list").split()[:5], ["NAME", "REPO", "PRD", "QUEUED", "STATE"])
        account = self.hrns_ok("account", "show")
        self.assertIn("Session cap  90%", account)
        self.assertIn("Max agents   6", account)
        self.assertNotIn("=", account)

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


class Errors(Harness):
    def test_no_tracebacks(self):
        self.start_server()
        self.project("shop")
        missing = self.hrns("prd", "add", "shop", "missing.md")
        self.assertEqual(missing.returncode, 1)
        self.assertEqual(missing.stderr, "hrns: can't read missing.md: no such file\n")
        folder = self.hrns("prd", "add", "shop", str(self.prd_file("a")), "--checks", "nowhere")
        self.assertEqual(folder.returncode, 1)
        self.assertEqual(folder.stderr, "hrns: can't read nowhere: no such file\n")
        forced = self.hrns("status", env={"HRNS_TEST_INTERNAL_ERROR": "1"})
        self.assertEqual(forced.returncode, 70)
        self.assertEqual(
            forced.stderr,
            "hrns: internal error: forced by HRNS_TEST_INTERNAL_ERROR (run with HRNS_DEBUG=1 for the traceback)\n",
        )
        debug = self.hrns("status", env={"HRNS_TEST_INTERNAL_ERROR": "1", "HRNS_DEBUG": "1"})
        self.assertEqual(debug.returncode, 70)
        self.assertIn("Traceback (most recent call last)", debug.stderr)
        self.assertIn("RuntimeError: forced by HRNS_TEST_INTERNAL_ERROR", debug.stderr)

    def test_errors_point_onward(self):
        self.start_server()
        self.project("shop")
        prd = self.hrns("prd", "show", "999")
        self.assertEqual(prd.returncode, 1)
        self.assertEqual(prd.stderr, "hrns: no PRD 999; `hrns prd list` lists them\n")
        agent = self.hrns("log", "999")
        self.assertEqual(agent.returncode, 1)
        self.assertEqual(
            agent.stderr,
            "hrns: no agent 999; `hrns status` shows the agents of running PRDs, "
            "`hrns prd show PRD` all of one PRD's\n",
        )
        word = self.hrns("prd", "show", "abc")
        self.assertEqual(word.returncode, 1)
        self.assertEqual(word.stderr, "hrns: no PRD named abc; `hrns prd list` lists them\n")
        project = self.hrns("prd", "list", "shopp")
        self.assertEqual(project.returncode, 1)
        self.assertEqual(project.stderr, "hrns: no project named shopp; projects: shop\n")


if __name__ == "__main__":
    unittest.main()
