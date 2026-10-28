"""Edges of a cancelled Marketo sync run and of the Marketo worker's startup wait, beyond
test_marketo_worker_shutdown.py: a cancel inside the claim transaction, a cancel after one
upsert partition committed and the other is in flight, a cancel while a throttle's give-back
runs, a give-back that itself fails, the arq shutdown order (cancel, then gather, then
on_shutdown), and a SIGTERM while startup waits for the migrations.

The invariant every case checks: no row is left claimed unless Marketo may hold its request,
and every row ends synced once the stale reclaim (or the next run) takes it.
"""

import asyncio
import logging
from contextlib import asynccontextmanager

import pytest
from alembic.script import ScriptDirectory
from sqlalchemy import text

from app import worker
from app.config import settings
from app.core import marketo_sync
from app.core.marketo import MarketoError, StubMarketoClient, connection_fingerprint
from app.database import SessionLocal
from tests.test_marketo_sync import _edit, _event, _owner, _row, _sql
from tests.test_marketo_worker import _assert_synced, _Gate, _queued, _run

_SCRIPT = ScriptDirectory(str(worker._MIGRATIONS))
HEAD = _SCRIPT.get_current_head()
ANCESTOR = _SCRIPT.get_revision(HEAD).down_revision


@pytest.fixture
def stub(monkeypatch):
    monkeypatch.delenv("RENDER", raising=False)
    monkeypatch.setattr(settings, "marketo_provider", "stub")
    monkeypatch.setattr(settings, "marketo_base_url", "https://mkto.example")
    monkeypatch.setattr(settings, "marketo_client_id", "scanme-tests")
    client = StubMarketoClient()
    assert client.fingerprint == connection_fingerprint(settings)
    return client


@pytest.fixture
def sync_log(monkeypatch, caplog):
    # The session's alembic upgrade (fileConfig) disables loggers that already exist.
    monkeypatch.setattr(marketo_sync.logger, "disabled", False)
    caplog.set_level(logging.INFO, logger="app.core.marketo_sync")
    return caplog


def _unclaimed_refunded(row) -> None:
    assert (row.state, row.claim_token, row.claim_at, row.attempts) == ("queued", None, None, 0)


def _claimed(row) -> None:
    assert row.state == "running" and row.claim_token is not None and row.attempts == 1


async def _make_stale(*lead_ids) -> None:
    for lead_id in lead_ids:
        await _sql(
            "UPDATE marketo_sync SET started_at = now() - interval '1 day' WHERE lead_id = :id",
            id=lead_id,
        )
    await _sql("UPDATE marketo_person SET lease_expires_at = now() - interval '1 second'")


async def _cancel(task: asyncio.Task) -> None:
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def _connections() -> int:
    async with SessionLocal() as db:
        return (await db.execute(text("SELECT count(*) FROM marketo_connection"))).scalar_one()


async def _set_revisions(*revisions: str) -> None:
    async with SessionLocal() as db, db.begin():
        await db.execute(text("DELETE FROM alembic_version"))
        for revision in revisions:
            await db.execute(text("INSERT INTO alembic_version VALUES (:r)"), {"r": revision})


# --- the claim ------------------------------------------------------------------------------- #


async def test_a_cancel_inside_the_claim_transaction_rolls_the_claim_back(stub, monkeypatch):
    """Cancelled after claim_rows wrote but before its transaction committed: the claim rolls
    back, so the row is queued with no attempt spent, and the next run syncs it."""
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint)
    entered, real = asyncio.Event(), marketo_sync.claim_rows

    async def claim_rows(db, **kwargs):
        claims = await real(db, **kwargs)
        assert claims  # the claim was written in this transaction
        entered.set()
        await asyncio.Event().wait()
        return claims

    monkeypatch.setattr(marketo_sync, "claim_rows", claim_rows)
    task = asyncio.create_task(_run(stub))
    await asyncio.wait_for(entered.wait(), timeout=20)
    await _cancel(task)
    assert stub.calls == []
    _unclaimed_refunded(await _row(lead_id))

    monkeypatch.setattr(marketo_sync, "claim_rows", real)
    assert (await _run(stub)).synced == 1
    _assert_synced(await _row(lead_id))


