"""Final check execution and results."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import tempfile
from contextlib import closing
from pathlib import Path
from typing import TYPE_CHECKING

from .. import clock, store
from ..agents import checker_instructions, git
from ..protocol import Result
from . import owner
from .support import CheckResult, Refused

if TYPE_CHECKING:
    from ..store import PrdRow
    from .daemon import Server


def check_files(folder: Path) -> list[Path]:
    return sorted(
        path
        for path in folder.iterdir()
        if path.is_file() and os.access(path, os.X_OK) and not path.name.startswith(".")
    )


def _run_check(check: Path, clone: Path, timeout: float) -> tuple[int | None, str, bool]:
    """One run of one check: (exit code or None on a timeout, output, timed out)."""
    try:
        done = subprocess.run(
            [str(check), str(clone)], cwd=clone, capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL
        )
        return done.returncode, (done.stdout + done.stderr).decode(errors="replace"), False
    except subprocess.TimeoutExpired as error:
        output = ((error.stdout or b"") + (error.stderr or b"")).decode(errors="replace")
        return None, output + f"\n(timed out after {timeout:.0f} seconds)", True


def _checks_sync(
    home: Path, repo: str, branch: str, prd_id: int, checks: str, number: int, pinned: str | None
) -> list[CheckResult]:
    """Run every check on a fresh clone of one commit. A failure runs once more on another fresh clone:
    failed twice is a failure, failed once is unreliable; exit 125 twice is not run; a timeout is not rerun."""
    commit = pinned or git(repo, "rev-parse", branch, check=False)
    checks_dir = Path(checks)
    timeout = float(os.environ.get("HRNS_CHECK_TIMEOUT", 600))
    results: list[CheckResult] = []

    def attempt(check: Path) -> tuple[int | None, str, bool]:
        with tempfile.TemporaryDirectory(prefix="hrns-check-") as temporary:
            clone = Path(temporary) / "product"
            cloned = subprocess.run(
                ["git", "clone", "--quiet", "--no-checkout", repo, str(clone)],
                capture_output=True,
                text=True,
            )
            if cloned.returncode == 0:
                cloned = subprocess.run(
                    ["git", "-C", str(clone), "checkout", "--quiet", commit], capture_output=True, text=True
                )
            if cloned.returncode != 0:
                return None, f"could not clone {commit[:10]} of {branch}: {cloned.stderr}", False
            code, output, timed_out = _run_check(check, clone, timeout)
            return code, output.replace(str(checks_dir), "<checks>").replace(str(clone), "<repository>"), timed_out

    with closing(store.connect(home / "hrns.db")) as db:
        for check in check_files(checks_dir):
            started = clock.now()
            code, output, timed_out = attempt(check)
            rerun_code = rerun_output = None
            if code == 0:
                status = "passed"
            elif timed_out:
                status = "timeout"
            else:
                rerun_code, rerun_output, rerun_timed_out = attempt(check)
                if code == 125 and rerun_code == 125:
                    status = "not run"
                elif rerun_code == 0:
                    status = "passed" if code == 125 else "unreliable"
                else:
                    status = "timeout" if rerun_timed_out else "failed"
            if len(output) > 20000:
                output = f"[first {len(output) - 20000} characters omitted; they were not kept]\n" + output[-20000:]
            db.execute(
                """INSERT INTO checks(prd,round,name,passed,exit_code,output,started_at,ended_at,commit_id,status,
                rerun_output,rerun_exit) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    prd_id,
                    number,
                    check.name,
                    int(status in ("passed", "unreliable")),
                    code,
                    output,
                    started,
                    clock.now(),
                    commit,
                    status,
                    rerun_output and rerun_output[-20000:],
                    rerun_code,
                ),
            )
            results.append({"name": check.name, "status": status, "output": output, "commit": commit})
    return results


