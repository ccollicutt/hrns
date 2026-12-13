"""Socket commands for the owner."""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .. import backends, clock, pacing, slugs
from .. import config as configm
from ..agents import exclude_from_git
from ..backends import Backend
from ..clock import utc_clock
from ..config import ConfigError
from ..limits import (
    Hold,
    account_lines,
    compute_hold,
    duration,
    not_metered,
    usage_line,
    worked,
)
from ..protocol import PrdInfo, ProjectInfo, Result
from ..store import AgentRow, PrdRow, ProjectRow
from .support import (
    Refused,
    count,
    fit,
    names,
    row_id,
    started_at,
    table,
)

if TYPE_CHECKING:
    from .daemon import Server


def op_ping(server: Server, args: dict[str, Any]) -> Result:
    return {"pid": os.getpid(), "socket": str(server.socket), "home": str(server.home)}


async def op_shutdown(server: Server, args: dict[str, Any]) -> Result:
    asyncio.get_running_loop().call_later(0.1, lambda: asyncio.ensure_future(server.shutdown(args.get("grace"))))
    return {"text": "hrnsd is stopping."}


def op_account_show(server: Server, args: dict[str, Any]) -> Result:
    account = configm.account()
    return {
        "account": account,
        "text": "\n".join(
            [
                f"Session cap  {account['session_cap']:g}%",
                f"Weekly cap   {account['weekly_cap']:g}%",
                f"Max agents   {account['max_agents']}",
                f"Notify       {account['notify'] or 'none'}",
                *usage_lines(server, "Usage        "),
            ]
        ),
    }


def op_config_reload(server: Server, args: dict[str, Any]) -> Result:
    try:
        messages = server.reload_config()
    except ConfigError as error:
        raise Refused(f"{error}\nThe previous settings stay in force.") from None
    return {"text": "\n".join([f"Reloaded {configm.path()}.", *messages])}


def op_config_show(server: Server, args: dict[str, Any]) -> Result:
    return {"text": f"# Settings in force, from {configm.path()}\n" + configm.show(configm.CURRENT or {})}


def op_project_add(server: Server, args: dict[str, Any]) -> Result:
    """Add a project: a table appended to the file, or for the bench a project with its own settings."""
    name = args["name"]
    if not name or any(c in name for c in " /\t\n"):
        raise Refused("a project name has no spaces or slashes")
    if server.one("SELECT 1 FROM projects WHERE name=? AND removed=0", (name,)):
        raise Refused(f"a project named {name} exists")
    for (other,) in server.q("SELECT name FROM projects WHERE removed=0"):
        if other.startswith(name) or name.startswith(other):
            raise Refused(
                f"{name} and the project {other} would share a prefix; "
                "a project's name can't start another's, so every prefix stays unique"
            )
    repo = Path(args["repo"]).resolve()
    if not (repo / ".git").exists():
        raise Refused(f"{repo} is not a git repository")
    given = {key: args.get(key) for key in ("branch", "priority", "agent") if args.get(key) is not None}
    if args.get("bench"):
        briefs = args.get("briefs")
        if briefs and not Path(briefs).is_dir():
            raise Refused(f"{briefs} is not a directory")
        overrides = {
            **given,
            **{key: args.get(key) for key in configm.BUILTIN["defaults"] if args.get(key) is not None},
            "repo": str(repo),
        }
        try:
            configm.parse(configm.table_text(name, overrides), "the bench settings")
        except ConfigError as error:
            raise Refused(str(error)) from None
        server.db.execute(
            "INSERT INTO projects(name,repo,bench,overrides,created_at) VALUES(?,?,1,?,?)",
            (name, str(repo), json.dumps({**overrides, "briefs": briefs}), clock.now()),
        )
        exclude_from_git(repo)
        server.notes_db({"repo": str(repo)})
        return {"text": f"Bench project {name} added: {repo}."}
    file = configm.path()
    text = configm.table_text(name, {"repo": str(repo), **given})
    existing = file.read_text() if file.exists() else ""
    try:
        data = configm.parse(existing + "\n" + text, str(file))
        server.apply_config(data)
    except ConfigError as error:
        raise Refused(str(error)) from None
    configm.append(file, text)
    branch = configm.resolve(data, name)["branch"][0]
    return {"text": f"Project {name} added to {file}: {repo} on {branch}."}


