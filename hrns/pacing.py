"""Pacing: how many agents may run, so the account reaches its weekly target evenly by the reset."""

import sqlite3
import statistics
from typing import TypedDict

from . import config, store
from .clock import utc_clock
from .store import PacingRow

WEEK = 7 * 86400
STEP = 600  # at most one step up or down per 10 minutes
BAND = 2  # within 2 points of the target is on pace
UNKNOWN_COST = 10  # the hold threshold until the session cost is learned


class Pace(TypedDict):
    weekly: float
    reset: float
    target: float
    target_now: float
    lead: float
    cost: float | None
    allowed: int
    max_agents: int
    sessions_left: float | None


def target_now(target: float, weekly_reset: float, now: float) -> float:
    start = weekly_reset - WEEK
    return target * min(max(now - start, 0), WEEK) / WEEK


def decide(
    weekly: float,
    weekly_reset: float,
    session: float | None,
    now: float,
    current: int,
    last_change: float | None,
    max_agents: int,
    target: float,
    reserve: float,
    cost: float | None,
) -> tuple[int, str, float, float]:
    """The pacer's table (PRD-05 section 2). Returns (allowed, reason, target_now, lead)."""
    aim = target_now(target, weekly_reset, now)
    lead = weekly - aim
    if weekly >= target:
        return 0, "weekly target reached", aim, lead
    if session is not None and session >= 100 - reserve:
        return 0, "session ceiling", aim, lead
    if lead > (cost if cost is not None else UNKNOWN_COST):
        return 0, "far ahead", aim, lead
    if lead < -BAND:
        return max_agents, "behind", aim, lead
    wanted = max(1, current - 1) if lead > BAND else max(1, current)
    wanted = min(wanted, max_agents)
    if wanted != current and last_change is not None and now - last_change < STEP:
        wanted = current
    return wanted, "ahead" if lead > BAND else "on pace", aim, lead


def latest(db: sqlite3.Connection, backend: str) -> PacingRow | None:
    return db.execute("SELECT * FROM hrns_pacing WHERE backend=? ORDER BY id DESC LIMIT 1", (backend,)).fetchone()


def allowed(db: sqlite3.Connection, backend: str) -> int:
    """Agents allowed now on one agent's account: the pacer's count, or max_agents with pacing off or before its
    first reading."""
    max_agents = config.account()["max_agents"]
    row = latest(db, backend)
    if not config.pacing(backend)["enabled"] or row is None:
        return max_agents
    return min(row["allowed"], max_agents)


def pairs(db: sqlite3.Connection, backend: str, limit: int = 50) -> list[float]:
    """Weekly points per session point, from consecutive readings in which both windows rose. An account without
    a session window has none."""
    rows = db.execute(
        """SELECT observed_at, window, percent FROM usage WHERE error IS NULL AND window IS NOT NULL AND backend=?
        ORDER BY observed_at DESC, id DESC LIMIT 2000""",
        (backend,),
    ).fetchall()
    readings: dict[float, dict[str, float]] = {}
    for row in rows:
        readings.setdefault(row["observed_at"], {})[row["window"]] = row["percent"]
    ordered = [readings[at] for at in sorted(readings) if {"session", "weekly"} <= set(readings[at])]
    ratios: list[float] = []
    for before, after in zip(ordered, ordered[1:], strict=False):
        session, weekly = after["session"] - before["session"], after["weekly"] - before["weekly"]
        if session > 0 and weekly > 0:
            ratios.append(weekly / session)
    return ratios[-limit:]


def session_cost(db: sqlite3.Connection, backend: str) -> float | None:
    """The share of the week one full session uses, once at least 10 pairs are known; else None."""
    ratios = pairs(db, backend)
    return statistics.median(ratios) * 100 if len(ratios) >= 10 else None


def caps(backend: str) -> tuple[float, float]:
    """(session cap, weekly cap) in force: the pace's ceiling and target, or the account's caps with pacing off."""
    account, pacing = config.account(), config.pacing(backend)
    if not pacing["enabled"]:
        return account["session_cap"], account["weekly_cap"]
    return min(account["session_cap"], 100 - pacing["session_reserve"]), pacing["target"]


