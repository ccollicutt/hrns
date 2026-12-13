"""The report written when a PRD run ends: report.md and report.json."""

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any, TypedDict

from . import __version__, backends, clock, pacing, store
from .agents import git, state_dir
from .backends import DEFAULT
from .clock import utc_clock
from .limits import duration
from .slugs import label
from .store import NotesTable, PrdRow, ProjectRow

BRIEFS = Path(__file__).resolve().parent / "briefs"


# The shapes of report.json. Their keys are the scorecard's names.
class TokenCounts(TypedDict):
    input: int
    output: int
    cached: int
    cache_write: int


class ModelUse(TypedDict):
    model: str | None  # None: the agent's default, never reported
    turns: int


class AgentReport(TypedDict):
    id: int
    role: str
    model: str | None  # the model of its latest turn that reported one, else the one requested
    effort: str | None
    tokens: TokenCounts
    cost: float | None  # what the agent priced its turns at, when it reports a price (pi)
    models: list[ModelUse]  # each model its turns ran, in the order first used


class SkillUse(TypedDict):
    loads: int
    agents: dict[str, int]


class HoldSpan(TypedDict):
    reason: str
    detail: str
    started_at: float
    seconds: float


class Unreliable(TypedDict):
    name: str
    first_output: str
    second_output: str


class Failure(TypedDict):
    name: str
    output: str


class Round(TypedDict):
    round: int
    commit: str | None
    passed: list[str]
    failed: list[str]
    timeouts: list[str]
    not_run: list[str]
    unreliable: list[Unreliable]
    failures: list[Failure]


class Checks(TypedDict):
    checked: bool
    source: str
    rounds: list[Round]
    rounds_allowed: int
    last_failures: list[Failure]


class Snapshot(TypedDict):
    percent: float
    resets_at: float | None
    observed_at: float


class Point(TypedDict):
    at: float
    window: str
    percent: float


class Blocker(TypedDict):
    text: str
    agent: int | None
    at: float
    requirement: int | None


class Report(TypedDict):
    run: str
    prd: int
    title: str
    slug: str
    project: str
    version: str
    model: str | None  # the models that ran: the most common across the role's turns
    effort: str | None
    worker_model: str | None
    worker_effort: str | None
    model_requested: str | None  # what Hrns passed, or None: the agent ran its own default
    worker_model_requested: str | None
    agents: list[AgentReport]
    briefs: dict[str, str]
    brief_folder: str | None
    skills: dict[str, SkillUse]
    repository: str
    outcome: str | None
    outcome_detail: str | None
    seconds: float
    working_seconds: float
    hours: float | None
    hold_seconds: dict[str, float]
    holds: list[HoldSpan]
    checks: Checks
    claims: list[str | None]
    usage_initial: dict[str, Snapshot | None]
    usage_final: dict[str, Snapshot | None]
    usage_change: dict[str, float] | str  # "not metered" for an agent with no allowance to read
    windows_crossed: int
    allowed_agents_seconds: dict[str, float]
    readings: list[Point]
    turns: int
    turns_by_ending: dict[str, int]
    agents_started: int
    limit_exits: int
    unexplained_exits: int
    tokens_by_agent: dict[str, TokenCounts]
    tokens_by_role: dict[str, TokenCounts]
    tokens_total: TokenCounts
    cost: float | None  # the agents' own pricing of the run, when they report one
    resumes_by_reason: dict[str, int]
    commits_on_main: int | None
    unreliable_checks: list[Unreliable]
    agent_tables: list[NotesTable]
    blockers: list[Blocker]


def version() -> str:
    return __version__


def brief_hashes(folder: str | None = None) -> dict[str, str]:
    """The hash of each brief used: a variant folder's file where it has one, else the shipped brief."""
    hashes: dict[str, str] = {}
    for shipped in sorted(BRIEFS.glob("*.md")):
        variant = Path(folder) / shipped.name if folder else None
        path = variant if variant and variant.is_file() else shipped
        hashes[shipped.name] = hashlib.sha256(path.read_bytes()).hexdigest()[:12]
    return hashes


