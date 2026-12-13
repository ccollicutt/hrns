"""Socket commands for running agents."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .. import clock
from ..agents import create_worktree
from ..limits import (
    compute_hold,
    hook_text,
    limits_line,
)
from ..protocol import Result
from ..store import AgentRow
from . import owner
from .support import (
    Refused,
    cut,
    row_id,
)

if TYPE_CHECKING:
    from .daemon import Server


def op_spawn(server: Server, args: dict[str, Any], agent: AgentRow) -> Result:
    prd = server.prd(agent["prd"])
    settings = server.settings(prd)
    project = server.project(prd["project"])
    active = len(
        server.q(
            "SELECT 1 FROM agents WHERE prd=? AND role='worker' AND state IN ('starting','running','waiting')",
            (prd["id"],),
        )
    )
    queued = active >= settings["workers"]
    worker = server.runs.new_agent(
        prd["id"], "worker", "", None, args["task"], task=args["task"], state="queued" if queued else "starting"
    )
    path, branch = create_worktree(project["repo"], f"p{prd['id']}-w{worker}", settings["branch"])
    server.set_agent(worker, worktree=str(path), branch=branch)
    server.emit("spawn", f"worker {worker} requested: {args['task'][:200]}", prd=prd["id"], agent=worker)
    server.poke()
    if queued:
        return {
            "text": f"Worker {worker} on branch {branch} is queued: {active} workers are running, the limit is "
            f"{settings['workers']}. It starts when one finishes."
        }
    return {"text": f"Worker {worker} started on branch {branch}."}


def op_workers(server: Server, args: dict[str, Any], agent: AgentRow) -> Result:
    if args.get("full") is not None:
        worker = server.one("SELECT * FROM agents WHERE prd=? AND role='worker' AND id=?", (agent["prd"], args["full"]))
        if worker is None:
            raise Refused(f"no worker {args['full']} on this PRD")
        return {
            "text": worker["final_message"] or f"Worker {worker['id']} has no final message yet ({worker['state']})."
        }
    rows = server.q("SELECT * FROM agents WHERE prd=? AND role='worker' ORDER BY id", (agent["prd"],))
    return {
        "text": "\n".join(
            f"{r['id']}\t{r['state']}\t{r['branch']}\t{r['model'] or 'default'}\t"
            + cut(
                " ".join((r["final_message"] or r["last_line"] or "").split()),
                300,
                f"[cut; full text: hrns workers --full {r['id']}]",
            )
            for r in rows
        )
        or "No workers."
    }


def op_check_output(server: Server, args: dict[str, Any], agent: AgentRow) -> Result:
    number = args.get("round") or (server.one("SELECT max(round) r FROM checks WHERE prd=?", (agent["prd"],))["r"])
    row = server.one(
        "SELECT * FROM checks WHERE prd=? AND round=? AND name=? ORDER BY id DESC LIMIT 1",
        (agent["prd"], number, args["name"]),
    )
    if row is None:
        raise Refused(f"no output for a check named {args['name']} in round {number}")
    return {"text": row["output"]}


def op_done(server: Server, args: dict[str, Any], agent: AgentRow) -> Result:
    server.emit(
        "done",
        f"done claimed: {args.get('summary', '')[:300]}",
        prd=agent["prd"],
        agent=agent["id"],
        data={"summary": args.get("summary", "")},
    )
    return {"text": "Recorded. End your turn now; the finished work is checked when it ends."}


def op_report(server: Server, args: dict[str, Any], agent: AgentRow) -> Result:
    prd = server.prd(agent["prd"])
    report_id = row_id(
        server.db.execute(
            "INSERT INTO reports(prd,agent,text,created_at,requirement) VALUES(?,?,?,?,?)",
            (prd["id"], agent["id"], args["text"], clock.now(), args.get("requirement")),
        )
    )
    server.emit("blocker", f"blocker reported: {args['text']}", prd=prd["id"], agent=agent["id"])
    project = server.project(prd["project"])
    server.notify(
        f"blocker:{report_id}",
        f"{project['name']}: blocker reported on {owner.label(server, prd)}: {args['text']}",
        prd=prd["id"],
    )
    return {
        "text": "Recorded and sent to the owner. Nobody will answer during this run; carry on with anything else "
        "you can do."
    }


def op_limits(server: Server, args: dict[str, Any], agent: AgentRow) -> Result:
    prd = server.prd(agent["prd"])
    backend = server.backend_for(prd)
    if args.get("hook"):
        return {"text": hook_text(server.db, agent, prd, backend)}
    return {"text": limits_line(server.db, prd, hold=compute_hold(server.db, backend), backend=backend)}


def op_checks_ready(server: Server, args: dict[str, Any], agent: AgentRow) -> Result:
    prd = server.prd(agent["prd"])
    if agent["state"] == "running" and prd["phase"] == "repairing fixtures":
        return server.checks.submit_fixture_repair(prd, args["files"])
    if agent["state"] != "running" or prd["phase"] != "writing checks":
        raise Refused("checks ready is available only while writing the original checks")
    target = server.home / "checks" / f"prd-{prd['id']}" / "ready"
    if target.exists():
        shutil.rmtree(target)
    target.mkdir(parents=True)
    names: list[str] = []
    files: list[str] = args.get("files") or []
    for name in files:
        source = Path(name)
        if not source.is_absolute():
            source = Path(args.get("cwd") or agent["worktree"]) / source
        if not source.is_file():
            raise Refused(f"no file {name}")
        destination = target / source.name
        shutil.copy(source, destination)
        destination.chmod(0o755)
        names.append(source.name)
    if not names:
        raise Refused("name at least one check file")
    server.set_prd(prd["id"], checks=str(target), checks_source="writer")
    server.emit("checks_ready", f"check writer wrote {len(names)} checks: {', '.join(names)}", prd=prd["id"])
    return {"text": f"Stored {len(names)} checks: {', '.join(names)}. Finish your turn with a short summary."}
