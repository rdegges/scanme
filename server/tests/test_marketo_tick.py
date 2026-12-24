"""The Marketo tick (spec MKT-4, BDFL M3): every MARKETO_SYNC_INTERVAL_SECONDS the Marketo
worker sweeps and then syncs, one tick at a time on the database under a session-level
advisory lock. arq starts a tick on schedule even while the last one still runs (each
scheduled time is its own job id), so the lock, not arq, keeps two ticks from claiming rows.
"""

import asyncio
import dataclasses
import inspect
import json
import logging
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import arq.worker
import pytest
from sqlalchemy import event as sa_event
from sqlalchemy import text

from app import worker
from app.config import MARKETO_SYNC_INTERVALS, Settings
from app.core import marketo_sync
from app.database import engine
from tests.test_guardrails_worker import DEPLOY_MARKETO_WORKER_ENV
from tests.test_marketo_sync import _lead, _owner, _row, _state
from tests.test_marketo_worker import _assert_synced, _due, _Gate, _queued

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def stub(monkeypatch):
    from app.config import settings
    from app.core.marketo import StubMarketoClient

    monkeypatch.setattr(settings, "marketo_provider", "stub")
    monkeypatch.setattr(settings, "marketo_base_url", "https://mkto.example")
    monkeypatch.setattr(settings, "marketo_client_id", "scanme-tests")
    return StubMarketoClient()


@pytest.fixture
def logs(monkeypatch, caplog):
    # The test session's alembic upgrade (fileConfig) disables loggers that already exist.
    monkeypatch.setattr(worker.logger, "disabled", False)
    monkeypatch.setattr(marketo_sync.logger, "disabled", False)
    caplog.set_level(logging.INFO)
    return caplog


@pytest.fixture
def claims(monkeypatch) -> list[int]:
    """The number of rows each claim returned, in order."""
    seen: list[int] = []
    real = marketo_sync.claim_rows

    async def spy(db, **kwargs):
        rows = await real(db, **kwargs)
        seen.append(len(rows))
        return rows

    monkeypatch.setattr(marketo_sync, "claim_rows", spy)
    return seen


def _tick_job():
    jobs = worker.MarketoWorkerSettings.cron_jobs
    (job,) = [j for j in jobs if j.coroutine is worker.marketo_tick]
    return job


async def _tick(stub) -> int:
    return await worker.marketo_tick({"marketo": stub})


async def _lock_free() -> bool:
    async with engine.connect() as conn:
        key = {"key": marketo_sync.PUSH_LOCK_KEY}
        free = (await conn.execute(text("SELECT pg_try_advisory_lock(:key)"), key)).scalar_one()
        if free:
            await conn.execute(text("SELECT pg_advisory_unlock(:key)"), key)
        await conn.commit()
    return free


async def _lock_holders() -> list[str]:
    """The session state of each backend that holds the push lock."""
    async with engine.connect() as conn:
        return list(
            (
                await conn.execute(
                    text(
                        "SELECT a.state FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid "
                        "WHERE l.locktype = 'advisory' AND l.granted "
                        "AND l.database = (SELECT oid FROM pg_database "
                        "WHERE datname = current_database()) "
                        "AND (l.classid::bigint << 32 | l.objid::bigint) = :key"
                    ),
                    {"key": marketo_sync.PUSH_LOCK_KEY},
                )
            ).scalars()
        )


# The suite's engine is a NullPool (app.database, ENVIRONMENT=test): every connection closes on
# check-in, and closing a session ends its advisory locks, so on it a tick that never unlocked
# would still look released. Production uses a QueuePool, where the tick's connection goes back
# to the pool still open and only the unlock in `push_lock` frees the lock. The lock tests run
# the tick's lock connection on a pool of one, the production shape.
@pytest.fixture
async def pooled(monkeypatch):
    from sqlalchemy.ext.asyncio import create_async_engine

    from app.config import settings

    pool = create_async_engine(
        settings.sqlalchemy_url,
        pool_size=1,
        max_overflow=0,
        pool_pre_ping=True,
        connect_args={"statement_cache_size": 0},
    )
    monkeypatch.setattr(marketo_sync, "engine", pool)
    try:
        yield pool
    finally:
        await pool.dispose()


