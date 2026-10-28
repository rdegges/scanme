"""The two arq workers: `WorkerSettings` (extraction, enrichment, storage) and
`MarketoWorkerSettings` (the Marketo crons and client, its own queue and Render service), and
the Marketo worker's wait for the database migrations at startup (BDFL M2).
"""

import asyncio
import logging
from contextlib import asynccontextmanager

import pytest
from alembic.script import ScriptDirectory
from arq.worker import create_worker
from sqlalchemy import event as sa_event
from sqlalchemy import text

from app import worker
from app.config import settings
from app.core.marketo import StubMarketoClient
from app.database import SessionLocal, engine

MARKETO_CRONS = {
    "marketo_tick",
    "sweep_marketo_backstop",
    "refresh_marketo_programs",
    "resume_marketo_programs",
}

_SCRIPT = ScriptDirectory(str(worker._MIGRATIONS))
HEAD = _SCRIPT.get_current_head()
ANCESTOR = _SCRIPT.get_revision(HEAD).down_revision


def _crons(cls) -> set[str]:
    return {job.coroutine.__name__ for job in cls.cron_jobs}


async def _count_connections() -> int:
    async with SessionLocal() as db:
        return (await db.execute(text("SELECT count(*) FROM marketo_connection"))).scalar_one()


@asynccontextmanager
async def _database_at(*revisions: str):
    """The suite's database reports `revisions`; it is back at head afterwards, whatever the
    test did."""
    await _set_revisions(*revisions)
    try:
        yield
    finally:
        await _set_revisions(HEAD)


async def _set_revisions(*revisions: str) -> None:
    async with SessionLocal() as db, db.begin():
        await db.execute(text("DELETE FROM alembic_version"))
        for revision in revisions:
            await db.execute(text("INSERT INTO alembic_version VALUES (:r)"), {"r": revision})


@pytest.fixture
def fast_poll(monkeypatch):
    monkeypatch.setattr(worker, "MIGRATION_POLL_SECONDS", 0.05)
    # The test session's alembic upgrade (fileConfig) disables loggers that already exist; the
    # wait's log lines are part of what these tests check.
    monkeypatch.setattr(worker.logger, "disabled", False)


@pytest.fixture
def marketo_stub(monkeypatch):
    monkeypatch.delenv("RENDER", raising=False)
    monkeypatch.setattr(settings, "marketo_provider", "stub")
    monkeypatch.setattr(settings, "marketo_base_url", "https://mkto.example")


async def _still_waiting(task: asyncio.Task, polls: int = 6) -> None:
    await asyncio.sleep(worker.MIGRATION_POLL_SECONDS * polls)
    assert not task.done()


# --- each settings class has exactly its own crons ------------------------------------------- #


def test_each_worker_has_exactly_its_own_crons():
    assert _crons(worker.MarketoWorkerSettings) == MARKETO_CRONS
    assert _crons(worker.WorkerSettings) == {
        "sweep_stuck_jobs",
        "sweep_capture_images",
        "sweep_browser_credentials",
        "sweep_storage_measurements",
        "sweep_admin_activity",
        "enrich_leads",
        # The Marketo health alert watches the Marketo worker, so it runs here (BDFL M7).
        "alert_marketo_health",
    }
    assert not _crons(worker.WorkerSettings) & MARKETO_CRONS
    # The only job queued from outside: the Company page's "Refresh list".
    assert [f.name for f in worker.MarketoWorkerSettings.functions] == [
        "refresh_marketo_programs"
    ]
    # The tick's sweep keeps the limit the per-minute sweep cron had.
    assert worker.MARKETO_SWEEP_TIMEOUT_SECONDS == 120


def test_the_marketo_worker_has_its_own_queue_and_keeps_no_results():
    marketo = create_worker(worker.MarketoWorkerSettings)
    main = create_worker(worker.WorkerSettings)
    assert marketo.queue_name == "arq:marketo" != main.queue_name
    assert marketo.health_check_key != main.health_check_key
    assert marketo.keep_result_s == 0


async def test_the_extraction_worker_holds_no_marketo_client(marketo_stub):
    ctx: dict = {}
    await worker.WorkerSettings.on_startup(ctx)
    assert "marketo" not in ctx and await _count_connections() == 0
    assert not hasattr(worker.WorkerSettings, "on_shutdown")


async def test_the_marketo_worker_holds_the_client(marketo_stub):
    ctx: dict = {}
    await worker.MarketoWorkerSettings.on_startup(ctx)
    try:
        assert isinstance(ctx["marketo"], StubMarketoClient)
        assert await _count_connections() == 1
    finally:
        await worker.MarketoWorkerSettings.on_shutdown(ctx)
    assert "marketo" not in ctx


