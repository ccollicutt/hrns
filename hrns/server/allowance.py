"""Account usage polling, pacing and holds."""

from __future__ import annotations

import asyncio
import sys
from contextlib import closing
from pathlib import Path
from typing import TYPE_CHECKING

from .. import clock, pacing, store, usage
from .. import config as configm
from ..backends import Backend, Reading, UsageError
from ..clock import utc_clock
from ..limits import (
    Hold,
    compute_hold,
)

if TYPE_CHECKING:
    from .daemon import Server


def _read_sync(home: Path, backend: Backend) -> list[Reading]:
    """Take and record a reading. Raises UsageError (SigninError for refused credentials) after recording it."""
    with closing(store.connect(home / "hrns.db")) as db:
        return usage.record(db, backend)


class Allowance:
    def __init__(self, server: Server) -> None:
        self.server = server
        self._last_read: dict[str, float] = {}  # per agent's account: readings, holds and pace are each its own
        self.hold: dict[str, Hold | None] = {}
        self.idle_noticed: dict[str, float | None] = {}

    async def read_usage(self, backend: Backend) -> list[Reading] | UsageError:
        """Take and record a reading now. Returns it, or the error that stopped it (recorded too)."""
        self._last_read[backend.name] = clock.now()
        try:
            return await asyncio.to_thread(_read_sync, self.server.home, backend)
        except UsageError as error:
            return error
        finally:
            self.pace(backend)
            self.server.poke()

    def read_is_due(self, backend: Backend) -> bool:
        return clock.now() - self._last_read.get(backend.name, 0.0) > usage.interval()

    def read_waits(self, now: float) -> list[float]:
        interval = usage.interval()
        return [self._last_read.get(backend.name, 0.0) + interval - now for backend in self.server.metered()]

    async def read_due(self) -> None:
        """Read every metered account in use whose last reading is older than the interval."""
        for backend in self.server.metered():
            if self.read_is_due(backend):
                await self.read_usage(backend)

    def pace(self, backend: Backend) -> None:
        """At each reading: set how many agents may run, record a change, and say when allowance would go unused."""
        now = clock.now()
        name = backend.name
        settings, max_agents = configm.pacing(name), configm.account()["max_agents"]
        last = pacing.latest(self.server.db, name)
        current = last["allowed"] if last else max_agents
        weekly, session = (
            store.latest_reading(self.server.db, "weekly", name),
            store.latest_reading(self.server.db, "session", name),
        )
        if not settings["enabled"]:
            allowed, reason, aim, lead = max_agents, "pacing off", None, None
        elif weekly is None or not weekly["resets_at"] or now - weekly["observed_at"] > usage.stale_after():
            return
        else:
            allowed, reason, aim, lead = pacing.decide(
                weekly["percent"],
                weekly["resets_at"],
                session["percent"] if session else None,
                now,
                current,
                last["at"] if last else None,
                max_agents,
                settings["target"],
                settings["session_reserve"],
                pacing.session_cost(self.server.db, name),
            )
        if last is None or allowed != last["allowed"] or (reason != last["reason"] and allowed == 0):
            self.server.db.execute(
                """INSERT INTO hrns_pacing(at,allowed,weekly,session,target_now,lead,reason,backend)
                VALUES(?,?,?,?,?,?,?,?)""",
                (
                    now,
                    allowed,
                    weekly["percent"] if weekly else None,
                    session["percent"] if session else None,
                    aim,
                    lead,
                    reason,
                    name,
                ),
            )
            self.server.emit(
                "pace",
                self.server.named(
                    backend,
                    f"{allowed} of {max_agents} agents allowed: {reason}"
                    + (
                        f" (weekly {weekly['percent']:.0f}%, target now {aim:.0f}%)"
                        if aim is not None and weekly is not None  # aim is set only from a weekly reading
                        else ""
                    ),
                ),
            )
        self.idle_notice(now, backend)

    def idle_notice(self, now: float, backend: Backend) -> None:
        """One notice when no work is waiting with more than a session's worth of the week left, again after 24 h."""
        pace = pacing.state(self.server.db, now, backend.name)
        busy = self.server.one("""SELECT 1 FROM prds d JOIN projects p ON p.id=d.project
            WHERE p.removed=0 AND p.paused=0 AND d.state IN ('queued','running')""")
        left = pace["target"] - pace["weekly"] if pace else 0
        noticed = self.idle_noticed.get(backend.name)
        if busy or pace is None or left <= (pace["cost"] or pacing.UNKNOWN_COST):
            self.idle_noticed[backend.name] = None
            return
        if noticed is None or now - noticed >= 86400:
            self.idle_noticed[backend.name] = now
            self.server.notify(
                f"idle:{backend.name}:{now}",
                self.server.named(backend, f"Queue empty with {left:.0f}% of the week left at current pace"),
            )

    async def poll_usage(self) -> None:
        while True:
            waits = self.read_waits(clock.now())
            if not waits or min(waits) > 0:
                await asyncio.sleep(min(clock.real(min(waits)), 5.0) if waits else 5.0)  # a new project's agent: soon
                continue
            try:
                await self.read_due()
            except Exception as error:  # keep reading; record what went wrong
                print(f"hrnsd: usage reading error: {error!r}", file=sys.stderr, flush=True)
                import traceback

                traceback.print_exc()
                await asyncio.sleep(1)

    def update_holds(self) -> dict[str, Hold | None]:
        """Each account's hold now, by agent name."""
        return {backend.name: self.update_hold(backend) for backend in self.server.in_use()}

    def update_hold(self, backend: Backend) -> Hold | None:
        now = clock.now()
        started = now
        name = backend.name
        signin = self.server.one("SELECT * FROM account_holds WHERE kind='signin' AND backend=?", (name,))
        if signin and signin["signature"] != backend.credentials_signature():
            self.server.db.execute("DELETE FROM account_holds WHERE kind='signin' AND backend=?", (name,))
        hold = compute_hold(self.server.db, backend, now)
        previous = self.hold.get(name)
        open_row = self.server.one("SELECT * FROM holds WHERE ended_at IS NULL AND backend=?", (name,))
        if open_row and (hold is None or hold["reason"] != open_row["reason"]):
            self.server.db.execute("UPDATE holds SET ended_at=? WHERE id=?", (now, open_row["id"]))
            self.server.emit("hold_ended", self.server.named(backend, f"hold ended: {open_row['reason']}"))
            open_row = None
        if hold and open_row is None:
            started = min(now, hold.get("since") or now)  # an exit's hold began when that turn ended
            self.server.db.execute(
                "INSERT INTO holds(reason,detail,started_at,expected_end,backend) VALUES(?,?,?,?,?)",
                (hold["reason"], hold["text"], started, hold["until"], name),
            )
            until = f" until {utc_clock(hold['until'])}" if hold["until"] else ""
            self.server.emit("hold_started", self.server.named(backend, hold["text"] + until))
        elif hold and open_row:
            self.server.db.execute(
                "UPDATE holds SET detail=?, expected_end=? WHERE id=?", (hold["text"], hold["until"], open_row["id"])
            )
        mine = [prd for prd in self.server.running_prds() if self.server.backend_for(prd).name == name]
        if hold and not previous:
            for prd in mine:
                if prd["work_since"]:
                    stop = max(prd["work_since"], started)
                    self.server.set_prd(prd["id"], worked=prd["worked"] + stop - prd["work_since"], work_since=None)
        elif previous and not hold:
            for prd in mine:
                if not prd["work_since"]:
                    self.server.set_prd(prd["id"], work_since=now)
        if hold and hold["reason"] == "signin":
            row = self.server.one("SELECT * FROM account_holds WHERE kind='signin' AND backend=?", (name,))
            account = "" if len(self.server.in_use()) == 1 else f" {name}"
            self.server.notify(
                f"signin:{name}:{row['observed_at']}",
                f"Hrns is holding{account}: {row['evidence']}. {backend.login_hint}",
            )
        if hold and hold["reason"] == "weekly":
            self.server.notify(
                f"weekly:{name}:{hold['until']}",
                self.server.named(backend, f"Hrns is holding at the weekly cap: {hold['text']}"),
            )
        self.hold[name] = hold
        return hold

    async def maybe_read_at_reset(self) -> None:
        """Read again as soon as a window that holds work has reset."""
        for backend in self.server.metered():
            for window, cap in zip(("session", "weekly"), pacing.caps(backend.name), strict=True):
                reading = store.latest_reading(self.server.db, window, backend.name)
                if (
                    reading
                    and reading["percent"] >= cap
                    and reading["resets_at"]
                    and reading["resets_at"] <= clock.now()
                    and self._last_read.get(backend.name, 0.0) < reading["resets_at"]
                ):
                    await self.read_usage(backend)
                    break