def skills(db: sqlite3.Connection, prd_id: int) -> dict[str, SkillUse]:
    """{skill: {"loads": n, "agents": {"lead-3": n}}} for the skills the PRD's agents loaded."""
    found: dict[str, SkillUse] = {}
    for row in db.execute(
        """SELECT s.skill, a.role, a.id, count(*) n FROM skill_uses s JOIN agents a ON a.id=s.agent
            WHERE a.prd=? GROUP BY s.skill, a.id ORDER BY s.skill, a.id""",
        (prd_id,),
    ):
        entry = found.setdefault(row["skill"], SkillUse(loads=0, agents={}))
        entry["loads"] += row["n"]
        entry["agents"][f"{row['role']}-{row['id']}"] = row["n"]
    return found


def _reading(db: sqlite3.Connection, window: str, at: float, backend: str) -> Snapshot | None:
    """The reading in force at a time: the last one before it, else the first after it."""
    row = (
        db.execute(
            """SELECT * FROM usage WHERE window=? AND error IS NULL AND observed_at<=? AND backend=?
        ORDER BY observed_at DESC LIMIT 1""",
            (window, at, backend),
        ).fetchone()
        or db.execute(
            """SELECT * FROM usage WHERE window=? AND error IS NULL AND observed_at>? AND backend=?
        ORDER BY observed_at LIMIT 1""",
            (window, at, backend),
        ).fetchone()
    )
    return Snapshot(percent=row["percent"], resets_at=row["resets_at"], observed_at=row["observed_at"]) if row else None


def ran(db: sqlite3.Connection, prd: int, workers: bool) -> str | None:
    """The model most of the workers' turns ran (workers=True), or most of the lead's and check writer's."""
    found = db.execute(
        f"""SELECT model FROM turns WHERE model IS NOT NULL AND agent IN
        (SELECT id FROM agents WHERE prd=? AND role {"=" if workers else "!="} 'worker')
        GROUP BY model ORDER BY count(*) DESC, max(id) DESC LIMIT 1""",  # noqa: S608  # one of two fixed operators
        (prd,),
    ).fetchone()
    return found["model"] if found else None


