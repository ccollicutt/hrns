"""The server's time. HRNS_CLOCK="T0,SPEED" runs it SPEED times faster from the Unix time T0, for tests."""

import os
import re
import time
from datetime import UTC, datetime


def _setting() -> tuple[float, float] | None:
    value = os.environ.get("HRNS_CLOCK")
    if not value:
        return None
    start, speed = value.split(",")
    return float(start), float(speed)


SETTING = _setting()


def now() -> float:
    if SETTING is None:
        return time.time()
    start, speed = SETTING
    return start + (time.time() - start) * speed


def real(seconds: float) -> float:
    """How long a wait of this many clock seconds takes in real time."""
    return seconds / SETTING[1] if SETTING else seconds


def parse_time(value: object) -> float | None:
    """An ISO-8601 time or a Unix time (seconds or milliseconds) as a Unix time."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return float(value) / (1000 if value > 1e11 else 1)
    text = str(value).strip()
    if re.fullmatch(r"\d+(\.\d+)?", text):
        return parse_time(float(text))
    parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.timestamp()


def utc_clock(stamp: float | None, seconds: bool = False) -> str:
    """03:30 UTC, or with the day when it is more than 20 hours away: Thu 17 Dec 03:30 UTC."""
    if stamp is None:
        return "unknown"
    clock = "%H:%M:%S" if seconds else "%H:%M"
    if abs(stamp - now()) > 20 * 3600:
        clock = "%a %d %b " + clock
    return time.strftime(clock, time.gmtime(stamp)) + " UTC"