def state(db: sqlite3.Connection, now: float, backend: str) -> Pace | None:
    """What status and the limits line show about the pace, or None without a weekly reading."""
    weekly = store.latest_reading(db, "weekly", backend)
    if not config.pacing(backend)["enabled"] or weekly is None or not weekly["resets_at"]:
        return None
    target = config.pacing(backend)["target"]
    aim = target_now(target, weekly["resets_at"], now)
    cost = session_cost(db, backend)
    return {
        "weekly": weekly["percent"],
        "reset": weekly["resets_at"],
        "target": target,
        "target_now": aim,
        "lead": weekly["percent"] - aim,
        "cost": cost,
        "allowed": allowed(db, backend),
        "max_agents": config.account()["max_agents"],
        "sessions_left": (target - weekly["percent"]) / cost if cost else None,
    }


def where(pace: Pace) -> str:
    lead = pace["lead"]
    if abs(lead) <= BAND:
        return "on pace"
    return "ahead of pace" if lead > 0 else "behind pace"


def weekly_text(pace: Pace) -> str:
    """weekly 33% (on pace for 90% by Mon 14 Dec 09:00 UTC)"""
    return f"weekly {pace['weekly']:.0f}% ({where(pace)} for {pace['target']:.0f}% by {utc_clock(pace['reset'])})"


def table(db: sqlite3.Connection, now: float, backend: str) -> str:
    """`hrns pace`: the last 24 hours by hour, the session cost, and the last 10 changes."""
    lines = [
        *([] if state(db, now, backend) else ["Pacing is off, or there is no weekly reading yet."]),
        "",
        "hour (UTC)         weekly  session  target now  allowed",
    ]
    for hour in range(23, -1, -1):
        end = now - hour * 3600
        weekly = db.execute(
            """SELECT * FROM usage WHERE window='weekly' AND error IS NULL AND observed_at<=? AND backend=?
            ORDER BY observed_at DESC LIMIT 1""",
            (end, backend),
        ).fetchone()
        session = db.execute(
            """SELECT * FROM usage WHERE window='session' AND error IS NULL AND observed_at<=? AND backend=?
            ORDER BY observed_at DESC LIMIT 1""",
            (end, backend),
        ).fetchone()
        change = db.execute(
            "SELECT * FROM hrns_pacing WHERE at<=? AND backend=? ORDER BY id DESC LIMIT 1", (end, backend)
        ).fetchone()
        if weekly is None:
            continue
        aim = target_now(config.pacing(backend)["target"], weekly["resets_at"], end) if weekly["resets_at"] else None
        lines.append(
            f"{utc_clock(end):<18} {weekly['percent']:>5.0f}%  {session['percent'] if session else 0:>6.0f}%"
            f"  {aim if aim is not None else 0:>9.0f}%  {change['allowed'] if change else '-':>7}"
        )
    cost = session_cost(db, backend)
    lines += [
        "",
        f"Session cost: {cost:.1f}% of the week per full session"
        if cost
        else f"Session cost: unknown ({len(pairs(db, backend))} of 10 reading pairs)",
        "",
        "Last changes:",
    ]
    changes = db.execute("SELECT * FROM hrns_pacing WHERE backend=? ORDER BY id DESC LIMIT 10", (backend,)).fetchall()
    lines += [
        f"  {utc_clock(c['at'])}: {c['allowed']} allowed, {c['reason']} (weekly {c['weekly']:.0f}%, "
        f"target now {c['target_now']:.0f}%)"
        for c in changes
    ] or ["  none"]
    return "\n".join(lines)


def levels(db: sqlite3.Connection, started: float, ended: float, backend: str) -> dict[str, float]:
    """Seconds spent at each allowed-agents level between two times."""
    rows = db.execute("SELECT at, allowed FROM hrns_pacing WHERE backend=? ORDER BY id", (backend,)).fetchall()
    spent: dict[str, float] = {}
    level: int | None = None
    since = started
    for row in rows:
        if row["at"] <= started:
            level = row["allowed"]
            continue
        if row["at"] >= ended:
            break
        if level is not None:
            spent[str(level)] = spent.get(str(level), 0) + row["at"] - since
        level, since = row["allowed"], row["at"]
    if level is not None:
        spent[str(level)] = spent.get(str(level), 0) + ended - since
    return {key: round(value, 1) for key, value in spent.items()}


def describe_levels(spent: dict[str, float]) -> str:
    from .limits import duration

    return ", ".join(f"{level} agents {duration(seconds)}" for level, seconds in sorted(spent.items())) or "no pacing"