def build(db: sqlite3.Connection, prd: PrdRow, project: ProjectRow) -> Report:
    started = prd["started_at"] or prd["created_at"]
    ended = prd["ended_at"] or clock.now()
    settings: dict[str, Any] = json.loads(prd["settings"] or "{}")
    account = settings.get("agent") or DEFAULT
    holds: list[HoldSpan] = []
    by_reason: dict[str, float] = {}
    for hold in db.execute(
        "SELECT * FROM holds WHERE started_at<? AND (ended_at IS NULL OR ended_at>?) AND backend=? ORDER BY id",
        (ended, started, account),
    ):
        seconds = min(hold["ended_at"] or ended, ended) - max(hold["started_at"], started)
        holds.append(
            HoldSpan(
                reason=hold["reason"], detail=hold["detail"], started_at=hold["started_at"], seconds=round(seconds, 1)
            )
        )
        by_reason[hold["reason"]] = round(by_reason.get(hold["reason"], 0) + seconds, 1)
    rounds: list[Round] = []
    for (number,) in db.execute("SELECT DISTINCT round FROM checks WHERE prd=? ORDER BY round", (prd["id"],)):
        rows = db.execute("SELECT * FROM checks WHERE prd=? AND round=? ORDER BY id", (prd["id"], number)).fetchall()
        status = {r["name"]: r["status"] or ("passed" if r["passed"] else "failed") for r in rows}
        rounds.append(
            Round(
                round=number,
                commit=rows[0]["commit_id"],
                passed=[r["name"] for r in rows if status[r["name"]] in ("passed", "unreliable")],
                failed=[r["name"] for r in rows if status[r["name"]] in ("failed", "timeout")],
                timeouts=[r["name"] for r in rows if status[r["name"]] == "timeout"],
                not_run=[r["name"] for r in rows if status[r["name"]] == "not run"],
                unreliable=[
                    Unreliable(
                        name=r["name"],
                        first_output=r["output"][-2000:],
                        second_output=(r["rerun_output"] or "")[-2000:],
                    )
                    for r in rows
                    if status[r["name"]] == "unreliable"
                ],
                failures=[
                    Failure(name=r["name"], output=r["output"][-2000:])
                    for r in rows
                    if status[r["name"]] in ("failed", "timeout")
                ],
            )
        )
    agents = db.execute("SELECT * FROM agents WHERE prd=? ORDER BY id", (prd["id"],)).fetchall()
    tokens_by_agent: dict[str, TokenCounts] = {}
    tokens_by_role: dict[str, TokenCounts] = {}
    by_role: list[AgentReport] = []
    for agent in agents:
        row = db.execute(
            """SELECT coalesce(sum(tokens_in),0) i, coalesce(sum(tokens_out),0) o,
            coalesce(sum(tokens_cached),0) c, coalesce(sum(tokens_cache_write),0) w, sum(cost) cost
            FROM turns WHERE agent=?""",
            (agent["id"],),
        ).fetchone()
        tokens_by_agent[f"{agent['role']}-{agent['id']}"] = TokenCounts(
            input=row["i"], output=row["o"], cached=row["c"], cache_write=row["w"]
        )
        models: list[ModelUse] = []
        for used in db.execute(
            "SELECT model, count(*) n FROM turns WHERE agent=? GROUP BY model ORDER BY min(id)", (agent["id"],)
        ):
            models.append(ModelUse(model=used["model"], turns=used["n"]))
        by_role.append(
            AgentReport(
                id=agent["id"],
                role=agent["role"],
                model=agent["model"],
                effort=agent["effort"],
                tokens=tokens_by_agent[f"{agent['role']}-{agent['id']}"],
                cost=round(row["cost"], 6) if row["cost"] else None,
                models=models,
            )
        )
        role = tokens_by_role.setdefault(agent["role"], TokenCounts(input=0, output=0, cached=0, cache_write=0))
        role["input"] += row["i"]
        role["output"] += row["o"]
        role["cached"] += row["c"]
        role["cache_write"] += row["w"]
    kinds: dict[str, int] = {
        r["exit_kind"] or "unfinished": r["n"]
        for r in db.execute(
            "SELECT exit_kind, count(*) n FROM turns WHERE agent IN (SELECT id FROM agents WHERE prd=?) "
            "GROUP BY exit_kind",
            (prd["id"],),
        )
    }
    try:
        commits = int(git(project["repo"], "rev-list", "--count", f"{prd['start_commit']}..{settings.get('branch')}"))
    except (RuntimeError, ValueError, TypeError):
        commits = None
    resumes: dict[str, int] = {
        r["reason"]: r["n"]
        for r in db.execute(
            """SELECT reason, count(*) n FROM turns WHERE reason IS NOT NULL
            AND agent IN (SELECT id FROM agents WHERE prd=?) GROUP BY reason""",
            (prd["id"],),
        )
    }
    roles = tokens_by_role.values()
    totals = TokenCounts(
        input=sum(t["input"] for t in roles),
        output=sum(t["output"] for t in roles),
        cached=sum(t["cached"] for t in roles),
        cache_write=sum(t["cache_write"] for t in roles),
    )
    sessions = {
        round(r[0] / 60)
        for r in db.execute(
            "SELECT resets_at FROM usage WHERE window='session' AND error IS NULL AND resets_at IS NOT NULL "
            "AND observed_at BETWEEN ? AND ? AND backend=?",
            (started, ended, account),
        )
    }
    claims = [
        json.loads(r["data"]).get("summary")
        for r in db.execute("SELECT data FROM events WHERE prd=? AND kind='done' ORDER BY id", (prd["id"],))
    ]
    initial = {window: _reading(db, window, started, account) for window in ("session", "weekly")}
    final = {window: _reading(db, window, ended, account) for window in ("session", "weekly")}
    change: dict[str, float] = {}
    for window in ("session", "weekly"):
        first, last = initial[window], final[window]
        if first and last:
            change[window] = round(last["percent"] - first["percent"], 1)
    backend = backends.BACKENDS.get(account)
    metered = backend is None or backend.metered
    costs = [a["cost"] for a in by_role if a["cost"]]
    return {
        "run": f"prd-{prd['id']}",
        "prd": prd["id"],
        "title": prd["title"],
        "slug": prd["slug"],
        "project": project["name"],
        "version": version(),
        "model": ran(db, prd["id"], workers=False) or settings.get("model"),
        "effort": settings.get("effort"),
        "worker_model": ran(db, prd["id"], workers=True) or settings.get("worker_model"),
        "worker_effort": settings.get("worker_effort"),
        "model_requested": settings.get("model"),
        "worker_model_requested": settings.get("worker_model"),
        "agents": sorted(by_role, key=lambda a: ({"checker": 0, "lead": 1}.get(a["role"], 2), a["id"])),
        "briefs": brief_hashes(settings.get("briefs")),
        "brief_folder": settings.get("briefs"),
        "skills": skills(db, prd["id"]),
        "repository": project["repo"],
        "outcome": prd["outcome"],
        "outcome_detail": prd["outcome_detail"],
        "seconds": round(ended - started, 1),
        "working_seconds": round(prd["worked"], 1),
        "hours": settings.get("hours"),
        "hold_seconds": by_reason,
        "holds": holds,
        "checks": {
            "checked": bool(prd["checks"]),
            "source": prd["checks_source"],
            "rounds": rounds,
            "rounds_allowed": (settings.get("rounds") or 0) + 1,
            "last_failures": rounds[-1]["failures"] if rounds else [],
        },
        "claims": claims,
        "usage_initial": initial,
        "usage_final": final,
        "usage_change": change if metered else "not metered",
        "windows_crossed": max(0, len(sessions) - 1),
        "allowed_agents_seconds": pacing.levels(db, started, ended, account),
        "readings": [
            Point(at=r["observed_at"], window=r["window"], percent=r["percent"])
            for r in db.execute(
                "SELECT * FROM usage WHERE error IS NULL AND observed_at BETWEEN ? AND ? AND backend=? ORDER BY id",
                (started, ended, account),
            )
        ],
        "turns": sum(kinds.values()),
        "turns_by_ending": kinds,
        "agents_started": len([a for a in agents if a["started_at"]]),
        "limit_exits": kinds.get("limit", 0),
        "unexplained_exits": kinds.get("error", 0) + kinds.get("unknown", 0),
        "tokens_by_agent": tokens_by_agent,
        "tokens_by_role": tokens_by_role,
        "tokens_total": totals,
        "cost": round(sum(costs), 6) if costs else None,
        "resumes_by_reason": resumes,
        "commits_on_main": commits,
        "unreliable_checks": [u for r in rounds for u in r["unreliable"]],
        "agent_tables": store.notes_tables(state_dir(project["repo"]) / "notes.db"),
        "blockers": [
            Blocker(text=r["text"], agent=r["agent"], at=r["created_at"], requirement=r["requirement"])
            for r in db.execute("SELECT * FROM reports WHERE prd=? ORDER BY id", (prd["id"],))
        ],
    }