def live_hold(server: Server, backend: Backend) -> Hold | None:
    """An account's hold as it is now, for display; the scheduler's copy can lag a request by one tick."""
    return compute_hold(server.db, backend)


def usage_text(server: Server, backend: Backend) -> str:
    """An account's usage line, named when more than one agent is in use; one that isn't metered says so."""
    text = usage_line(server.db, backend)
    return server.named(backend, text) if backend.metered else text


def usage_lines(server: Server, label: str) -> list[str]:
    """The usage line of each account in use, named when there is more than one."""
    lines = [usage_text(server, backend) for backend in server.in_use()]
    return [(label if index == 0 else " " * len(label)) + line for index, line in enumerate(lines)]


def account_section(server: Server) -> list[str]:
    """status and pace: each account's lines; named, and indented under the name, with more than one."""
    backends_ = server.in_use()
    lines: list[str] = []
    for backend in backends_:
        running = sum(1 for name in server.task_backend.values() if name == backend.name)
        own = account_lines(server.db, running, backend, hold=live_hold(server, backend))
        if not backend.metered:
            lines += [not_metered(backend), *(f"  {line}" for line in own)]
            continue
        lines += own if len(backends_) == 1 else [f"{backend.name}:", *(f"  {line}" for line in own)]
    return lines


def project_state(server: Server, project: ProjectRow, current: PrdRow | None, hold: Hold | None = None) -> str:
    if project["paused"]:
        running = current and server.q("SELECT 1 FROM agents WHERE prd=? AND state='running'", (current["id"],))
        return "pausing (turns finishing)" if running else "paused"
    if not current:
        return "idle (queue empty)"
    phase = current["phase"]
    if phase in ("checking", "repairing fixtures", "rechecking fixtures"):
        return phase
    if server.q("SELECT 1 FROM agents WHERE prd=? AND state='running'", (current["id"],)):
        return "writing checks" if current["phase"] == "writing checks" else "working"
    backend = server.backend_for(current)
    if hold if hold is not None else live_hold(server, backend):
        return "holding"
    return "waiting for a turn"


def op_project_list(server: Server, args: dict[str, Any]) -> Result:
    lines: list[str] = []
    data: list[ProjectInfo] = []
    for project in server.q("SELECT * FROM projects WHERE removed=0 ORDER BY id"):
        current = server.one("SELECT * FROM prds WHERE project=? AND state='running'", (project["id"],))
        queue = server.runs.queued(project["id"])
        state = project_state(server, project, current)
        data.append(
            {
                "name": project["name"],
                "repo": project["repo"],
                "current": current["id"] if current else None,
                "queued": len(queue),
                "state": state,
                "paused": bool(project["paused"]),
            }
        )
        lines.append(
            f"{project['name']}\t{project['repo']}\t"
            f"{'PRD ' + str(current['id']) if current else '-'}\t{len(queue)} queued\t{state}"
        )
    if args.get("table") and lines:
        rows = [line.split("\t") for line in lines]
        return {"projects": data, "text": table(["NAME", "REPO", "PRD", "QUEUED", "STATE"], rows)}
    return {"projects": data, "text": "\n".join(lines) or "No projects."}


def op_project_pause(server: Server, args: dict[str, Any]) -> Result:
    project = server.project_named(args["name"])
    server.db.execute("UPDATE projects SET paused=1 WHERE id=?", (project["id"],))
    return {"text": f"{project['name']} is paused: running turns finish, nothing new starts."}


