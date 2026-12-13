"""Holds for each agent's account, and the line that shows an agent its time and allowance."""

import json
import os
import sqlite3
from typing import NotRequired, TypedDict

from . import config, pacing, store
from .backends import Backend
from .clock import now as clock_now
from .clock import utc_clock
from .store import AccountHoldRow, AgentRow, PrdRow
from .usage import interval, stale_after


class Hold(TypedDict):
    """Why new work waits: reason, until when if known, a line for people, and when it began if an exit showed it."""

    reason: str
    until: float | None
    text: str
    since: NotRequired[float]


def duration(seconds: float) -> str:
    seconds = max(0, int(seconds))
    hours, minutes = divmod(seconds // 60, 60)
    if hours >= 24:
        return f"{hours // 24}d {hours % 24}h"
    if hours and minutes:
        return f"{hours}h{minutes:02d}m"
    if hours:
        return f"{hours}h"
    if minutes:
        return f"{minutes}m"
    return f"{seconds}s"


def pct(value: float | None) -> str:
    return f"{value:.0f}%" if value is not None else "?"


def account_holds(db: sqlite3.Connection, backend: str) -> dict[str, AccountHoldRow]:
    return {row["kind"]: row for row in db.execute("SELECT * FROM account_holds WHERE backend=?", (backend,))}


def compute_hold(db: sqlite3.Connection, backend: Backend, now: float | None = None) -> Hold | None:
    """The hold on one agent's account now, as {reason, until, text}, or None. A hold an agent's exit showed also
    has `since`: when that turn ended, which is when the work stopped. An account without a session window has
    no session limit."""
    now = clock_now() if now is None else now
    name = backend.name
    session_cap, weekly_cap = pacing.caps(name)
    held = account_holds(db, name)
    signin = held.get("signin")
    if signin and signin["signature"] == backend.credentials_signature():
        return {
            "reason": "signin",
            "until": None,
            "since": signin["observed_at"],
            "text": f"holding: sign-in failed ({signin['evidence']}); waiting for the credential file to change",
        }
    if not backend.metered:
        return unknown_hold(held)  # no readings: no limit, cap or pace, and no reading to miss
    last = store.last_success(db, name)
    limit = held.get("limit")
    if limit and (limit["until"] or 0) > now and not (last and last > limit["observed_at"]):
        return {
            "reason": "limit",
            "until": limit["until"],
            "since": limit["observed_at"],
            "text": f"holding: limit reached, resets {utc_clock(limit['until'])}"
            + (f" ({limit['evidence']})" if limit["evidence"] else ""),
        }
    unknown = unknown_hold(held, now)
    if unknown:
        return unknown
    if last is None or now - last > stale_after():
        error = store.last_error(db, name)
        since = f"since {utc_clock(last)}" if last else "yet"
        return {
            "reason": "no_reading",
            "until": None,
            "text": f"holding: no usage reading {since}" + (f" (last error: {error['error']})" if error else ""),
        }
    reached = db.execute(
        "SELECT * FROM usage WHERE error IS NULL AND backend=? AND observed_at=? AND reached IS NOT NULL LIMIT 1",
        (name, last),
    ).fetchone()
    if reached:
        return {
            "reason": "limit",
            "until": reached["resets_at"],
            "text": f"holding: {reached['reached']}, resets {utc_clock(reached['resets_at'])}",
        }
    weekly = store.latest_reading(db, "weekly", name)
    if weekly and weekly["percent"] >= weekly_cap:
        return {
            "reason": "weekly",
            "until": weekly["resets_at"],
            "text": f"holding: weekly {pct(weekly['percent'])} of {pct(weekly_cap)} "
            f"{'target' if config.pacing(name)['enabled'] else 'cap'}, resets {utc_clock(weekly['resets_at'])}",
        }
    session = store.latest_reading(db, "session", name)
    if session and session["percent"] >= session_cap:
        resets = session["resets_at"]
        until = resets if resets and resets > now else session["observed_at"] + interval()
        return {
            "reason": "session",
            "until": until,
            "text": f"holding: session {pct(session['percent'])} of {pct(session_cap)} cap, resets {utc_clock(resets)}",
        }
    paced = pacing.latest(db, name) if config.pacing(name)["enabled"] else None
    if paced and paced["allowed"] == 0 and paced["reason"] == "far ahead":
        return {
            "reason": "pace",
            "until": None,
            "text": f"holding: {paced['lead']:.0f} points ahead of pace (weekly {pct(paced['weekly'])}, target now "
            f"{pct(paced['target_now'])}); new work waits for the target to catch up",
        }
    return None


def unknown_hold(held: dict[str, AccountHoldRow], now: float | None = None) -> Hold | None:
    """The backoff after unexplained failures, while it lasts."""
    now = clock_now() if now is None else now
    unknown = held.get("unknown")
    if not unknown or (unknown["until"] or 0) <= now:
        return None
    why = f"{unknown['count']} unexplained fast exits"
    if unknown["count"] is None:  # a failed turn whose reading failed too
        why = f"a turn failed and {(json.loads(unknown['evidence'] or '[]') or ['the usage reading failed'])[0]}"
    return {
        "reason": "unknown",
        "until": unknown["until"],
        "text": f"holding: {why}, retry at {utc_clock(unknown['until'])}",
    }


def not_metered(backend: Backend) -> str:
    """The line shown in place of an account's readings when it has no allowance to read."""
    return f"{backend.name}: not metered"


def no_session(db: sqlite3.Connection, backend: Backend) -> bool:
    """An account whose readings have no session window: no session limit, not a missing reading."""
    return not backend.session_window and store.latest_reading(db, "session", backend.name) is None


def other_windows(db: sqlite3.Connection, backend: Backend) -> list[str]:
    """Windows of the latest reading that aren't paced: a second window of the same name (the higher percent is the
    one paced), or one with another name from an older Hrns. Shown with their percent."""
    last = store.last_success(db, backend.name)
    rows = db.execute(
        """SELECT window, percent FROM usage WHERE error IS NULL AND backend=? AND observed_at=?
        ORDER BY window, percent DESC, id DESC""",
        (backend.name, last),
    ).fetchall()
    seen: set[str] = set()
    shown: list[str] = []
    for row in rows:
        if row["window"] in ("session", "weekly") and row["window"] not in seen:
            seen.add(row["window"])
            continue
        shown.append(f"{row['window']} {pct(row['percent'])}")
    return shown


def usage_line(db: sqlite3.Connection, backend: Backend, now: float | None = None) -> str:
    """session 64% of 90% cap, resets 03:30 UTC · weekly 31% of 50% cap, or with pacing:
    weekly 31% (on pace for 90% by Mon 14 Dec 09:00 UTC). Without a session window: weekly 12% (no session window)."""
    if not backend.metered:
        return not_metered(backend)
    now = clock_now() if now is None else now
    name = backend.name
    pace = pacing.state(db, now, name)
    parts: list[str] = []
    sessionless = no_session(db, backend)
    for window, cap in zip(("session", "weekly"), pacing.caps(name), strict=True):
        if window == "session" and sessionless:
            continue
        reading = store.latest_reading(db, window, name)
        if reading is None:
            parts.append(f"{window} reading missing")
            continue
        text = f"{window} {pct(reading['percent'])} of {pct(cap)} cap"
        if window == "weekly" and pace:
            text = pacing.weekly_text(pace)
        if window == "weekly" and sessionless:
            text += " (no session window)"
        if reading["resets_at"] and window == "session":
            text += f", resets {utc_clock(reading['resets_at'])}"
        if now - reading["observed_at"] > stale_after():
            text += f" (stale: read {utc_clock(reading['observed_at'])})"
        parts.append(text)
    return " · ".join(parts + other_windows(db, backend))


def account_lines(
    db: sqlite3.Connection,
    running: int,
    backend: Backend,
    now: float | None = None,
    hold: Hold | None = None,
) -> list[str]:
    """status and pace: the week, the session and the agents on three labelled lines, and a hold on a fourth.
    An account that isn't metered has the agents and the hold only."""
    name = backend.name
    now = clock_now() if now is None else now
    if not backend.metered:
        lines = [f"Agents   {running} running, {pacing.allowed(db, name)} allowed"]
        if hold:
            lines.append(f"Hold     {hold['text']}" + (f" (until {utc_clock(hold['until'])})" if hold["until"] else ""))
        return lines
    pace = pacing.state(db, now, name)
    session_cap, weekly_cap = pacing.caps(name)

    def window(name_: str, cap: float) -> str:
        if name_ == "session" and no_session(db, backend):
            return "no session window"
        reading = store.latest_reading(db, name_, name)
        if reading is None:
            return "reading missing"
        if name_ == "weekly" and pace:
            lead = pace["lead"]
            side = f"{abs(lead):.0f} point{'' if round(abs(lead)) == 1 else 's'} {'ahead' if lead >= 0 else 'behind'}"
            text = f"{pct(reading['percent'])} used, target now {pct(pace['target_now'])} ({side}"
            text += ", on pace)" if abs(lead) <= pacing.BAND else ")"
        else:
            text = f"{pct(reading['percent'])} of {pct(cap)} cap"
        if reading["resets_at"]:
            text += f" · resets {utc_clock(reading['resets_at'])}"
        if now - reading["observed_at"] > stale_after():
            text += f" (stale: read {utc_clock(reading['observed_at'])})"
        return text

    session = window("session", session_cap)
    if no_session(db, backend):
        pass
    elif pace and pace["cost"]:
        session += f" · cost per session {pace['cost']:.0f}% (≈ {pace['sessions_left']:.1f} sessions left)"
    elif pace:
        session += " · cost per session unknown"
    lines = [
        f"Week     {window('weekly', weekly_cap)}",
        f"Session  {session}",
        f"Agents   {running} running, {pacing.allowed(db, name)} allowed",
    ]
    others = other_windows(db, backend)
    if others:
        lines.insert(2, f"Other    {', '.join(others)} (not paced)")
    if hold:
        lines.append(f"Hold     {hold['text']}" + (f" (until {utc_clock(hold['until'])})" if hold["until"] else ""))
    return lines


def worked(prd: PrdRow, now: float | None = None) -> float:
    now = clock_now() if now is None else now
    return prd["worked"] + (now - prd["work_since"] if prd["work_since"] else 0)


def limits_line(
    db: sqlite3.Connection,
    prd: PrdRow,
    now: float | None = None,
    hold: Hold | None = None,
    backend: Backend | None = None,
) -> str:
    """The agent's own account only (the default agent's when none is given), not the other agents' accounts."""
    from .backends import DEFAULT, get

    backend = backend or get(DEFAULT)
    now = clock_now() if now is None else now
    settings = json.loads(prd["settings"] or "{}")
    hours = settings.get("hours", 12)
    if hours is None:
        line = f"Elapsed {duration(worked(prd, now))} · {usage_line(db, backend, now)}"
    else:
        wall = (prd["started_at"] or now) + 4 * hours * 3600
        line = (
            f"Elapsed {duration(worked(prd, now))} of {duration(hours * 3600)} working time "
            f"(time in holds is not counted; deadline {utc_clock(wall)} at the latest) · {usage_line(db, backend, now)}"
        )
    if hold:
        line += f" · {hold['text']}"
    return line


def hold_coming(db: sqlite3.Connection, hold: Hold | None, backend: str) -> bool:
    if hold:
        return True
    for window, cap in zip(("session", "weekly"), pacing.caps(backend), strict=True):
        reading = store.latest_reading(db, window, backend)
        if reading and reading["percent"] >= cap - 5:
            return True
    return False


def news_for(db: sqlite3.Connection, agent: AgentRow) -> list[str]:
    """Undelivered news for a lead: finished workers and check results."""
    if agent["role"] != "lead":
        return []
    rows = db.execute(
        """SELECT * FROM events WHERE prd=? AND delivered=0 AND kind IN ('worker_finished','check_result')
        ORDER BY id""",
        (agent["prd"],),
    ).fetchall()
    news: list[str] = []
    for event in rows:
        data = json.loads(event["data"])
        if event["kind"] == "worker_finished":
            summary = data.get("message") or "(no final message)"
            if len(summary) > 2000:
                summary = f"{summary[:2000]}\n[cut; full text: hrns workers --full {data['worker']}]"
            news.append(f"Worker {data['worker']} ({data['branch']}) finished: {summary}")
        else:
            news.append(f"Check round {data['round']}: {data['passed']} of {data['total']} passed.")
        db.execute("UPDATE events SET delivered=1 WHERE id=?", (event["id"],))
    return news


def hook_text(
    db: sqlite3.Connection, agent: AgentRow, prd: PrdRow, backend: Backend, now: float | None = None
) -> str | None:
    """What the hook adds now, or None: at most every 5 minutes, sooner on a 10% step, a hold or news."""
    now = clock_now() if now is None else now
    hold = compute_hold(db, backend, now)
    session = store.latest_reading(db, "session", backend.name)
    weekly = store.latest_reading(db, "weekly", backend.name)
    last = session["observed_at"] if session else None
    if session is None and no_session(db, backend):
        last = store.last_success(db, backend.name)  # no session window: any reading says the allowance is known
    stale = last is None or now - last > stale_after()
    key = ":".join(
        [
            str(int(session["percent"] // 10)) if session else "-",
            str(int(weekly["percent"] // 10)) if weekly else "-",
            str(hold_coming(db, hold, backend.name)),
            str(stale),
            hold["reason"] if hold else "",
        ]
    )
    news = news_for(db, agent)
    every = float(os.environ.get("HRNS_HOOK_INTERVAL", 300))
    shown = agent["hook_shown_at"]
    if not (news or shown is None or now - shown >= every or key != agent["hook_key"]):
        return None
    db.execute("UPDATE agents SET hook_shown_at=?, hook_key=? WHERE id=?", (now, key, agent["id"]))
    return "\n".join([limits_line(db, prd, now, hold, backend), *news])
