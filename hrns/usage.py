"""Recording each account's session and weekly use, read through its backend."""

import json
import os
import sqlite3

from . import clock
from .backends import Backend, Reading, UsageError


def interval() -> float:
    return float(os.environ.get("HRNS_USAGE_INTERVAL", 120))


def stale_after() -> float:
    return float(os.environ.get("HRNS_STALE_SECONDS", 900))


def record(db: sqlite3.Connection, backend: Backend) -> list[Reading]:
    """Take a reading and record it. Raises the UsageError (or SigninError) that stopped it, once it is recorded."""
    now = clock.now()
    try:
        readings = backend.allowance()
    except UsageError as error:
        db.execute(
            "INSERT INTO usage(window,observed_at,error,backend) VALUES(NULL,?,?,?)", (now, str(error), backend.name)
        )
        raise
    now = clock.now()
    for reading in readings:
        db.execute(
            "INSERT INTO usage(window,percent,resets_at,observed_at,backend,detail,reached) VALUES(?,?,?,?,?,?,?)",
            (
                reading.window,
                reading.percent,
                reading.resets_at,
                now,
                backend.name,
                json.dumps(reading.detail) if reading.detail is not None else None,
                reading.reached,
            ),
        )
    return readings
