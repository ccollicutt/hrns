"""Shared server types, constants and formatting helpers."""

import asyncio
import re
import sqlite3
from pathlib import Path
from typing import NotRequired, TypedDict

from ..protocol import Message
from ..store import PrdRow

TIME_SENTENCE = re.compile(r"You have \{hours\}.*?Use them to get the work right\.", re.S)
NO_LIMIT = "This work runs for as long as it takes; Hrns paces it across the week. Use the time to get it right."

BRIEFS = Path(__file__).resolve().parents[1] / "briefs"
WAITING = ("waiting", "starting", "queued")
ACTIVE_WORKER = ("starting", "queued", "running", "waiting")
QUEUE_STATE = {"delivered": "delivered", "stopped": "stopped"}
AGENT_OPS = {
    "lead": {"spawn", "workers", "done", "report", "limits", "check-output"},
    "worker": {"report", "limits"},
    "checker": {"checks.ready", "limits"},
}
RESUMES = {
    "no_done": "Your last turn ended without `hrns done`. Continue the work; run `hrns done` when the PRD is met.",
    "usage_hold": "The allowance ran low and Hrns waited {duration} for it to refill. Continue where you left off.",
    "pace_hold": "Hrns paused new work for {duration} to spread the week's allowance. Continue where you left off.",
    "restart": "Hrns restarted and interrupted your last turn. A command that was running did not finish; check its "
    "result before relying on it, then continue.",
    "worker_finished": "Worker {id} on {branch} finished: {summary}. Continue.",
    "error": "Your last turn ended with an error ({kind}). Continue where you left off.",
}
USAGE_HOLDS = ("limit", "session", "weekly")


class Refused(Exception):
    pass


class PrdSettings(TypedDict):
    """The settings a PRD runs with, fixed when it starts (the prds.settings column)."""

    agent: NotRequired[str]
    model: str | None  # None: the agent's own default
    effort: str
    worker_model: str | None
    worker_effort: str
    workers: int
    branch: str
    priority: int
    on_failure: str
    hours: float | None
    rounds: int
    briefs: NotRequired[str | None]


class Seen(TypedDict):
    """What a turn's updates have already recorded."""

    line: str | None
    session: str | None
    skills: int
    model: str | None


def started_at(prd: PrdRow) -> float:
    """When a PRD started running; set for every PRD that is running or has run."""
    started = prd["started_at"]
    if started is None:
        raise TypeError(f"PRD {prd['id']} has not started")
    return started


class Subscriber(TypedDict):
    queue: asyncio.Queue[Message]
    project: str | None
    prd: int | None


class CheckResult(TypedDict):
    name: str
    status: str
    output: str
    commit: str


def row_id(cursor: sqlite3.Cursor) -> int:
    """The id of the row an INSERT just added."""
    if cursor.lastrowid is None:
        raise RuntimeError("no row was inserted")
    return cursor.lastrowid


def cut(text: str, limit: int, marker: str) -> str:
    """Text kept to its first `limit` characters; when cut, it ends with the marker saying how to get the rest."""
    return text if len(text) <= limit else f"{text[:limit]}\n{marker}"


def fit(text: str, width: int) -> str:
    """One line kept to `width` characters, ending with … when cut."""
    return text if len(text) <= width else text[: max(width - 1, 0)] + "…"


def count(number: int) -> str:
    """Token counts: as they are up to 10,000, then 19.2k, 743k, 1.2M."""
    if number < 10_000:
        return str(number)
    if number < 100_000:
        return f"{number / 1000:.1f}k"
    if number < 1_000_000:
        return f"{number / 1000:.0f}k"
    return f"{number / 1_000_000:.1f}M" if number < 100_000_000 else f"{number / 1_000_000:.0f}M"


def table(header: list[str], rows: list[list[str]]) -> str:
    """Aligned columns under an upper-case header, for a terminal."""
    rows = [header, *rows]
    widths = [max(len(str(row[i])) for row in rows) for i in range(len(header))]
    return "\n".join(
        "  ".join(str(cell).ljust(width) for cell, width in zip(row, widths, strict=True)).rstrip() for row in rows
    )


def names(items: list[str], limit: int = 10) -> str:
    """Up to `limit` names, comma-separated, with … when there are more."""
    return ", ".join([*items[:limit], *(["…"] if len(items) > limit else [])])


def minutes(value: float) -> str:
    seconds = int(value)
    if seconds % 60:
        return f"{seconds} seconds"
    return f"{seconds // 60} minute{'s' if seconds != 60 else ''}"


def render(name: str, folder: str | None = None, no_limit: bool = False, **values: object) -> str:
    """A brief: from a bench's variant folder when it has the file, else the shipped one."""
    variant = Path(folder) / name if folder else None
    text = (variant if variant and variant.is_file() else BRIEFS / name).read_text()
    if no_limit:
        text = TIME_SENTENCE.sub(NO_LIMIT, text)
    for key, value in values.items():
        text = text.replace("{" + key + "}", str(value))
    return text