async def test_a_cancel_right_after_the_claim_commits_gives_the_unsent_row_back(stub):
    """DEFECT PROOF. The claim transaction has committed, but the run has not yet entered the
    try block that hands a cancelled run's rows back: the COMMIT reply and the session close
    are both awaits. A cancel there leaves a row Marketo never saw claimed (attempt spent)
    until the 30-minute stale reclaim, against `_Run.cancelled`'s rule that every unsent row
    goes back. Widened here by blocking after the claim session closes."""
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint)
    entered, opened = asyncio.Event(), 0

    @asynccontextmanager
    async def sessions():
        nonlocal opened
        opened += 1
        mine = opened
        async with SessionLocal() as db:
            yield db
        if mine == 2:  # 1: remove_abandoned_persons, 2: the claim (now committed)
            entered.set()
            await asyncio.Event().wait()

    task = asyncio.create_task(_run(stub, sessions=sessions))
    await asyncio.wait_for(entered.wait(), timeout=20)
    await _cancel(task)
    assert stub.calls == []
    _unclaimed_refunded(await _row(lead_id))


# --- two partitions of one event ------------------------------------------------------------- #


async def test_a_cancel_during_update_by_id_keeps_the_row_upserted_by_email_claimed(stub):
    """One event, two rows: a new lead (upsert_by_email, sent first and checkpointed) and a
    bound one (update_by_id, in flight at the cancel). `flight` holds only the last request,
    so the first row is kept by its `sent` mark: both stay claimed, and the stale reclaim
    resumes the first at membership only, never with a second upsert."""
    owner = await _owner()
    event_id, bound = await _queued(owner, stub.fingerprint)
    await _run(stub)
    await _edit(bound, company="Renamed Co")
    _, fresh = await _queued(owner, stub.fingerprint, "kim.reyes@example.com", event_id=event_id)
    assert (await _row(bound)).state == "queued"
    gate = _Gate(stub, "update_by_id")
    stub.calls.clear()
    task = asyncio.create_task(_run(stub))
    await gate.wait_entered()
    await _cancel(task)
    # The gate holds update_by_id before the stub records it.
    assert gate.used and stub.calls == ["lookup", "upsert_by_email"]
    first = await _row(fresh)
    _claimed(first)
    assert (first.phase, first.upsert_outcome) == ("upserted", "created")
    _claimed(await _row(bound))  # Marketo may have this update

    gate.release.set()
    stub.calls.clear()
    assert (await _run(stub)).claimed == 0  # neither is stale yet
    await _make_stale(fresh, bound)
    assert (await _run(stub)).synced == 2
    assert stub.calls.count("upsert_by_email") == 0
    _assert_synced(await _row(fresh))
    _assert_synced(await _row(bound), outcome="updated", membership="already_at_or_past")


# --- a cancel while a throttle's give-back runs ---------------------------------------------- #


async def test_a_cancel_during_the_throttle_give_back_leaves_no_row_claimed(stub, monkeypatch):
    """The first event is throttled; the run gives the next events back. A cancel during that
    give-back still leaves every row unclaimed with its attempt refunded."""
    owner = await _owner()
    _, first = await _queued(owner, stub.fingerprint)
    _, second = await _queued(owner, stub.fingerprint, "kim.reyes@example.com")
    _, third = await _queued(owner, stub.fingerprint, "lee.park@example.com")
    stub.fail_next("lookup", MarketoError("606"))
    entered, real = asyncio.Event(), marketo_sync._Run.give_back

    async def give_back(self, claims, error):
        entered.set()
        await asyncio.Event().wait()
        return await real(self, claims, error)

    monkeypatch.setattr(marketo_sync._Run, "give_back", give_back)
    task = asyncio.create_task(_run(stub))
    await asyncio.wait_for(entered.wait(), timeout=20)
    await _cancel(task)
    assert stub.calls == ["lookup"]
    for lead_id in (first, second, third):
        _unclaimed_refunded(await _row(lead_id))


# --- a give-back that fails ------------------------------------------------------------------ #


async def test_a_failed_give_back_on_cancel_is_logged_by_class_and_the_cancel_still_raises(
    stub, monkeypatch, sync_log
):
    """The cancellation is the error that propagates; the give-back failure is logged by class
    only (its text could carry a lead's values). The rows stay claimed and the stale reclaim
    syncs them."""
    owner = await _owner()
    _, first = await _queued(owner, stub.fingerprint)
    _, second = await _queued(owner, stub.fingerprint, "kim.reyes@example.com")
    gate = _Gate(stub, "lookup")
    task = asyncio.create_task(_run(stub))
    await gate.wait_entered()
    real = marketo_sync.release_claim

    async def broken(*args, **kwargs):
        raise RuntimeError("kim.reyes@example.com could not be written")

    monkeypatch.setattr(marketo_sync, "release_claim", broken)
    await _cancel(task)
    assert "marketo sync: rows not given back (RuntimeError); they go stale" in sync_log.text
    assert "kim.reyes" not in sync_log.text
    for lead_id in (first, second):
        _claimed(await _row(lead_id))

    monkeypatch.setattr(marketo_sync, "release_claim", real)
    gate.release.set()
    await _make_stale(first, second)
    assert (await _run(stub)).synced == 2
    _assert_synced(await _row(first))
    _assert_synced(await _row(second))