async def _pooled_pid(pool) -> int:
    async with pool.connect() as conn:
        return (await conn.execute(text("SELECT pg_backend_pid()"))).scalar_one()


# --- the setting and the schedule -------------------------------------------------------- #


def test_the_interval_is_one_of_the_divisors_of_a_minute():
    assert Settings.model_fields["marketo_sync_interval_seconds"].default == 10
    for interval in MARKETO_SYNC_INTERVALS:
        assert 60 % interval == 0
        configured = Settings(marketo_sync_interval_seconds=interval, _env_file=None)
        assert configured.marketo_sync_interval_seconds
    for interval in (0, 1, 7, 45, 90, 120):
        with pytest.raises(ValueError, match="MARKETO_SYNC_INTERVAL_SECONDS must be one of"):
            Settings(marketo_sync_interval_seconds=interval, _env_file=None)


_PRINT_TICK = """
import json
from app.worker import MarketoWorkerSettings

(job,) = [j for j in MarketoWorkerSettings.cron_jobs if j.coroutine.__name__ == "marketo_tick"]
print(json.dumps({"second": sorted(job.second), "minute": job.minute, "timeout": job.timeout_s}))
"""


def _registered_tick(tmp_path, interval: str | None) -> subprocess.CompletedProcess:
    """The tick's cron as a fresh Marketo worker process registers it under its deployed env,
    with MARKETO_SYNC_INTERVAL_SECONDS set to `interval`, or unset."""
    env = dict(DEPLOY_MARKETO_WORKER_ENV)
    del env["MARKETO_SYNC_INTERVAL_SECONDS"]
    if interval is not None:
        env["MARKETO_SYNC_INTERVAL_SECONDS"] = interval
    return subprocess.run(
        [sys.executable, "-c", _PRINT_TICK],
        cwd=tmp_path,
        env={"PATH": os.environ.get("PATH", ""), "PYTHONPATH": str(ROOT), **env},
        capture_output=True,
        text=True,
        timeout=120,
    )


def _second_set(result: subprocess.CompletedProcess) -> set[int]:
    assert result.returncode == 0, result.stderr
    job = json.loads(result.stdout)
    assert (job["minute"], job["timeout"]) == (None, worker.MARKETO_SYNC_TIMEOUT_SECONDS)
    return set(job["second"])


def test_the_shipped_default_ticks_every_ten_seconds(tmp_path):
    assert DEPLOY_MARKETO_WORKER_ENV["MARKETO_SYNC_INTERVAL_SECONDS"] == "10"
    assert _second_set(_registered_tick(tmp_path, None)) == {0, 10, 20, 30, 40, 50}
    assert _second_set(_registered_tick(tmp_path, "10")) == {0, 10, 20, 30, 40, 50}


def test_a_worker_with_another_interval_refuses_to_start(tmp_path):
    result = _registered_tick(tmp_path, "7")
    assert result.returncode != 0
    assert "MARKETO_SYNC_INTERVAL_SECONDS must be one of [5, 10, 15, 20, 30, 60]" in result.stderr


def _ticks(job, start: datetime, until: datetime) -> list[datetime]:
    """When arq starts the job, on a fake clock: the worker computes the first run from its
    start and each next run from the last one (arq.worker.Worker.run_cron)."""
    job = dataclasses.replace(job, next_run=None)
    job.calculate_next(start)
    runs = []
    while job.next_run < until:
        runs.append(job.next_run)
        job.calculate_next(job.next_run)
    return runs