class Checks:
    def __init__(self, server: Server) -> None:
        self.server = server
        self.check_tasks: dict[int, asyncio.Task[None]] = {}

    async def check_if_claimed(self, prd_id: int) -> bool:
        claims = self.server.q("SELECT * FROM events WHERE prd=? AND kind='done' AND delivered=0", (prd_id,))
        if not claims:
            return False
        for claim in claims:
            self.server.db.execute("UPDATE events SET delivered=1 WHERE id=?", (claim["id"],))
        self.start_checks(prd_id)
        return True

    def start_checks(self, prd_id: int) -> None:
        if self.server.prd(prd_id)["phase"] != "rechecking fixtures":
            self.server.set_prd(prd_id, phase="checking")
        self.check_tasks[prd_id] = asyncio.create_task(self.run_checks(prd_id))

    def repair_record(self, prd_id: int, number: int) -> dict[str, str]:
        row = self.server.one(
            "SELECT data FROM events WHERE prd=? AND kind='fixture_repair' AND json_extract(data,'$.round')=? "
            "ORDER BY id DESC LIMIT 1",
            (prd_id, number),
        )
        return json.loads(row["data"]) if row else {}

    def resume_checker(self, prd: PrdRow, number: int, failures: list[CheckResult]) -> bool:
        checker = self.server.one(
            "SELECT * FROM agents WHERE prd=? AND role='checker' AND state='finished' AND session_id IS NOT NULL",
            (prd["id"],),
        )
        if not checker or prd["checks_source"] != "writer" or not prd["checks"]:
            return False
        repair = Path(checker["worktree"]) / f"repair-{number}"
        previous = self.repair_record(prd["id"], number)
        try:
            if previous:
                repair = Path(tempfile.mkdtemp(prefix=f"repair-{number}-", dir=repair.parent))
            shutil.copytree(prd["checks"], repair, dirs_exist_ok=True)
        except OSError:
            return False
        commit = failures[0]["commit"]
        diagnostics = "\n".join(f"{failure['name']}: {failure['output'][-2000:]}" for failure in failures)
        earlier_work = f"\n\nYou can inspect your earlier repair draft at {previous['directory']}." if previous else ""
        self.server.emit(
            "fixture_repair",
            f"Resuming the original checker for round {number} on {commit[:10]}:\n{diagnostics}",
            prd=prd["id"],
            agent=checker["id"],
            data={"round": number, "commit": commit, "original": prd["checks"], "directory": str(repair)},
        )
        self.server.set_prd(prd["id"], phase="repairing fixtures")
        self.server.set_agent(
            checker["id"],
            state="waiting",
            resumed=1,
            ended_at=None,
            final_message=None,
            pending_reason="fixture repair",
            pending_prompt=(
                f"Repair the check setup in {repair} for product commit {commit}. "
                "Edit only those copies and preserve every assertion and requirement. If you can fix the setup, "
                "submit the same check filenames from that directory with `hrns checks ready FILE...`. "
                f"Otherwise explain what is blocking the checks.\n\n{diagnostics}"
                + earlier_work
                + checker_instructions(self.server.project(prd["project"])["repo"])
            ),
        )
        self.server.poke()
        return True

    def repair_checks(self, name: str) -> Result:
        prd = owner.require_prd(self.server, name, "hrns prd repair-checks {}")
        prd_id = prd["id"]
        project = self.server.project(prd["project"])
        if prd["state"] != "not delivered" or prd["checks_source"] != "writer":
            raise Refused("repair-checks requires an undelivered PRD with checker-written checks")
        if self.server.one("SELECT 1 FROM prds WHERE project=? AND state='running'", (project["id"],)):
            raise Refused("another PRD is already active in this project")
        if self.server.one(
            "SELECT 1 FROM prds WHERE project=? AND title=? AND state IN ('queued','delivered') AND id>?",
            (project["id"], prd["title"], prd_id),
        ):
            raise Refused("a newer attempt of this PRD is already queued or delivered")
        rows = self.server.q(
            "SELECT name,status,output,commit_id FROM checks WHERE prd=? AND round="
            "(SELECT max(round) FROM checks WHERE prd=?) AND status IN ('failed','timeout') ORDER BY id",
            (prd_id, prd_id),
        )
        commits = {row["commit_id"] for row in rows}
        if len(commits) != 1 or None in commits or "" in commits:
            raise Refused("no failed check round with a recorded product commit")
        number = len(self.server.q("SELECT 1 FROM events WHERE prd=? AND kind='check_result'", (prd_id,))) + 1
        failures: list[CheckResult] = [
            {"name": row["name"], "status": row["status"], "output": row["output"], "commit": row["commit_id"]}
            for row in rows
        ]
        if not self.resume_checker(prd, number, failures):
            raise Refused("the original checker session or check files are unavailable")
        self.server.emit(
            "prd_reopened",
            f"Reopened {owner.label(self.server, prd)} for check repair: {prd['outcome_detail']}",
            prd=prd_id,
        )
        self.server.set_prd(prd_id, state="running", outcome=None, outcome_detail=None, ended_at=None, work_since=None)
        self.server.db.execute("UPDATE projects SET paused=0 WHERE id=?", (project["id"],))
        self.server.poke()
        return {"text": f"{owner.label(self.server, prd)} resumed at check repair. Later PRDs stay queued."}

    async def finish_fixture_repair(self, prd: PrdRow) -> None:
        number = len(self.server.q("SELECT 1 FROM events WHERE prd=? AND kind='check_result'", (prd["id"],))) + 1
        repair = self.repair_record(prd["id"], number)
        if not repair or prd["checks"] == repair["original"]:
            await self.server.runs.end_prd(prd["id"], "not delivered", "checker could not repair the check setup")
            return
        self.server.set_prd(prd["id"], phase="rechecking fixtures")
        self.start_checks(prd["id"])

    def submit_fixture_repair(self, prd: PrdRow, files: list[str]) -> Result:
        number = len(self.server.q("SELECT 1 FROM events WHERE prd=? AND kind='check_result'", (prd["id"],))) + 1
        record = self.repair_record(prd["id"], number)
        if not record or prd["checks"] != record["original"]:
            raise Refused("no fixture repair awaiting submission")
        source = Path(record["directory"])
        original = Path(record["original"])
        expected = {
            path.name
            for path in original.iterdir()
            if path.is_file() and os.access(path, os.X_OK) and not path.name.startswith(".")
        }
        submitted = {Path(name).resolve() for name in files}
        if submitted != {source / name for name in expected} or not all(path.is_file() for path in submitted):
            raise Refused("submit the same executable checks from the fixture repair directory")
        executable = {
            path.name
            for path in source.iterdir()
            if path.is_file() and os.access(path, os.X_OK) and not path.name.startswith(".")
        }
        if executable != expected:
            raise Refused("keep the same executable checks in the fixture repair directory")
        target = original.parent / source.name.replace("repair-", "repaired-", 1)
        with tempfile.TemporaryDirectory(dir=target.parent) as staging:
            copy = Path(staging) / "checks"
            shutil.copytree(source, copy)
            copy.replace(target)
        self.server.set_prd(prd["id"], checks=str(target))
        return {"text": "Stored the repaired checks. Finish your turn so hrns can rerun them."}

    async def run_checks(self, prd_id: int) -> None:
        try:
            prd = self.server.prd(prd_id)
            if not prd["checks"]:
                await self.server.runs.end_prd(prd_id, "delivered", "the lead said it was done; nothing checked it")
                return
            number = len(self.server.q("SELECT 1 FROM events WHERE prd=? AND kind='check_result'", (prd_id,))) + 1
            repair = self.repair_record(prd_id, number)
            pinned = repair.get("commit") if prd["phase"] == "rechecking fixtures" else None
            self.server.db.execute("DELETE FROM checks WHERE prd=? AND round>=?", (prd_id, number))
            results = await asyncio.to_thread(
                _checks_sync,
                self.server.home,
                self.server.project(prd["project"])["repo"],
                self.server.settings(prd)["branch"],
                prd_id,
                prd["checks"],
                number,
                pinned,
            )
        finally:
            self.check_tasks.pop(prd_id, None)
        failed = [result for result in results if result["status"] in ("failed", "timeout")]
        setup = [
            result
            for result in failed
            if any(line.startswith("HRNS_SETUP_FAILURE:") for line in result["output"].splitlines())
        ]
        if setup:
            if not repair and self.resume_checker(prd, number, setup):
                return
            detail = " | ".join(result["output"][-500:].strip() for result in setup)
            await self.server.runs.end_prd(prd_id, "not delivered", f"check setup blocked: {detail}")
            return
        if pinned and not failed:
            repo = self.server.project(prd["project"])["repo"]
            if git(repo, "rev-parse", self.server.settings(prd)["branch"], check=False) != pinned:
                self.server.set_prd(prd_id, phase="checking")
                self.start_checks(prd_id)
                return
        counted = [result for result in results if result["status"] != "not run"]
        for result in results:
            if result["status"] == "unreliable":
                self.server.notify(
                    f"unreliable:{prd_id}:{result['name']}",
                    f"{owner.label(self.server, prd)}: the check {result['name']} failed "
                    f"and then passed on the same commit ({result['commit'][:10]}). The check needs fixing.",
                    prd=prd_id,
                )
            elif result["status"] == "not run":
                self.server.notify(
                    f"notrun:{prd_id}:{number}:{result['name']}",
                    f"{owner.label(self.server, prd)}: the check {result['name']} "
                    f"was not run in round {number}: a machine could not be reached (exit 125 twice).",
                    prd=prd_id,
                )
        self.server.emit(
            "check_result",
            f"check round {number}: {len(counted) - len(failed)} of {len(counted)} passed",
            prd=prd_id,
            data={"round": number, "passed": len(counted) - len(failed), "total": len(counted)},
        )
        rounds = self.server.settings(prd)["rounds"]
        lead = self.server.one("SELECT * FROM agents WHERE prd=? AND role='lead'", (prd_id,))
        if not failed:
            await self.server.runs.end_prd(prd_id, "delivered", f"every check passed in round {number}")
        elif number > rounds:
            await self.server.runs.end_prd(
                prd_id, "not delivered", f"{len(failed)} of {len(counted)} checks still failed after round {number}"
            )
        else:
            left = rounds + 1 - number
            parts = [
                f"The finished work was checked (round {number}). {len(failed)} of {len(counted)} checks failed. "
                f"{left} more round{'s' if left != 1 else ''} of checks remain after this one is fixed. "
                "Fix the failures below, then run `hrns done` again.\n"
            ]
            for result in failed:
                output = result["output"]
                if len(output) > 2000:
                    output = (
                        f"[first {len(output) - 2000} characters omitted; full output: "
                        f"hrns check-output {result['name']}]\n" + output[-2000:]
                    )
                timed = " (timed out; not rerun)" if result["status"] == "timeout" else ""
                parts.append(f"### {result['name']}{timed}\n```\n{output}\n```")
            unreliable = [result["name"] for result in results if result["status"] == "unreliable"]
            if unreliable:
                parts.append(
                    "Unreliable: " + ", ".join(unreliable) + ". This check gave different results on the "
                    "same commit; the check may be at fault. It is counted as passed."
                )
            not_run = [result["name"] for result in results if result["status"] == "not run"]
            if not_run:
                parts.append("Not run (a machine could not be reached): " + ", ".join(not_run) + ".")
            self.server.set_prd(prd_id, phase="building")
            self.server.set_agent(lead["id"], state="waiting", pending_prompt="\n".join(parts), pending_reason="checks")
        self.server.poke()