# --- arq's shutdown order -------------------------------------------------------------------- #


async def test_the_give_back_lands_before_arq_runs_on_shutdown(stub):
    """arq 0.28 on SIGTERM: handle_sig cancels the run_job task, which awaits
    `asyncio.wait_for(job_task, timeout)`; close() gathers those tasks and only then calls
    on_shutdown. The same shape here: by the time on_shutdown closes the client, the row the
    run never reached is already queued again."""
    owner = await _owner()
    _, first = await _queued(owner, stub.fingerprint)
    _, second = await _queued(owner, stub.fingerprint, "kim.reyes@example.com")
    gate = _Gate(stub, "lookup")
    ctx = {"marketo": stub}
    job = asyncio.create_task(worker.sync_marketo_leads(ctx))
    run_job = asyncio.create_task(
        asyncio.wait_for(job, timeout=worker.MARKETO_SYNC_TIMEOUT_SECONDS)
    )
    await gate.wait_entered()
    run_job.cancel()  # handle_sig
    (result,) = await asyncio.gather(run_job, return_exceptions=True)  # close()
    assert isinstance(result, asyncio.CancelledError) and job.cancelled()
    states = sorted([(await _row(first)).state, (await _row(second)).state])
    assert states == ["queued", "running"]  # given back before on_shutdown
    await worker.MarketoWorkerSettings.on_shutdown(ctx)
    assert "marketo" not in ctx
    gate.release.set()


# --- SIGTERM during the migration wait ------------------------------------------------------- #


async def test_a_cancel_during_the_migration_wait_registers_nothing_and_shuts_down(
    stub, monkeypatch
):
    """arq's handle_sig cancels the main task while on_startup still waits; close() then calls
    on_shutdown with the half-filled ctx. Nothing is registered and the shutdown is clean."""
    monkeypatch.setattr(worker, "MIGRATION_POLL_SECONDS", 0.05)
    await _set_revisions(ANCESTOR)
    try:
        ctx: dict = {}
        task = asyncio.create_task(worker.MarketoWorkerSettings.on_startup(ctx))
        await asyncio.sleep(0.3)
        assert not task.done()
        await _cancel(task)
        assert "marketo" not in ctx and await _connections() == 0
        await worker.MarketoWorkerSettings.on_shutdown(ctx)
    finally:
        await _set_revisions(HEAD)


async def test_a_database_with_head_and_an_extra_known_revision_keeps_the_worker_waiting(
    stub, monkeypatch
):
    """Pins today's behavior: two version rows that are both known (head plus an ancestor)
    are neither 'at head' nor 'ahead', so the wait goes on. Only a branched history writes
    two rows; this repo's history is linear."""
    assert len(_SCRIPT.get_heads()) == 1
    monkeypatch.setattr(worker, "MIGRATION_POLL_SECONDS", 0.05)
    await _set_revisions(HEAD, ANCESTOR)
    try:
        task = asyncio.create_task(worker.wait_for_migrations())
        await asyncio.sleep(0.3)
        assert not task.done()
        await _cancel(task)
    finally:
        await _set_revisions(HEAD)


async def test_an_ordinary_dry_run_event_alongside_is_untouched_by_a_live_cancel(stub):
    """A cancel during the live event's lookup does not touch a dry-run event's rows the run
    has not reached: they go back queued and the next run finishes them as dry_run."""
    owner = await _owner()
    _, live = await _queued(owner, stub.fingerprint)
    dry_event = await _event(owner, stub.fingerprint, dry_run=True)
    _, dry = await _queued(owner, stub.fingerprint, "kim.reyes@example.com", event_id=dry_event)
    gate = _Gate(stub, "lookup")
    task = asyncio.create_task(_run(stub))
    await gate.wait_entered()
    await _cancel(task)
    rows = {lead_id: await _row(lead_id) for lead_id in (live, dry)}
    _claimed(rows[live])
    _unclaimed_refunded(rows[dry])
    gate.release.set()
    await _run(stub)
    assert (await _row(dry)).state == "dry_run"