# --- disabled: idle, never an exit ----------------------------------------------------------- #


async def test_a_disabled_marketo_worker_starts_idle_without_a_statement(fast_poll):
    """Even with the database behind: a disabled worker does not wait for migrations, reads
    nothing, and its sync cron is a no-op. It stays up (startup returns), so Render does not
    restart it in a loop."""
    assert settings.marketo_provider == "disabled"
    statements: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    async with _database_at(ANCESTOR):
        sa_event.listen(engine.sync_engine, "before_cursor_execute", record)
        try:
            ctx: dict = {}
            await asyncio.wait_for(worker.MarketoWorkerSettings.on_startup(ctx), timeout=5)
            assert ctx["marketo"] is None
            assert await worker.sync_marketo_leads(ctx) == 0
            assert await worker.marketo_tick(ctx) == 0
            await worker.MarketoWorkerSettings.on_shutdown(ctx)
        finally:
            sa_event.remove(engine.sync_engine, "before_cursor_execute", record)
    assert statements == []


# --- the migration wait (BDFL M2) ------------------------------------------------------------ #


async def test_the_wait_passes_at_once_at_head(fast_poll, caplog):
    caplog.set_level(logging.INFO, logger="app.worker")
    await asyncio.wait_for(worker.wait_for_migrations(), timeout=5)
    assert "waiting for migrations" not in caplog.text


async def test_the_wait_loops_on_an_ancestor_revision_until_the_migration_lands(
    fast_poll, caplog
):
    caplog.set_level(logging.INFO, logger="app.worker")
    async with _database_at(ANCESTOR):
        task = asyncio.create_task(worker.wait_for_migrations())
        try:
            await _still_waiting(task)
            lines = [r for r in caplog.records if "waiting for migrations" in r.getMessage()]
            assert len(lines) >= 3  # one line per poll
            assert f"database at {ANCESTOR}, code at {HEAD}" in lines[0].getMessage()
            await _set_revisions(HEAD)  # the API's preDeployCommand finishes
            await asyncio.wait_for(task, timeout=5)
        finally:
            task.cancel()


async def test_the_wait_runs_with_a_warning_on_an_unknown_revision(fast_poll, caplog):
    """A revision this code does not know: the database is ahead, the worker starts."""
    caplog.set_level(logging.INFO, logger="app.worker")
    async with _database_at("9999_from_a_newer_release"):
        await asyncio.wait_for(worker.wait_for_migrations(), timeout=5)
    (warning,) = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert "9999_from_a_newer_release, unknown to this code" in warning.getMessage()
    assert "waiting for migrations" not in caplog.text


async def test_the_wait_loops_on_an_empty_version_table(fast_poll, caplog):
    caplog.set_level(logging.INFO, logger="app.worker")
    async with _database_at():
        task = asyncio.create_task(worker.wait_for_migrations())
        try:
            await _still_waiting(task)
            assert "database at no revision" in caplog.text
            await _set_revisions(HEAD)
            await asyncio.wait_for(task, timeout=5)
        finally:
            task.cancel()


async def test_the_wait_loops_while_the_database_cannot_be_read(fast_poll, monkeypatch, caplog):
    """No alembic_version table yet, or no database: wait, and say why by class only."""
    caplog.set_level(logging.INFO, logger="app.worker")
    real = worker._database_revisions
    failures = iter([ConnectionRefusedError("db:5432"), RuntimeError("no table")])

    async def flaky():
        failure = next(failures, None)
        if failure is not None:
            raise failure
        return await real()

    monkeypatch.setattr(worker, "_database_revisions", flaky)
    await asyncio.wait_for(worker.wait_for_migrations(), timeout=5)
    assert "unreadable (ConnectionRefusedError)" in caplog.text
    assert "unreadable (RuntimeError)" in caplog.text
    assert "db:5432" not in caplog.text and "no table" not in caplog.text


async def test_the_marketo_worker_registers_its_connection_only_after_the_migration(
    fast_poll, marketo_stub
):
    async with _database_at(ANCESTOR):
        ctx: dict = {}
        task = asyncio.create_task(worker.MarketoWorkerSettings.on_startup(ctx))
        try:
            await _still_waiting(task)
            assert "marketo" not in ctx and await _count_connections() == 0
            await _set_revisions(HEAD)
            await asyncio.wait_for(task, timeout=5)
            assert isinstance(ctx["marketo"], StubMarketoClient)
            assert await _count_connections() == 1
        finally:
            task.cancel()
            await worker.MarketoWorkerSettings.on_shutdown(ctx)