@pytest.mark.parametrize("interval", MARKETO_SYNC_INTERVALS)
async def test_a_new_eligible_lead_syncs_within_one_interval(stub, tmp_path, interval):
    """At each allowed interval, on a fake clock: whenever a lead becomes eligible, the next
    tick comes within one interval, and that one tick sweeps it and pushes it."""
    job = _tick_job()
    job = dataclasses.replace(job, second=_second_set(_registered_tick(tmp_path, str(interval))))
    start = datetime(2026, 10, 27, 9, 59, 41, 700_000, tzinfo=UTC)  # the worker starts
    runs = _ticks(job, start, start + timedelta(minutes=3))
    assert len(runs) == 3 * 60 // interval
    assert {b - a for a, b in zip(runs, runs[1:], strict=False)} == {timedelta(seconds=interval)}
    step = timedelta(milliseconds=250)
    eligible = runs[0]
    while eligible < runs[-1]:
        next_tick = min(run for run in runs if run >= eligible)
        assert next_tick - eligible <= timedelta(seconds=interval)
        eligible += step

    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint)
    new_lead = await _lead((await _row(lead_id)).event_id, owner, email="sam.reed@example.com")
    assert await _row(new_lead) is None  # not swept yet
    # The tick that comes next.
    assert await _tick(stub) == 2
    _assert_synced(await _row(new_lead))
    _assert_synced(await _row(lead_id))


# --- one tick at a time ------------------------------------------------------------------ #


async def test_two_concurrent_ticks_exactly_one_claims_rows(stub, claims):
    owner = await _owner()
    event_id, first = await _queued(owner, stub.fingerprint)
    second = await _lead(event_id, owner, email="sam.reed@example.com")
    gate = _Gate(stub, "lookup")
    ticks = [asyncio.create_task(_tick(stub)) for _ in range(2)]
    try:
        await gate.wait_entered()
        # The other tick found the lock held and returned without a sweep or a claim, while
        # the first one is still inside its Marketo call.
        done, _ = await asyncio.wait(ticks, timeout=20, return_when=asyncio.FIRST_COMPLETED)
        (loser,) = done
        assert loser.result() == 0
        assert claims == [2]
        # One lock, on one connection held outside a transaction for the whole run.
        assert await _lock_holders() == ["idle"]
    finally:
        gate.release.set()
    (winner,) = [tick for tick in ticks if tick is not loser]
    assert await asyncio.wait_for(winner, timeout=20) == 2
    assert claims == [2]
    for lead_id in (first, second):
        _assert_synced(await _row(lead_id))
    assert stub.calls.count("lookup") == 1
    # Then the lock is free again: the next tick takes it, and finds nothing to claim.
    assert await _lock_holders() == []
    assert await _tick(stub) == 0
    assert claims == [2, 0]


async def test_a_tick_while_another_runs_never_touches_the_rows(stub, claims):
    """The tick that loses runs no sweep either: a lead captured meanwhile waits for the next
    tick that holds the lock."""
    owner = await _owner()
    event_id, _ = await _queued(owner, stub.fingerprint)
    gate = _Gate(stub, "lookup")
    running = asyncio.create_task(_tick(stub))
    try:
        await gate.wait_entered()
        later = await _lead(event_id, owner, email="sam.reed@example.com")
        assert await asyncio.wait_for(_tick(stub), timeout=20) == 0
        assert await _row(later) is None and claims == [1]
    finally:
        gate.release.set()
    assert await asyncio.wait_for(running, timeout=20) == 1
    assert await _tick(stub) == 1
    _assert_synced(await _row(later))


# --- the lock is released ---------------------------------------------------------------- #


async def test_the_lock_is_released_after_an_exception(stub, pooled):
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint)
    real = stub.lookup

    async def broken(*args):
        raise RuntimeError("a bug in the run")

    stub.lookup = broken
    with pytest.raises(RuntimeError):
        await _tick(stub)
    # Back in the pool, still open: the unlock, not a close, freed the lock.
    assert pooled.pool.checkedin() == 1
    assert await _lock_holders() == [] and await _lock_free()
    stub.lookup = real
    await _due(lead_id)
    assert await _tick(stub) == 1
    _assert_synced(await _row(lead_id))


async def test_the_lock_is_released_when_the_tick_is_cancelled(stub, pooled):
    """arq's job timeout and a shutdown both cancel the tick."""
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint)
    gate = _Gate(stub, "lookup")
    tick = asyncio.create_task(_tick(stub))
    await gate.wait_entered()
    assert await _lock_holders() == ["idle"]
    tick.cancel()
    with pytest.raises(asyncio.CancelledError):
        await tick
    assert await _lock_holders() == [] and await _lock_free()
    # In a Marketo request when cancelled: it stays claimed, for the stale-claim resume.
    assert await _state(lead_id) == ("running", None)