def markdown(data: Report) -> str:
    lines = [
        f"# Hrns report: {label(data['prd'], data['slug'], data['title'])} ({data['project']})",
        "",
        f"**Outcome:** {data['outcome']}" + (f" ({data['outcome_detail']})" if data["outcome_detail"] else ""),
        f"**Time:** {duration(data['working_seconds'])} working of "
        + (f"{duration(data['hours'] * 3600)}" if data["hours"] is not None else "no limit")
        + f", {duration(data['seconds'])} wall time",
        "",
    ]
    lines.append(
        "**Holding:** "
        + (", ".join(f"{reason} {duration(seconds)}" for reason, seconds in data["hold_seconds"].items()) or "none")
    )
    lines += ["", "## Checks", ""]
    source = {"owner": "written by the owner", "writer": "written by the check writer"}.get(data["checks"]["source"])
    if not data["checks"]["checked"]:
        lines.append(
            "Nothing checked the work: the PRD had no checks"
            + (" (the check writer wrote none)." if data["checks"]["source"] == "none" else ".")
        )
    else:
        lines.append(f"Checks {source}.")
        if not data["checks"]["rounds"]:
            lines.append("No check round ran.")
    for round_ in data["checks"]["rounds"]:
        lines.append(
            f"- Round {round_['round']} on {(round_.get('commit') or '?')[:10]}: {len(round_['passed'])} passed, "
            f"{len(round_['failed'])} failed"
            + (f" ({', '.join(round_['failed'])})" if round_["failed"] else "")
            + (f", {len(round_['unreliable'])} unreliable" if round_.get("unreliable") else "")
            + (f", timed out: {', '.join(round_['timeouts'])}" if round_.get("timeouts") else "")
            + (f", not run: {', '.join(round_['not_run'])}" if round_.get("not_run") else "")
        )
    for check in data["unreliable_checks"]:
        lines += [
            "",
            f"### Unreliable: {check['name']}",
            "",
            "First run:",
            "```",
            check["first_output"],
            "```",
            "Second run, same commit:",
            "```",
            check["second_output"],
            "```",
        ]
    for failure in data["checks"]["last_failures"]:
        lines += ["", f"### {failure['name']}", "", "```", failure["output"][-2000:], "```"]
    lines += ["", "## Usage", ""]
    if isinstance(data["usage_change"], str):
        lines.append(f"- {data['usage_change']}: the agent has no allowance to read")
    for window in ("session", "weekly") if not isinstance(data["usage_change"], str) else ():
        start, end = data["usage_initial"][window], data["usage_final"][window]
        lines.append(
            f"- {window}: {start['percent']:.0f}% at start, {end['percent']:.0f}% at end"
            if start and end
            else f"- {window}: no reading"
        )
    lines.append(f"- Session windows crossed: {data['windows_crossed']}")
    lines.append(f"- Allowed agents: {pacing.describe_levels(data['allowed_agents_seconds'])}")
    held = data["hold_seconds"]
    lines.append(
        f"- Held by pace {duration(held.get('pace', 0))}, by the session ceiling "
        f"{duration(held.get('session', 0))}, by the weekly target {duration(held.get('weekly', 0))}"
    )
    for hold in data["holds"]:
        lines.append(
            f"- Hold ({hold['reason']}) from {utc_clock(hold['started_at'])} for "
            f"{duration(hold['seconds'])}: {hold['detail']}"
        )
    lines += [
        "",
        "## Work",
        "",
        f"- Turns: {data['turns']} ({', '.join(f'{k} {v}' for k, v in data['turns_by_ending'].items()) or 'none'})",
        f"- Agents started: {data['agents_started']}",
        f"- Limit exits: {data['limit_exits']}",
        f"- Unexplained exits: {data['unexplained_exits']}",
        f"- Commits on main: {data['commits_on_main']}",
    ]
    lines += ["", "## Agents", ""]
    lines += [
        f"- {a['role']} {a['id']} ({models_text(a)}, effort {a['effort']}): {a['tokens']['input']} in, "
        f"{a['tokens']['output']} out, {a['tokens']['cached']} cache read, {a['tokens']['cache_write']} cache write"
        + (f", cost {a['cost']:.4f}" if a.get("cost") else "")
        for a in data["agents"]
    ]
    total = data["tokens_total"]
    every = total["input"] + total["output"] + total["cached"] + total["cache_write"]
    lines.append(
        f"- Total: {total['input']} in, {total['output']} out, {total['cached']} cache read, "
        f"{total['cache_write']} cache write ({every} tokens)"
        + (f", cost {data['cost']:.4f}" if data.get("cost") else "")
    )
    lines.append(
        "- Resumes: "
        + (", ".join(f"{reason} {count}" for reason, count in data["resumes_by_reason"].items()) or "none")
    )
    lines += ["", "## Skills", ""]
    lines += [
        f"- {name}: loaded {s['loads']} time{'s' if s['loads'] != 1 else ''}, by "
        + ", ".join(f"{agent.replace('-', ' ')} ({count})" for agent, count in s["agents"].items())
        for name, s in data["skills"].items()
    ] or ["No skills were loaded."]
    lines += ["", "## Coordination", ""]
    lines += [f"- {t['name']}: {t['rows']} rows" for t in data["agent_tables"]] or ["The agents made no tables."]
    lines += ["", "## Blockers", ""]
    lines += [f"- {b['text']}" for b in data["blockers"] if not b.get("requirement")] or ["None reported."]
    unmet = [b for b in data["blockers"] if b.get("requirement")]
    if unmet:
        lines += ["", "## Requirements reported as not possible as written", ""]
        lines += [f"- Requirement {b['requirement']}: {b['text']}" for b in unmet]
    return "\n".join(lines) + "\n"


def models_text(agent: AgentReport) -> str:
    """The agent's model, or each model it used with its turns when it changed between turns."""
    used = agent.get("models") or []
    if len(used) > 1:
        return ", ".join(
            f"{u['model'] or 'default'} for {u['turns']} turn{'s' if u['turns'] != 1 else ''}" for u in used
        )
    return agent["model"] or "default"


def write(db: sqlite3.Connection, prd: PrdRow, project: ProjectRow, home: str | Path) -> Report:
    data = build(db, prd, project)
    text = markdown(data)
    folder = Path(home) / "reports"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"prd-{prd['id']}.json").write_text(json.dumps(data, indent=2, sort_keys=True))
    (folder / f"prd-{prd['id']}.md").write_text(text)
    local = state_dir(project["repo"]) / "reports"
    local.mkdir(parents=True, exist_ok=True)
    (local / f"prd-{prd['id']}.md").write_text(text)
    (local / f"prd-{prd['id']}.json").write_text(json.dumps(data, indent=2, sort_keys=True))
    return data
