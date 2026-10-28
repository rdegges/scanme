"""Marketo call budgets (MKT-1): a rolling 20-second window per process, and an optional daily
budget that every process shares through `marketo_call_usage`.

Marketo allows 100 calls in any 20 seconds (606) and a daily quota (607), both per instance and
shared with every other integration on it. `MARKETO_CALLS_PER_20S` keeps one process under
the first: every client a process builds shares one window, so Checks that each build a
client still count together. `MARKETO_DAILY_CALL_BUDGET`, when set, is scanme's own cap on the
second; unset, nothing is reserved and 607 is the only stop. A pass means scanme stayed under
its own budgets, not that the instance has calls left: 606 and 607 stay the real signals.

The client asks its `before_call` hook before every request it sends, the token request and
each page of a lookup included, so the budgets count requests, not operations. The hook
refuses with a MarketoError, before the request is recorded or sent.
"""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.marketo import MarketoError
from app.core.security import now
from app.database import SessionLocal

WINDOW_SECONDS = 20
# Adobe: the daily quota "resets at 12:00 AM CST". A fixed UTC-06:00 is that midnight, or an
# hour after it while Central time is on CDT, so a budget day never starts before Marketo's.
BUDGET_TZ = timezone(timedelta(hours=-6))


class Window:
    """The send times of the last requests, and the requests still waiting on their daily
    reservation: those hold a slot, but get their time only once they are about to be sent."""

    def __init__(self) -> None:
        self.sent: deque[float] = deque()
        self.pending = 0


# Shared by every client `get_marketo_client` builds in this process.
PROCESS_WINDOW = Window()


def budget_day(when: datetime) -> date:
    return when.astimezone(BUDGET_TZ).date()


def next_reset(when: datetime) -> datetime:
    """The start of the budget day after `when`'s."""
    return datetime.combine(budget_day(when) + timedelta(days=1), datetime.min.time(), BUDGET_TZ)


async def reserve(db: AsyncSession, budget: int, when: datetime) -> bool:
    """Take one request from `when`'s budget day, atomically: the row lock of the upsert makes
    two reservations of the last unit take one between them. A budget of 0 writes nothing."""
    reserved = await db.execute(
        text(
            "INSERT INTO marketo_call_usage (day, used) "
            "SELECT CAST(:day AS DATE), 1 WHERE CAST(:budget AS INTEGER) > 0 "
            "ON CONFLICT (day) DO UPDATE SET used = marketo_call_usage.used + 1 "
            "WHERE marketo_call_usage.used < CAST(:budget AS INTEGER) RETURNING used"
        ),
        {"day": budget_day(when), "budget": budget},
    )
    return reserved.first() is not None


class CallBudget:
    """A client's `before_call` hook, over its own window or the process's PROCESS_WINDOW. The
    daily reservation commits on its own before the
    request goes out, so no transaction is open while Marketo answers, and a reserved unit
    stays spent."""

    def __init__(
        self,
        per_20s: int,
        daily: int | None,
        *,
        window: Window | None = None,
        sessions=SessionLocal,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.per_20s, self.daily = per_20s, daily
        self._sessions, self._clock = sessions, clock
        self._window = Window() if window is None else window

    async def __call__(self) -> None:
        w = self._window
        while w.sent and w.sent[0] <= self._clock() - WINDOW_SECONDS:
            w.sent.popleft()
        if len(w.sent) + w.pending >= self.per_20s:
            raise MarketoError("call_budget")
        if self.daily is not None:
            # The slot is held while the reservation waits, so a concurrent request sees it.
            w.pending += 1
            try:
                async with self._sessions() as db, db.begin():
                    reserved = await reserve(db, self.daily, now())
            finally:
                w.pending -= 1
            if not reserved:
                raise MarketoError("daily_budget")
        # Timed now, just before the request goes out, never before a wait.
        w.sent.append(self._clock())
