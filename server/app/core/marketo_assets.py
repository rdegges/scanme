"""The Marketo program and channel cache, and the job that refreshes it.

`marketo_program` and `marketo_channel` hold, per Marketo connection, the programs scanme can
list and the statuses of their channels, so a page view never calls Marketo. They hold program
metadata only, no personal data. Two writers keep them:

- The refresh job on the Marketo worker, every night and on demand from the Company page. It
  reads the folder tree of each MARKETO_PROGRAM_FOLDER_IDS folder to FOLDER_DEPTH levels,
  browses every program, and keeps the programs whose folder is in a tree. Browse has no
  documented folder filter, so scanme filters on its own side. The other programs are counted,
  not stored. A run that has read every page deletes the rows it did not see, then reads the
  channels of the programs it kept. With no folder ids set, it keeps every program.
- A passing Check, which stores the program and the channel it has just read, sfdc fields
  included: Browse sends none, so a refresh never clears them.

A run stops at its page cap, at the sync run's deadline (RUN_DEADLINE_SECONDS), or on any Marketo
error (a call budget, 606, 607, a 5xx, a folder tree past Get Folders' 5000 nodes), and records
why. It keeps its place: the next run resumes there, and nothing is deleted until a run has read
every page. No transaction is open while Marketo answers. With Marketo disabled there is no
client, so nothing is read or written.

Calls: the refresh shares its process's 20-second window (MARKETO_CALLS_PER_20S) with the sync
runs. It waits CALL_SPACING_SECONDS between its requests, so it takes at most 21 requests of any
20 seconds and leaves the rest to sync. If the window or the daily budget refuses a request, the
refresh stops like a sync run and the next run resumes it.

When the cache is stale, a new program is missing from it or a renamed one shows its old name.
The Company page shows when the list was last complete, and Check re-reads its program live.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Literal

from arq import create_pool
from arq.connections import RedisSettings
from sqlalchemy import case, delete, exists, false, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core import marketo, marketo_sync
from app.core.marketo import (
    MAX_ASSET_PAGE,
    ChannelInfo,
    CheckedProgram,
    MarketoClient,
    MarketoError,
    ProgramInfo,
    connection_fingerprint,
)
from app.core.security import now
from app.database import SessionLocal
from app.models import (
    Event,
    MarketoChannel,
    MarketoConnection,
    MarketoProgram,
    MarketoProgramRefresh,
)

logger = logging.getLogger(__name__)

# Levels below each configured folder that a refresh reads (a code constant, not a setting).
FOLDER_DEPTH = 10
# Browse pages one run reads before it stops and leaves the rest to the next run.
PAGES_PER_RUN = 50
# The least time between two of a run's requests (see the module docstring).
CALL_SPACING_SECONDS = 1.0
# The job's timeout, above the run's deadline plus one call; a run's lease outlasts it, so a
# cut-off run never shares the cache.
RUN_TIMEOUT_SECONDS = 30 * 60
_LEASE = timedelta(seconds=RUN_TIMEOUT_SECONDS + 5 * 60)
# "Refresh list" on the Company page: at most one request in this long, held in Redis.
COOLDOWN_SECONDS = 5 * 60
COOLDOWN_KEY = "scanme:marketo:program-refresh"
REFRESH_JOB = "refresh_marketo_programs"
REFRESH_JOB_ID = "marketo:program-refresh"
QUEUE = "arq:marketo"  # MarketoWorkerSettings.queue_name

# Why a run stopped, beyond `marketo-<code>` for a Marketo error.
_STOPS = {
    "page_cap": f"It read {PAGES_PER_RUN * MAX_ASSET_PAGE:,} programs, the most for one run",
    "deadline": (
        f"It ran for {marketo_sync.RUN_DEADLINE_SECONDS // 60} minutes, the most for one run"
    ),
    "folder_not_found": "A folder in MARKETO_PROGRAM_FOLDER_IDS was not found in Marketo",
    "folder_tree": (
        "A folder in MARKETO_PROGRAM_FOLDER_IDS has more than 5,000 folders and programs within "
        f"{FOLDER_DEPTH} levels, or Marketo's answer was not understood; list smaller folders"
    ),
}


# Stops that are part of normal running: not counted as failures.
_PAUSES = frozenset({"page_cap", "deadline", "marketo-call_budget", "marketo-daily_budget"})
# Stops that only an operator can clear (the folder setting): the hourly run does not retry them.
_SETTING_STOPS = frozenset({"folder_tree", "folder_not_found"})


def stop_message(code: str) -> str:
    if code.startswith("marketo-"):
        return str(MarketoError(code.removeprefix("marketo-")))
    return _STOPS.get(code, "unknown")


class _Stopped(Exception):
    def __init__(self, code: str):
        self.code = code


class _LeaseLost(Exception):
    """Another run holds the refresh now: this one writes nothing more."""


class _Pacer:
    """A run's `before_call` hook, in front of the client's own (the call budgets). Before each
    request it stops the run when a request could outlast the deadline, waits until
    CALL_SPACING_SECONDS have passed since the run's last request, then asks the budgets."""

    def __init__(
        self,
        inner: Callable[[], Awaitable[None]] | None,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.inner, self._clock, self._sleep = inner, clock, sleep
        self.deadline = clock() + marketo_sync.RUN_DEADLINE_SECONDS
        self._last: float | None = None

    async def __call__(self) -> None:
        if self._clock() + marketo_sync.CALL_TIMEOUT_SECONDS > self.deadline:
            raise _Stopped("deadline")
        if self._last is not None:
            wait = self._last + CALL_SPACING_SECONDS - self._clock()
            if wait > 0:
                await self._sleep(wait)
        self._last = self._clock()
        if self.inner is not None:
            await self.inner()


@dataclass(frozen=True)
class Refresh:
    outcome: Literal["off", "busy", "idle", "complete", "stopped", "lost"]
    kept: int = 0  # programs this run stored
    outside: int = 0  # programs this run read outside the folders
    stop: str | None = None


@dataclass
class _Run:
    connection_id: uuid.UUID
    token: uuid.UUID
    started_at: datetime
    offset: int
    kept: int = 0
    outside: int = 0


# The pacer's clock and sleep, for tests.
_clock, _sleep = time.monotonic, asyncio.sleep


def _folders_key(folders: tuple[int, ...]) -> str:
    return ",".join(str(folder) for folder in folders)


# --- writes -------------------------------------------------------------------------------- #


def _program_row(
    connection_id: uuid.UUID, p: ProgramInfo, path: str | None, stamp: datetime, *, listed: bool
):
    return {
        "connection_id": connection_id,
        "program_id": p.id,
        "name": p.name,
        "type": p.type,
        "channel": p.channel,
        "status": p.status,
        "folder_id": p.folder_id,
        "folder_path": path,
        "url": p.url,
        "sfdc_id": p.sfdc_id,
        "sfdc_name": p.sfdc_name,
        "updated_at": p.updated_at,
        "fetched_at": stamp,
        "listed_at": stamp if listed else None,
    }


async def _upsert_programs(db: AsyncSession, rows: list[dict], *, from_check: bool) -> None:
    if not rows:
        return
    stmt = insert(MarketoProgram).values(rows)
    new, old = stmt.excluded, MarketoProgram
    columns = {
        c: getattr(new, c)
        for c in ("name", "type", "channel", "status", "folder_id", "url", "updated_at")
    }
    if from_check:
        # Check knows the sfdc link but not the folder path: a path stays while the folder does.
        # It never lists a program: `listed_at` stays as a refresh left it.
        columns |= {
            "sfdc_id": new.sfdc_id,
            "sfdc_name": new.sfdc_name,
            "folder_path": case((old.folder_id == new.folder_id, old.folder_path), else_=None),
        }
    else:
        # Browse sends no sfdc fields: keep the ones a Check stored.
        columns |= {
            "sfdc_id": func.coalesce(new.sfdc_id, old.sfdc_id),
            "sfdc_name": func.coalesce(new.sfdc_name, old.sfdc_name),
            "folder_path": new.folder_path,
            "listed_at": new.listed_at,
        }
    columns["fetched_at"] = new.fetched_at
    await db.execute(
        stmt.on_conflict_do_update(index_elements=["connection_id", "program_id"], set_=columns)
    )


def _statuses(channel: ChannelInfo) -> list[dict]:
    return [
        {"name": s.name, "step": s.step, "success": s.success, "hidden": s.hidden}
        for s in channel.statuses
    ]


async def _upsert_channel(
    db: AsyncSession, connection_id: uuid.UUID, channel: ChannelInfo, stamp: datetime
) -> None:
    stmt = insert(MarketoChannel).values(
        connection_id=connection_id, name=channel.name, statuses=_statuses(channel),
        fetched_at=stamp,
    )
    await db.execute(
        stmt.on_conflict_do_update(
            index_elements=["connection_id", "name"],
            set_={"statuses": stmt.excluded.statuses, "fetched_at": stmt.excluded.fetched_at},
        )
    )


async def store_checked(
    db: AsyncSession, connection_id: uuid.UUID, checked: CheckedProgram | None
) -> None:
    """Store what a passing Check read, in the Check's own transaction."""
    if checked is None or checked.program is None:
        return
    stamp = now()
    row = _program_row(connection_id, checked.program, None, stamp, listed=False)
    await _upsert_programs(db, [row], from_check=True)
    if checked.channel is not None and checked.channel.name == checked.program.channel:
        await _upsert_channel(db, connection_id, checked.channel, stamp)


# --- the refresh run ----------------------------------------------------------------------- #


async def _claim(
    db: AsyncSession, connection_id: uuid.UUID, folders: str, *, start: bool
) -> _Run | Literal["busy", "idle"]:
    """Take the refresh lease and the run in progress, or start one: when `start`, or when the
    folders changed since the last run started (so the hourly run rebuilds the list for new
    folders). "busy": another run holds the lease. "idle": nothing to resume and not `start`,
    or the last run stopped on the folder setting, which only the nightly run and Refresh list
    retry."""
    await db.execute(
        insert(MarketoProgramRefresh)
        .values(connection_id=connection_id, folders=folders)
        .on_conflict_do_nothing(index_elements=["connection_id"])
    )
    state = (
        await db.execute(
            select(MarketoProgramRefresh)
            .where(MarketoProgramRefresh.connection_id == connection_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    stamp = now()
    if state.lease_until is not None and state.lease_until > stamp:
        return "busy"
    if state.folders != folders:
        # What the list holds, and any run in progress, belong to other folders: start again.
        state.run_started_at, state.next_offset, state.run_outside = stamp, 0, 0
        state.folders = folders
    elif not start and state.stop in _SETTING_STOPS:
        return "idle"
    elif state.run_started_at is None:
        if not start:
            return "idle"
        state.run_started_at, state.next_offset, state.run_outside = stamp, 0, 0
    state.lease_token, state.lease_until = uuid.uuid4(), stamp + _LEASE
    return _Run(connection_id, state.lease_token, state.run_started_at, state.next_offset)


async def _hold(db: AsyncSession, run: _Run) -> MarketoProgramRefresh:
    """The state row, locked, while this run still holds the lease."""
    state = (
        await db.execute(
            select(MarketoProgramRefresh)
            .where(
                MarketoProgramRefresh.connection_id == run.connection_id,
                MarketoProgramRefresh.lease_token == run.token,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if state is None:
        raise _LeaseLost()
    return state


async def _folder_paths(
    client: MarketoClient, folders: tuple[int, ...]
) -> dict[tuple[str, int], str | None] | None:
    """Every node of the configured folders' trees, by (type, id), with its path; None when no
    folders are set. A tree past Get Folders' cap comes back `malformed`."""
    if not folders:
        return None
    paths: dict[tuple[str, int], str | None] = {}
    for root in folders:
        try:
            nodes = await client.list_folders(root, FOLDER_DEPTH)
        except MarketoError as exc:
            if exc.code == "malformed":
                raise _Stopped("folder_tree") from None
            raise
        if not any(n.type == "Folder" and n.id == root for n in nodes):
            raise _Stopped("folder_not_found")
        paths |= {(n.type, n.id): n.path for n in nodes}
    return paths


async def _read_programs(client, run: _Run, paths, sessions) -> None:
    """Browse from the run's offset to the last page, storing each page as it comes. A program
    that Browse lists twice in one page is stored and counted once."""
    offset = run.offset
    for _ in range(PAGES_PER_RUN):
        page = await client.browse_programs(offset, MAX_ASSET_PAGE)
        stamp = now()
        unique = {p.id: p for p in page}.values()
        rows = [
            _program_row(
                run.connection_id,
                p,
                None if paths is None else paths[(p.folder_type, p.folder_id)],
                stamp,
                listed=True,
            )
            for p in unique
            if paths is None or (p.folder_type, p.folder_id) in paths
        ]
        outside = len(unique) - len(rows)
        async with sessions() as db, db.begin():
            state = await _hold(db, run)
            await _upsert_programs(db, rows, from_check=False)
            offset += len(page)
            state.next_offset = offset
            state.run_outside += outside
        run.kept, run.outside = run.kept + len(rows), run.outside + outside
        if len(page) < MAX_ASSET_PAGE:
            return
    raise _Stopped("page_cap")


async def _read_channels(client, run: _Run, sessions) -> None:
    """Drop the programs this run did not list (a program only a Check stored included), then
    read each kept program's channel that this run has not read yet (a resumed run reads only
    the rest)."""
    c, p = MarketoChannel, MarketoProgram
    async with sessions() as db, db.begin():
        await _hold(db, run)
        await db.execute(
            delete(p).where(
                p.connection_id == run.connection_id,
                or_(p.listed_at.is_(None), p.listed_at < run.started_at),
            )
        )
        names = set(
            (
                await db.execute(
                    select(p.channel).distinct().where(p.connection_id == run.connection_id)
                )
            ).scalars()
        )
        fresh = set(
            (
                await db.execute(
                    select(c.name).where(
                        c.connection_id == run.connection_id, c.fetched_at >= run.started_at
                    )
                )
            ).scalars()
        )
    for name in sorted(names - fresh):
        try:
            channel = await client.get_channel(name)
        except MarketoError as exc:
            if exc.code not in ("channel_not_found", "unsupported_channel_name"):
                raise
            channel = None
        async with sessions() as db, db.begin():
            await _hold(db, run)
            if channel is not None and channel.name == name:
                await _upsert_channel(db, run.connection_id, channel, now())
            else:
                await db.execute(
                    delete(c).where(c.connection_id == run.connection_id, c.name == name)
                )
    async with sessions() as db, db.begin():
        state = await _hold(db, run)
        await db.execute(
            delete(c).where(c.connection_id == run.connection_id, c.fetched_at < run.started_at)
        )
        state.refreshed_at, state.outside = run.started_at, state.run_outside
        state.run_started_at, state.next_offset, state.run_outside = None, 0, 0
        state.stop, state.stopped_at, state.failures = None, None, 0


async def refresh(
    client: MarketoClient, *, start: bool = True, sessions=SessionLocal
) -> Refresh:
    """One refresh run with `client`: resume the run in progress, or start a full run when
    `start` (the nightly job and "Refresh list"; the hourly job only resumes)."""
    folders = settings.marketo_program_folders
    async with sessions() as db, db.begin():
        connection = await marketo_sync.register_connection(db)
        if connection is None:
            return Refresh("off")
        run = await _claim(db, connection.id, _folders_key(folders), start=start)
    if isinstance(run, str):
        return Refresh(run)
    pacer = _Pacer(client.before_call, clock=_clock, sleep=_sleep)
    client.before_call = pacer
    try:
        paths = await _folder_paths(client, folders)
        await _read_programs(client, run, paths, sessions)
        await _read_channels(client, run, sessions)
        result = Refresh("complete", run.kept, run.outside)
    except _LeaseLost:
        result = Refresh("lost")
    except (_Stopped, MarketoError) as exc:
        code = exc.code if isinstance(exc, _Stopped) else f"marketo-{exc.code}"
        result = Refresh("stopped", run.kept, run.outside, code)
        try:
            async with sessions() as db, db.begin():
                state = await _hold(db, run)
                state.stop, state.stopped_at = code, now()
                if code not in _PAUSES:
                    state.failures += 1
        except _LeaseLost:
            result = Refresh("lost")
    finally:
        client.before_call = pacer.inner
        async with sessions() as db, db.begin():
            await db.execute(
                update(MarketoProgramRefresh)
                .where(
                    MarketoProgramRefresh.connection_id == run.connection_id,
                    MarketoProgramRefresh.lease_token == run.token,
                )
                .values(lease_token=None, lease_until=None)
            )
    return result


async def run_refresh(*, start: bool) -> Refresh:
    """The worker jobs' entry: a client of its own from `get_marketo_client` (so every request
    is under the process's call budgets, and the sync run's call count is not this run's), or
    nothing at all with Marketo disabled: no client, no session, no statement."""
    client = marketo.get_marketo_client()
    if client is None:
        return Refresh("off")
    try:
        result = await refresh(client, start=start)
    finally:
        await client.aclose()
    if result.outcome == "complete":
        logger.info(
            "marketo programs: refresh complete, %d kept, %d outside the folders",
            result.kept, result.outside,
        )
    elif result.outcome == "stopped" and result.stop in _SETTING_STOPS:
        logger.warning(
            "marketo programs: refresh stopped (%s); the hourly run does not retry it",
            result.stop,
        )
    elif result.outcome == "stopped":
        log = logger.info if result.stop in _PAUSES else logger.warning
        log("marketo programs: refresh stopped (%s); the next run resumes", result.stop)
    return result


# --- the Company page ---------------------------------------------------------------------- #


@dataclass(frozen=True)
class Summary:
    programs: int
    folders: tuple[int, ...]
    refreshed_at: datetime | None  # when the last complete run started
    outside: int | None  # programs that run read outside the folders
    running: bool  # a run has started and not yet read every page
    stop: str | None  # why the last run stopped, when it did
    stopped_at: datetime | None
    failures: int
    folders_changed: bool = False  # the setting differs from the folders of the last run
    setting_stop: bool = False  # the last run stopped on the folder setting


async def summary(db: AsyncSession) -> Summary | None:
    """Read-only, for the Company page; None with Marketo disabled."""
    fp = connection_fingerprint(settings)
    if fp is None:
        return None
    empty = Summary(0, settings.marketo_program_folders, None, None, False, None, None, 0)
    connection_id = (
        await db.execute(select(MarketoConnection.id).where(MarketoConnection.connection_fp == fp))
    ).scalar_one_or_none()
    if connection_id is None:
        return empty
    programs = (
        await db.execute(
            select(func.count()).where(MarketoProgram.connection_id == connection_id)
        )
    ).scalar_one()
    state = await db.get(MarketoProgramRefresh, connection_id)
    if state is None:
        return replace(empty, programs=programs)
    return replace(
        empty,
        programs=programs,
        refreshed_at=state.refreshed_at,
        outside=state.outside,
        running=state.run_started_at is not None,
        stop=state.stop,
        stopped_at=state.stopped_at,
        failures=state.failures,
        folders_changed=state.folders != _folders_key(settings.marketo_program_folders),
        setting_stop=state.stop in _SETTING_STOPS,
    )


# --- the event Marketo page's program picker ----------------------------------------------- #

# Matches the picker lists at most; a search narrows the rest.
PICKER_LIMIT = 50
_MAX_PROGRAM_ID = 2**31 - 1  # INTEGER


@dataclass(frozen=True)
class PickerProgram:
    program_id: int
    name: str
    type: str
    channel: str
    linked_to: str | None  # the name of another event that has this program


@dataclass(frozen=True)
class Picker:
    programs: list[PickerProgram]  # newest first, at most PICKER_LIMIT
    more: bool  # more programs match than are listed
    channels: list[str]  # every channel in the list, for the filter
    cached: int  # programs in the list at all
    refreshed_at: datetime | None  # when the last complete refresh started
    folders_changed: bool = False  # the list is for other folders than the setting's
    running: bool = False  # a refresh has started and not read every page


def _like(text: str) -> str:
    return "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _matches(q: str):
    """A name that contains `q` (any case), or the id `q`."""
    p = MarketoProgram
    match = p.name.ilike(_like(q), escape="\\")
    if q.isascii() and q.isdigit() and int(q) <= _MAX_PROGRAM_ID:
        match = or_(match, p.program_id == int(q))
    return match


async def picker(
    db: AsyncSession, event_id: uuid.UUID, *, q: str = "", channel: str = ""
) -> Picker | None:
    """Read-only, for the event Marketo page; None with Marketo disabled. The cached programs
    whose name contains `q` (any case), or whose id is `q`, in `channel` when one is given,
    highest id first: Marketo numbers programs in the order they are created, so that is
    newest first. A program another event already has comes with that event's name."""
    fp = connection_fingerprint(settings)
    if fp is None:
        return None
    connection_id = (
        await db.execute(select(MarketoConnection.id).where(MarketoConnection.connection_fp == fp))
    ).scalar_one_or_none()
    if connection_id is None:
        return Picker([], False, [], 0, None)
    p = MarketoProgram
    linked = (
        select(Event.name)
        .where(Event.marketo_program_id == p.program_id, Event.id != event_id)
        .order_by(Event.created_at)
        .limit(1)
        .scalar_subquery()
    )
    stmt = select(p.program_id, p.name, p.type, p.channel, linked).where(
        p.connection_id == connection_id
    )
    if q:
        stmt = stmt.where(_matches(q))
    if channel:
        stmt = stmt.where(p.channel == channel)
    rows = (
        await db.execute(stmt.order_by(p.program_id.desc()).limit(PICKER_LIMIT + 1))
    ).all()
    channels = (
        await db.execute(
            select(p.channel).distinct().where(p.connection_id == connection_id).order_by(p.channel)
        )
    ).scalars()
    cached = (
        await db.execute(select(func.count()).where(p.connection_id == connection_id))
    ).scalar_one()
    state = await db.get(MarketoProgramRefresh, connection_id)
    return Picker(
        programs=[PickerProgram(*row) for row in rows[:PICKER_LIMIT]],
        more=len(rows) > PICKER_LIMIT,
        channels=list(channels),
        cached=cached,
        refreshed_at=state and state.refreshed_at,
    )


# --- New from Marketo (create an event from a program) ------------------------------------- #


async def _offered(db: AsyncSession) -> tuple[tuple, MarketoProgramRefresh | None] | None:
    """What New from Marketo may offer: the conditions on `marketo_program`, and the refresh
    state; None while the folder setting differs from the list's.

    Only programs a refresh listed, never one that only a Check stored (it can be outside the
    folders). While a run is under way, or stopped before its end, only the programs it has
    listed: the older rows can be from other folders, because a run that starts on new folders
    deletes the old rows only at its end. With no run under way, the last complete run deleted
    every row it did not list, so every listed row is from the current folders."""
    fp = connection_fingerprint(settings)
    connection_id = (
        await db.execute(select(MarketoConnection.id).where(MarketoConnection.connection_fp == fp))
    ).scalar_one_or_none()
    if connection_id is None:
        return (false(),), None
    state = await db.get(MarketoProgramRefresh, connection_id)
    if state is not None and state.folders != _folders_key(settings.marketo_program_folders):
        return None
    p = MarketoProgram
    conditions = (p.connection_id == connection_id, p.listed_at.is_not(None))
    if state is not None and state.run_started_at is not None:
        conditions += (p.listed_at >= state.run_started_at,)
    return conditions, state


async def new_event_programs(db: AsyncSession, *, q: str = "") -> Picker | None:
    """Read-only, for New from Marketo; None with Marketo disabled. The programs it may offer
    (`_offered`) that no event has, archived events included, matching `q` as the picker does,
    newest first."""
    if connection_fingerprint(settings) is None:
        return None
    offered = await _offered(db)
    if offered is None:
        return Picker([], False, [], 0, None, folders_changed=True)
    conditions, state = offered
    p = MarketoProgram
    stmt = select(p.program_id, p.name, p.type, p.channel).where(
        *conditions, ~exists().where(Event.marketo_program_id == p.program_id)
    )
    if q:
        stmt = stmt.where(_matches(q))
    rows = (
        await db.execute(stmt.order_by(p.program_id.desc()).limit(PICKER_LIMIT + 1))
    ).all()
    cached = (await db.execute(select(func.count()).where(*conditions))).scalar_one()
    return Picker(
        programs=[PickerProgram(*row, None) for row in rows[:PICKER_LIMIT]],
        more=len(rows) > PICKER_LIMIT,
        channels=[],
        cached=cached,
        refreshed_at=state and state.refreshed_at,
        running=state is not None and state.run_started_at is not None,
    )


async def new_event_program(db: AsyncSession, program_id: int) -> PickerProgram | None:
    """One program New from Marketo may offer, linked or not; None when it may not."""
    if connection_fingerprint(settings) is None or not 1 <= program_id <= _MAX_PROGRAM_ID:
        return None
    offered = await _offered(db)
    if offered is None:
        return None
    p = MarketoProgram
    row = (
        await db.execute(
            select(p.program_id, p.name, p.type, p.channel).where(
                *offered[0], p.program_id == program_id
            )
        )
    ).first()
    return None if row is None else PickerProgram(*row, None)


# --- the event Marketo page's status lists ------------------------------------------------- #


@dataclass(frozen=True)
class PickerStatus:
    name: str
    step: int | None
    success: bool


async def program_statuses(db: AsyncSession, program_id: int | None) -> list[PickerStatus] | None:
    """Read-only, for the event Marketo page: the cached statuses of the program's channel, in
    Marketo's order, without the ones Marketo marks `hidden: true` (`hidden` absent is visible).
    None when Marketo is disabled, or the cache has no program or no channel for it, for
    example a typed program id: the page then asks for the status as text, and Check decides."""
    fp = connection_fingerprint(settings)
    if fp is None or program_id is None or not 1 <= program_id <= _MAX_PROGRAM_ID:
        return None
    statuses = (
        await db.execute(
            select(MarketoChannel.statuses)
            .join(MarketoConnection, MarketoConnection.id == MarketoChannel.connection_id)
            .join(
                MarketoProgram,
                (MarketoProgram.connection_id == MarketoChannel.connection_id)
                & (MarketoProgram.channel == MarketoChannel.name),
            )
            .where(MarketoConnection.connection_fp == fp, MarketoProgram.program_id == program_id)
        )
    ).scalar_one_or_none()
    if statuses is None:
        return None
    return [
        PickerStatus(s["name"], s.get("step"), s.get("success") is True)
        for s in statuses
        if s.get("hidden") is not True
    ]


async def _redis():
    return await create_pool(RedisSettings.from_dsn(settings.redis_url))


async def request_refresh() -> Literal["off", "queued", "cooldown", "unavailable"]:
    """Queue a refresh on the Marketo worker for "Refresh list", at most once per
    COOLDOWN_SECONDS. A refresh already queued or running is the one that runs."""
    if connection_fingerprint(settings) is None:
        return "off"
    try:
        redis = await _redis()
    except Exception:  # noqa: BLE001 — Redis is down: say so, never a 500
        logger.warning("marketo programs: Redis unavailable; refresh not requested")
        return "unavailable"
    try:
        if not await redis.set(COOLDOWN_KEY, "1", nx=True, ex=COOLDOWN_SECONDS):
            return "cooldown"
        try:
            await redis.enqueue_job(REFRESH_JOB, _job_id=REFRESH_JOB_ID, _queue_name=QUEUE)
        except Exception:  # noqa: BLE001
            await redis.delete(COOLDOWN_KEY)  # nothing was queued: the admin may try again
            raise
        return "queued"
    except Exception:  # noqa: BLE001
        logger.warning("marketo programs: refresh request failed")
        return "unavailable"
    finally:
        await redis.aclose()