async def test_a_failed_unlock_drops_the_connection(stub, logs, pooled):
    """The pool must never hand a connection that may still hold the lock to its next user:
    closing the connection ends the session, and the lock with it."""
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint)
    invalidated = []

    def fail_unlock(conn, cursor, statement, parameters, context, executemany):
        if "pg_advisory_unlock" in statement:
            raise RuntimeError("unlock lost pat.lane@example.com")

    def on_invalidate(dbapi_connection, record, exception):
        invalidated.append(exception)

    sa_event.listen(pooled.sync_engine, "before_cursor_execute", fail_unlock)
    sa_event.listen(pooled.sync_engine.pool, "invalidate", on_invalidate)
    try:
        assert await _tick(stub) == 1
    finally:
        sa_event.remove(pooled.sync_engine, "before_cursor_execute", fail_unlock)
        sa_event.remove(pooled.sync_engine.pool, "invalidate", on_invalidate)
    # On the pool, only dropping the connection ends the session that may hold the lock.
    assert await _lock_holders() == [] and await _lock_free()
    assert len(invalidated) == 1
    _assert_synced(await _row(lead_id))
    assert "push lock not released (RuntimeError); dropping its connection" in logs.text
    assert "pat.lane" not in logs.text


async def test_a_tick_checks_its_connection_in_without_the_lock(stub, pooled):
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint)
    assert await _tick(stub) == 1
    _assert_synced(await _row(lead_id))
    assert pooled.pool.checkedin() == 1
    assert await _lock_holders() == [] and await _lock_free()
    pid = await _pooled_pid(pooled)
    # The next tick reuses that connection, takes the lock again, and frees it again.
    assert await _tick(stub) == 0
    assert await _pooled_pid(pooled) == pid
    assert await _lock_holders() == []


async def test_a_tick_that_finds_the_lock_held_elsewhere_keeps_no_share_of_it(
    stub, pooled, claims
):
    """pg_try_advisory_lock is reentrant per session: a share left on the loser's pooled
    connection would let a later tick on that connection run beside the real holder."""
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint)
    key = {"key": marketo_sync.PUSH_LOCK_KEY}
    async with engine.connect() as other:
        assert (await other.execute(text("SELECT pg_try_advisory_lock(:key)"), key)).scalar_one()
        await other.commit()
        assert await _tick(stub) == 0
        assert claims == [] and stub.calls == []
        assert len(await _lock_holders()) == 1  # `other` only
        await other.execute(text("SELECT pg_advisory_unlock(:key)"), key)
        await other.commit()
    assert await _lock_holders() == []
    assert await _tick(stub) == 1
    _assert_synced(await _row(lead_id))


async def test_a_tick_cancelled_again_during_its_unlock_leaves_no_lock_behind(stub, pooled):
    """A second cancel can land while the `finally` awaits the unlock (arq's shutdown cancels
    every running job; a timeout cancel can follow). Once the tick has ended, no session holds
    the push lock, so another worker or connection can take it."""
    owner = await _owner()
    await _queued(owner, stub.fingerprint)
    gate = _Gate(stub, "lookup")
    tick = asyncio.create_task(_tick(stub))
    await gate.wait_entered()
    cancels = 0
    for _ in range(10_000):
        if tick.done():
            break
        tick.cancel()
        cancels += 1
        await asyncio.sleep(0)
    assert cancels > 1  # a cancel landed after the first one, inside the `finally`
    with pytest.raises(asyncio.CancelledError):
        await tick
    await asyncio.sleep(0.2)  # let any close the pool scheduled finish
    assert await _lock_holders() == []


# --- a sweep that fails still lets the sync run ------------------------------------------ #