def op_project_resume(server: Server, args: dict[str, Any]) -> Result:
    project = server.project_named(args["name"])
    server.db.execute("UPDATE projects SET paused=0 WHERE id=?", (project["id"],))
    server.poke()
    return {"text": f"{project['name']} resumed."}


def op_project_remove(server: Server, args: dict[str, Any]) -> Result:
    project = server.project_named(args["name"])
    if not project["bench"]:
        raise Refused(
            f"projects live in {configm.path()}: remove [projects.{project['name']}] there, then run "
            "`hrns config reload`"
        )
    if not project["paused"]:
        raise Refused(f"pause {project['name']} first")
    running = server.one(
        """SELECT 1 FROM agents a JOIN prds d ON d.id=a.prd WHERE d.project=? AND a.state='running'""",
        (project["id"],),
    )
    if running or any(
        prd["id"] in server.checks.check_tasks for prd in server.running_prds() if prd["project"] == project["id"]
    ):
        raise Refused(f"{project['name']} still has agents running")
    server.db.execute("UPDATE projects SET removed=1 WHERE id=?", (project["id"],))
    return {"text": f"{project['name']} removed. The repository and its records are kept."}


def op_prd_add(server: Server, args: dict[str, Any]) -> Result:
    project = server.project_named(args["project"])
    checks = None
    if args.get("checks"):
        checks = Path(args["checks"]).resolve()
        repo = Path(project["repo"])
        if not checks.is_dir():
            raise Refused(f"{checks} is not a directory")
        if checks == repo or repo in checks.parents:
            raise Refused("the checks directory must lie outside the repository")
    if args.get("hours") is not None and args["hours"] != "none" and float(args["hours"]) <= 0:
        raise Refused("--hours is a positive number, or none")
    title = args.get("title") or args.get("name") or "PRD"
    taken = {row[0] for row in server.db.execute("SELECT slug FROM prds WHERE project=?", (project["id"],))}
    slug = slugs.unique(title, taken)
    positions = [
        row[0]
        for row in server.db.execute("SELECT position FROM prds WHERE project=? AND state='queued'", (project["id"],))
    ]
    position = (
        (min(positions) - 1 if positions else 0)
        if args.get("first")
        else (max(positions) + 1 if positions else (server.one("SELECT max(position) FROM prds")[0] or 0) + 1)
    )
    folder = server.home / "prds"
    folder.mkdir(parents=True, exist_ok=True)
    prd_id = row_id(
        server.db.execute(
            """INSERT INTO prds(project,title,slug,path,checks,checks_source,hours,rounds,position,
        created_at,retry_of) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (
                project["id"],
                title,
                slug,
                "",
                str(checks) if checks else None,
                "owner" if checks else "writer",
                args.get("hours"),
                args.get("rounds"),
                position,
                clock.now(),
                args.get("retry_of"),
            ),
        )
    )
    path = folder / f"prd-{prd_id}.md"
    try:
        path.write_text(args["text"])
    except OSError:
        server.db.execute("DELETE FROM prds WHERE id=?", (prd_id,))
        raise
    server.set_prd(prd_id, path=str(path))
    server.emit("prd_queued", f"{label(server, server.prd(prd_id))} queued", prd=prd_id)
    server.poke()
    name = f"{project['name']}/{slug}"
    return {"id": prd_id, "slug": slug, "project": project["name"], "text": f"queued {name} as PRD {prd_id}"}


def prd_line(server: Server, prd: PrdRow) -> str:
    check = server.q(
        "SELECT round, sum(passed) p, count(*) n FROM checks WHERE prd=? GROUP BY round ORDER BY round DESC LIMIT 1",
        (prd["id"],),
    )
    checked = (
        f"checks {check[0]['p']}/{check[0]['n']} (round {check[0]['round']})"
        if check
        else ("no checks" if prd["checks_source"] == "none" else "checks not run")
    )
    hours = server.settings(prd).get("hours") if prd["settings"] else prd["hours"]
    time_text = f"worked {duration(worked(prd))}" + (
        f" of {duration(hours * 3600)}" if hours and not isinstance(hours, str) else ""  # str: "none"
    )
    outcome = f" ({prd['outcome']})" if prd["outcome"] and prd["outcome"] != prd["state"] else ""
    phase = f" [{prd['phase']}]" if prd["phase"] else ""
    return f"{prd['id']}\t{prd['state']}{outcome}{phase}\t{prd['title']}\t{time_text}\t{checked}"


def op_prd_list(server: Server, args: dict[str, Any]) -> Result:
    if args.get("project"):
        projects = [server.project_named(args["project"])]
    else:
        projects = server.q("SELECT * FROM projects WHERE removed=0 ORDER BY id")
    lines: list[str] = []
    data: list[PrdInfo] = []
    rows: list[list[str]] = []
    for project in projects:
        prds = server.q(
            """SELECT * FROM prds WHERE project=? AND state!='removed' ORDER BY
            CASE state WHEN 'queued' THEN 2 WHEN 'running' THEN 1 ELSE 0 END, coalesce(started_at, 1e18),
            position, id""",
            (project["id"],),
        )
        if len(projects) > 1:
            lines.append(f"{project['name']}:")
        for prd in prds:
            line = prd_line(server, prd) + f"\t{project['name']}\t{prd['slug']}"
            lines.append(("  " if len(projects) > 1 else "") + line)
            cells = line.split("\t")
            rows.append([cells[0], fit(prd["slug"], 40), *cells[1:5], fit(project["name"], 30)])
            data.append(
                {
                    "id": prd["id"],
                    "project": project["name"],
                    "title": prd["title"],
                    "slug": prd["slug"],
                    "state": prd["state"],
                    "outcome": prd["outcome"],
                    "worked": worked(prd),
                }
            )
    if args.get("table") and rows:
        return {"prds": data, "text": table(["ID", "NAME", "STATE", "TITLE", "WORKED", "CHECKS", "PROJECT"], rows)}
    return {"prds": data, "text": "\n".join(lines) or "No PRDs."}


def require_prd(server: Server, name: int | str, usage: str = "hrns prd show {}") -> PrdRow:
    """A PRD by its number, its slug, a prefix only its slug has, or any of those after `project/`.

    A number is always a number (slugs are never all digits) and an exact slug beats a prefix. When more than
    one PRD matches, the refusal lists them and shows `usage` with the first one's full name.
    """
    text = str(name).strip()
    if text.isdigit():
        prd = server.find_prd(int(text))
        if prd is None or prd["state"] == "removed":
            raise Refused(f"no PRD {text}; `hrns prd list` lists them")
        return prd
    sql = """SELECT prds.*, projects.name AS project_name FROM prds JOIN projects ON projects.id=prds.project
        WHERE prds.state!='removed' AND projects.removed=0"""
    params: list[object] = []
    project_part, _, slug_part = text.rpartition("/")
    if project_part:
        sql += " AND prds.project=?"
        params.append(server.project_named(project_part)["id"])
    rows = server.q(sql + " ORDER BY projects.id, prds.id", params)
    matches = [row for row in rows if row["slug"] == slug_part] or [
        row for row in rows if slug_part and row["slug"].startswith(slug_part)
    ]
    if len(matches) == 1:
        return server.prd(matches[0]["id"])
    if not matches:
        raise Refused(f"no PRD named {text}; `hrns prd list` lists them")
    full = [f"{row['project_name']}/{row['slug']}" for row in matches]
    listed = names([f"{name} (PRD {row['id']})" for name, row in zip(full, matches, strict=True)])
    raise Refused(
        f"`{text}` matches {len(matches)} PRDs: {listed}; add more of the name, or the project: "
        f"`{usage.format(full[0])}`"
    )


def label(server: Server, prd: PrdRow) -> str:
    """A PRD as the owner sees it named: `PRD 12 checkout`, with the title when it says more."""
    return slugs.label(prd["id"], prd["slug"], prd["title"])


def op_prd_preview(server: Server, args: dict[str, Any]) -> Result:
    from .preview import preview

    prd = require_prd(server, args["id"], "hrns prd preview {}")
    role = args.get("role")
    if role not in (None, "lead", "checker"):
        raise Refused("preview role must be lead or checker")
    return {"text": preview(server, prd, (role,) if role else ("lead", "checker"))}


def op_prd_show(server: Server, args: dict[str, Any]) -> Result:
    prd = require_prd(server, args["id"])
    project = server.project(prd["project"])
    lines = [
        f"{label(server, prd)} in {project['name']}: {prd['state']}"
        + (f", {prd['outcome']} ({prd['outcome_detail']})" if prd["outcome"] else "")
        + (f" [{prd['phase']}]" if prd["phase"] else "")
    ]
    hours = server.settings(prd)["hours"] if prd["started_at"] else None
    if hours is not None:
        lines.append(
            f"Worked {duration(worked(prd))} of {duration(hours * 3600)}; wall-clock limit "
            f"{time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime(started_at(prd) + 4 * hours * 3600))}"
        )
    elif prd["started_at"]:
        lines.append(f"Worked {duration(worked(prd))}, no working-time limit")
    backend = server.backend_for(prd)
    lines.append("Usage: " + usage_text(server, backend))
    hold = live_hold(server, backend)
    if hold and prd["state"] == "running":
        lines.append(hold["text"])
    lines.append("\nAgents:")
    for agent in server.q("SELECT * FROM agents WHERE prd=? ORDER BY id", (prd["id"],)):
        name = agent["role"] if agent["role"] != "worker" else f"worker {agent['id']} ({agent['branch']})"
        lines.append(
            f"  {name} [{agent['id']}]: {agent['state']}" + (f" — {agent['last_line']}" if agent["last_line"] else "")
        )
    checks = server.q("SELECT * FROM checks WHERE prd=? ORDER BY round, id", (prd["id"],))
    lines.append("\nChecks:" if checks else f"\nChecks: none run yet ({prd['checks_source']})")
    lines += [
        f"  round {c['round']} {c['name']}: {c['status'] or ('passed' if c['passed'] else 'failed')}" for c in checks
    ]
    reports = server.q("SELECT * FROM reports WHERE prd=? ORDER BY id", (prd["id"],))
    lines.append("\nProblems:" if reports else "\nProblems: none")
    lines += [f"  {utc_clock(r['created_at'])}: {r['text']}" for r in reports]
    report_path = server.home / "reports" / f"prd-{prd['id']}.md"
    report = None
    if prd["state"] not in ("queued", "running") and report_path.exists():
        lines += ["", report_path.read_text()]
        report = json.loads(report_path.with_suffix(".json").read_text())
    return {
        "text": "\n".join(lines),
        "report": report,
        "state": prd["state"],
        "outcome": prd["outcome"],
        "project": project["name"],
    }


def op_prd_move(server: Server, args: dict[str, Any]) -> Result:
    prd = require_prd(server, args["id"], "hrns prd move {}")
    if prd["state"] != "queued":
        raise Refused("only a queued PRD can be moved")
    queue = [row for row in server.runs.queued(prd["project"]) if row["id"] != prd["id"]]
    if args.get("first"):
        index = 0
    else:
        other_id: Any = args.get("before") or args.get("after")  # from the socket
        where = "--after" if args.get("after") else "--before"
        other = require_prd(server, other_id, f"hrns prd move {args['id']} {where} {{}}")
        ids = [row["id"] for row in queue]
        if other["id"] not in ids:
            raise Refused(f"PRD {other['id']} is not queued in the same project")
        index = ids.index(other["id"]) + (1 if args.get("after") else 0)
    queue.insert(index, prd)
    base = min([row["position"] for row in queue])
    for offset, row in enumerate(queue):
        server.set_prd(row["id"], position=base + offset)
    return {"text": "Queue: " + ", ".join(str(row["id"]) for row in queue)}


def op_prd_remove(server: Server, args: dict[str, Any]) -> Result:
    prd = require_prd(server, args["id"], "hrns prd remove {}")
    if prd["state"] != "queued":
        raise Refused("only a queued PRD can be removed; `hrns prd stop` stops a running one")
    server.set_prd(prd["id"], state="removed")
    return {"text": f"{label(server, prd)} removed from the queue."}


async def op_prd_stop(server: Server, args: dict[str, Any]) -> Result:
    prd = require_prd(server, args["id"], "hrns prd stop {}")
    if prd["state"] != "running":
        raise Refused(f"PRD {prd['id']} is not running")
    await server.runs.end_prd(prd["id"], "stopped", "stopped by the owner")
    return {"text": f"{label(server, prd)} stopped. The report is written."}


def op_prd_repair_checks(server: Server, args: dict[str, Any]) -> Result:
    return server.checks.repair_checks(args["id"])


def op_prd_retry(server: Server, args: dict[str, Any]) -> Result:
    prd = require_prd(server, args["id"], "hrns prd retry {}")
    if prd["state"] in ("queued", "running"):
        raise Refused(f"PRD {prd['id']} has not finished")
    project = server.project(prd["project"])
    result = op_prd_add(
        server,
        {
            "project": project["name"],
            "text": Path(prd["path"]).read_text(),
            "title": prd["title"],
            "checks": prd["checks"] if prd["checks_source"] == "owner" else None,
            "hours": prd["hours"],
            "rounds": prd["rounds"],
            "first": True,
            "retry_of": prd["id"],
        },
    )
    new_id = result.get("id", 0)  # op_prd_add always returns the new id
    return {
        **result,
        "text": f"queued {project['name']}/{result.get('slug')} as PRD {new_id}, "
        f"a retry of {label(server, prd)}, at the front",
    }


def agent_state(agent: AgentRow, prd: PrdRow) -> str:
    """An agent's state as status shows it: a lead whose `hrns done` is being checked waits for the checks."""
    if agent["role"] == "lead" and prd["phase"] == "checking" and agent["state"] == "running":
        return "waiting for checks"
    return agent["state"]


def op_status(server: Server, args: dict[str, Any]) -> Result:
    width = args.get("width") or 120
    hold = live_hold(server, backends.get(backends.DEFAULT))
    lines = [*account_section(server), ""]
    projects = server.q("SELECT * FROM projects WHERE removed=0 ORDER BY id")
    if not projects:
        lines.append("No projects.")
    for index, project in enumerate(sorted(projects, key=lambda p: -server.project_settings(p)["priority"])):
        current = server.one("SELECT * FROM prds WHERE project=? AND state='running'", (project["id"],))
        state = project_state(server, project, current)
        priority = server.project_settings(project)["priority"]
        section: list[str] = []
        hooks = ""
        agent_backend = backends.BACKENDS.get(server.project_settings(project)["agent"])
        if agent_backend is not None and not agent_backend.hooks:
            hooks = f" · hooks: off ({agent_backend.account_name})"
        if current:
            hours = server.settings(current)["hours"]
            state = "running hidden checks" if state == "checking" else state
            section.append(f"{project['name']} (priority {priority}){hooks}")
            section.append(
                f"  {label(server, current)}: {state} · worked {duration(worked(current))}"
                + (f" of {duration(hours * 3600)}" if hours is not None else "")
            )
            tokens = server.one(
                """SELECT coalesce(sum(tokens_in),0) i, coalesce(sum(tokens_out),0) o,
                coalesce(sum(tokens_cached),0) c, coalesce(sum(tokens_cache_write),0) w FROM turns
                WHERE agent IN (SELECT id FROM agents WHERE prd=?)""",
                (current["id"],),
            )
            section.append(
                f"  tokens {count(tokens['i'])} in · {count(tokens['o'])} out · {count(tokens['c'])} cache read · "
                f"{count(tokens['w'])} cache write"
            )
            agents = server.q(
                "SELECT * FROM agents WHERE prd=? AND state NOT IN ('finished','ended','interrupted') ORDER BY id",
                (current["id"],),
            )
            rows: list[list[str]] = []
            vendor = (server.settings(current).get("agent") or backends.DEFAULT) + "-"  # "sonnet-5-5", not the full id
            for agent in agents:
                name = f"{agent['role']} [{agent['id']}]"
                if agent["role"] == "worker" and agent["branch"]:
                    name += f" ({agent['branch'].rsplit('/', 1)[-1]})"
                model = (agent["model"] or "default").removeprefix(vendor)
                rows.append([name, agent_state(agent, current), model, " ".join((agent["last_line"] or "").split())])
            if rows:
                widths = [max(len(row[i]) for row in rows) for i in range(3)]
                section += [
                    "  " + "  ".join(cell.ljust(w) for cell, w in zip(row[:3], widths, strict=True)) + "  " + row[3]
                    for row in rows
                ]
        else:
            section.append(f"{project['name']} (priority {priority}){hooks}: {state}")
            last = server.one(
                "SELECT * FROM prds WHERE project=? AND ended_at IS NOT NULL ORDER BY ended_at DESC LIMIT 1",
                (project["id"],),
            )
            if last and last["outcome"] == "refused":  # the agent refused its model or effort: say so here
                section.append(f"  {label(server, last)}: refused ({last['outcome_detail']})")
        queue = server.runs.queued(project["id"])
        if queue:
            section.append(
                f"  next: {label(server, queue[0])}" + (f" and {len(queue) - 1} more" if len(queue) > 1 else "")
            )
        lines += ([""] if index else []) + [fit(line.rstrip(), width) for line in section]
    return {"text": "\n".join(lines), "hold": hold}


def op_pace(server: Server, args: dict[str, Any]) -> Result:
    lines: list[str] = []
    backends_ = server.in_use()
    for backend in backends_:
        running = sum(1 for name in server.task_backend.values() if name == backend.name)
        own = account_lines(server.db, running, backend, hold=live_hold(server, backend))
        if backend.metered:
            own = [*own, pacing.table(server.db, clock.now(), backend.name)]
        else:
            own = [not_metered(backend), *own]
        lines += own if len(backends_) == 1 else [f"== {backend.name}", *own, ""]
    return {"text": "\n".join(lines).rstrip("\n") if len(backends_) > 1 else "\n".join(lines)}


def op_log(server: Server, args: dict[str, Any]) -> Result:
    """One agent's log, by agent ID or by PRD with an optional role."""
    if "prd" in args:
        role = args.get("role")
        usage = f"hrns log {{}} {role}" if role else "hrns log {}"
        prd = require_prd(server, args["prd"], usage)
        rows = server.q(
            """SELECT * FROM agents WHERE prd=? AND (? IS NULL OR role=?)
            ORDER BY (? IS NULL AND state='running'), id""",
            (prd["id"], role, role, role),
        )
        if not rows:
            project = server.project(prd["project"])
            raise Refused(
                f"{label(server, prd)} has no {role or 'agents'}; "
                f"`hrns prd show {project['name']}/{prd['slug']}` shows its state"
            )
        if role == "worker" and len(rows) > 1:
            ids = [str(row["id"]) for row in rows]
            raise Refused(f"PRD {prd['id']} has workers {', '.join(ids[:-1])} and {ids[-1]}: run `hrns log {ids[0]}`")
        agent = rows[-1]
    else:
        agent = server.find_agent(int(args["agent"]))
        if agent is None:
            raise Refused(
                f"no agent {args['agent']}; `hrns status` shows the agents of running PRDs, "
                "`hrns prd show PRD` all of one PRD's"
            )
    return {
        "id": agent["id"],
        "state": agent["state"],
        "path": str(server.home / "logs" / f"agent-{agent['id']}.jsonl"),
        "agent": server.settings(server.prd(agent["prd"])).get("agent"),
    }