@pytest.mark.parametrize("failure", ["error", "timeout"])
async def test_a_failed_sweep_still_sends_the_queued_rows(stub, monkeypatch, logs, failure):
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint)

    async def broken(backstop):
        if failure == "error":
            raise RuntimeError("duplicate key pat.lane@example.com")
        await asyncio.sleep(30)

    monkeypatch.setattr(worker, "MARKETO_SWEEP_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(worker, "_sweep_marketo", broken)
    assert await _tick(stub) == 1
    _assert_synced(await _row(lead_id))
    name = "RuntimeError" if failure == "error" else "TimeoutError"
    assert f"marketo sweep failed ({name}); the sync runs" in logs.text
    assert "pat.lane" not in logs.text
    assert await _lock_free()


# --- quiet idle ticks -------------------------------------------------------------------- #


async def test_an_idle_tick_makes_no_marketo_call_and_logs_nothing(stub, logs):
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint)
    assert await _tick(stub) == 1  # the control: a tick with work says so
    assert "marketo sync: 1 row(s) claimed, 1 synced" in logs.text
    calls = list(stub.calls)
    logs.clear()
    for _ in range(3):
        assert await _tick(stub) == 0
    assert stub.calls == calls
    assert [r.getMessage() for r in logs.records if r.levelno >= logging.INFO] == []
    _assert_synced(await _row(lead_id))


class _Lines(logging.Handler):
    def __init__(self):
        super().__init__()
        self.lines: list[str] = []

    def emit(self, record):
        self.lines.append(record.getMessage())


async def test_the_marketo_worker_drops_arqs_lines_for_the_tick_only(monkeypatch):
    """arq logs a start and a finish line at INFO for every job, so a tick every 10 s would
    write two lines every 10 s. The Marketo worker drops those two for the tick; a failure,
    and every other job's lines, still log."""
    arq_logger = logging.getLogger("arq.worker")
    monkeypatch.setattr(arq_logger, "filters", [])
    lines = _Lines()
    arq_logger.addHandler(lines)
    monkeypatch.setattr(arq_logger, "disabled", False)
    monkeypatch.setattr(arq_logger, "level", logging.INFO)
    ctx: dict = {}
    try:
        await worker.MarketoWorkerSettings.on_startup(ctx)
        await worker.MarketoWorkerSettings.on_startup(ctx)  # idempotent
        assert len(arq_logger.filters) == 1
        tick = _tick_job()
        # arq's own lines, verbatim (arq.worker.Worker.run_job; ref is the cron's name).
        arq_logger.info("%6.2fs → %s(%s)%s", 0.01, tick.name, "", "")
        arq_logger.info("%6.2fs ← %s ● %s", 0.02, tick.name, "0")
        arq_logger.exception("%6.2fs ! %s failed, %s: %s", 0.03, tick.name, "RuntimeError", "x")
        arq_logger.info("%6.2fs → %s(%s)%s", 0.01, "cron:sweep_marketo_backstop", "", "")
        arq_logger.info("Starting worker for %d functions: %s", 2, "cron:marketo_tick, ...")
    finally:
        arq_logger.removeHandler(lines)
        await worker.MarketoWorkerSettings.on_shutdown(ctx)
    assert lines.lines == [
        "  0.03s ! cron:marketo_tick failed, RuntimeError: x",
        "  0.01s → cron:sweep_marketo_backstop()",
        "Starting worker for 2 functions: cron:marketo_tick, ...",
    ]


def test_arqs_job_lines_are_the_ones_the_filter_drops():
    """Pins the arq version in uv.lock: a cron job's log ref is its name, and the start and
    finish lines carry it as their second argument."""
    tick = _tick_job()
    assert tick.name == "cron:marketo_tick" and tick.unique
    source = inspect.getsource(arq.worker.Worker.run_job)
    assert "ref = function_name" in source
    assert "logger.info('%6.2fs → %s(%s)%s', (start_ms - enqueue_time_ms) / 1000, ref," in source
    assert "logger.info('%6.2fs ← %s ● %s', (finished_ms - start_ms) / 1000, ref," in source


@pytest.mark.parametrize(
    "msg", ["%6.2fs ↻ %s cancelled, will be run again", "%6.2fs ⊘ %s aborted"]
)
def test_the_filter_keeps_the_ticks_cancel_and_abort_lines(msg):
    """Only the start and finish lines are dropped: a cancelled or aborted tick still logs."""
    source = inspect.getsource(arq.worker.Worker.run_job)
    assert f"logger.info('{msg}', t, ref)" in source  # arq's own string, verbatim
    record = logging.LogRecord(
        "arq.worker", logging.INFO, __file__, 0, msg, (0.5, "cron:marketo_tick"), None
    )
    assert worker._QuietTicks().filter(record)
