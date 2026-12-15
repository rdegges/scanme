"""The sync worker against concurrent writers (spec MKT-3, MKT-4).

Each race opens two real transactions. The first holds its locks, and the second is confirmed
to be waiting on a lock in Postgres before the first commits, so each order is forced rather
than left to the scheduler.
"""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event as sa_event
from sqlalchemy import func, select, text

from app.config import settings
from app.core import consent, marketo_sync
from app.core import leads as lead_ops
from app.core.marketo import MarketoError, StubMarketoClient
from app.core.marketo_budget import CallBudget
from app.database import SessionLocal, engine
from app.deps import CurrentUser
from app.models import Lead, MarketoPerson, MarketoSync
from app.worker import sweep_marketo_eligibility
from tests.test_marketo_sync import _edit, _event, _lead, _owner, _row, _sql, _state
from tests.test_marketo_sync_races import _lock_waiters
from tests.test_marketo_worker import (
    _assert_synced,
    _correct,
    _Gate,
    _person_of,
    _queued,
    _run,
)


@pytest.fixture
def stub(monkeypatch):
    monkeypatch.setattr(settings, "marketo_provider", "stub")
    monkeypatch.setattr(settings, "marketo_base_url", "https://mkto.example")
    monkeypatch.setattr(settings, "marketo_client_id", "scanme-tests")
    return StubMarketoClient()


async def _until_waiting(task) -> None:
    for _ in range(200):
        if await _lock_waiters() >= 1 or task.done():
            break
        await asyncio.sleep(0.05)
    assert not task.done(), "the second transaction did not wait for the first one's lock"


async def _remove(owner, lead_id, db):
    lead = await db.get(Lead, lead_id)
    await lead_ops.remove(db, actor=CurrentUser(id=owner, role="owner"), request_id="t", lead=lead)


async def _bound_elsewhere(stub):
    """One person bound by a synced lead of one event; a lead of another event with the same
    email queued, so the worker sends it by that person's id and then binds it."""
    owner = await _owner()
    _, first = await _queued(owner, stub.fingerprint, "shared.person@example.com")
    await _run(stub)
    person = await _person_of(first)
    _, second = await _queued(owner, stub.fingerprint, "shared.person@example.com")
    return owner, first, second, person


async def test_a_delete_that_commits_first_leaves_the_checkpoint_nothing_to_bind(stub):
    owner, first, second, person = await _bound_elsewhere(stub)
    gate = _Gate(stub, "update_by_id")
    worker = asyncio.create_task(_run(stub))
    await gate.wait_entered()
    deleting = SessionLocal()
    try:
        await deleting.begin()
        await _remove(owner, first, deleting)
        await deleting.flush()  # the person went with its last bound lead, uncommitted
        gate.release.set()
        await _until_waiting(worker)  # the checkpoint waits for the person's lock
        await deleting.commit()
    finally:
        await deleting.close()
    await asyncio.wait_for(worker, timeout=20)
    row = await _row(second)
    assert (row.state, row.person_id, row.phase) == ("queued", None, None)
    async with SessionLocal() as db:
        assert await db.get(MarketoPerson, person.id) is None
    # The next run resolves by email again and binds a new record of the same Marketo person.
    stub.calls.clear()
    await _run(stub)
    assert stub.calls == ["lookup", "upsert_by_email", "set_program_status"]
    _assert_synced(await _row(second), outcome="updated", membership="applied")  # its own program
    assert (await _person_of(second)).marketo_lead_id == person.marketo_lead_id
    assert len(stub.people) == 1


async def test_a_checkpoint_that_commits_first_keeps_the_person_for_its_row(
    stub, monkeypatch
):
    owner, first, second, person = await _bound_elsewhere(stub)
    entered, release = asyncio.Event(), asyncio.Event()
    real = marketo_sync._bind_person

    async def bind_then_hold(*args, **kwargs):
        bound = await real(*args, **kwargs)
        entered.set()
        await release.wait()  # inside the checkpoint transaction, the person locked
        return bound

    monkeypatch.setattr(marketo_sync, "_bind_person", bind_then_hold)
    worker = asyncio.create_task(_run(stub))
    await asyncio.wait_for(entered.wait(), timeout=20)

    async def delete_first():
        async with SessionLocal() as db, db.begin():
            await _remove(owner, first, db)

    deleting = asyncio.create_task(delete_first())
    await _until_waiting(deleting)
    release.set()
    await asyncio.wait_for(worker, timeout=20)
    await asyncio.wait_for(deleting, timeout=20)
    _assert_synced(await _row(second), outcome="updated", membership="applied")  # its own program
    assert (await _row(second)).person_id == person.id
    async with SessionLocal() as db:
        assert await db.get(MarketoPerson, person.id) is not None  # its row still points at it
        assert await db.get(Lead, first) is None


async def test_each_checkpoint_transaction_locks_one_lead(stub, monkeypatch):
    owner = await _owner()
    event_id, _ = await _queued(owner, stub.fingerprint)
    for n in range(2):
        await _lead(event_id, owner, email=f"more{n}@example.com")
    await sweep_marketo_eligibility({})
    seen: list[tuple[object, uuid.UUID]] = []
    real = marketo_sync._lock_for_checkpoint

    async def spy(db, push, **kwargs):
        seen.append((db, push.claim.lead_id))
        return await real(db, push, **kwargs)

    monkeypatch.setattr(marketo_sync, "_lock_for_checkpoint", spy)
    assert (await _run(stub)).synced == 3
    assert len(seen) == 6  # three upsert and three membership checkpoints
    sessions = [db for db, _ in seen]
    assert all(sessions.count(db) == 1 for db in sessions)  # one lead per transaction


async def test_a_row_created_while_its_group_is_marked_is_held_before_any_call(stub):
    owner = await _owner()
    event_id = await _event(owner, stub.fingerprint)
    primary = await _lead(event_id, owner, email="sam.group@example.com")
    async with SessionLocal() as db, db.begin():
        connection = await marketo_sync.register_connection(db)
    sweeping = SessionLocal()
    try:
        await sweeping.begin()
        batch = await marketo_sync.sweep_marketo_eligibility(sweeping, connection)
        assert batch.created == 1  # the row exists, uncommitted
        # Meanwhile a duplicate record of the same person declines and marks the group: the
        # mark cannot see the uncommitted row.
        async with SessionLocal() as db, db.begin():
            db.add(
                Lead(
                    event_id=event_id, captured_by=owner, client_uuid=uuid.uuid4(),
                    email="Sam.Group@Example.com", last_name="Group", company="Fictional Co",
                    dedup_state="duplicate", consent_decision="declined",
                    consent_method="attendee_screen", consent_basis="none",
                    captured_at=datetime(2026, 5, 4, 17, 5, tzinfo=UTC),
                )
            )
            await db.flush()
            await asyncio.wait_for(
                consent.mark_group_reevaluate(db, event_id, "Sam.Group@Example.com"), timeout=10
            )
        await sweeping.commit()
    finally:
        await sweeping.close()
    row = await _row(primary)
    assert (row.state, row.reevaluate_at) == ("queued", None)  # the race happened
    await _run(stub)
    assert stub.calls == []  # step (1) re-validates group holds before any disclosure
    assert await _state(primary) == ("held", "consent_declined_group")


async def test_a_row_synced_max_tries_times_and_then_edited_is_queued_not_failed(stub):
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint)
    for n in range(settings.marketo_max_tries):
        await _run(stub)
        _assert_synced(
            await _row(lead_id),
            outcome="created" if n == 0 else "updated",
            membership="applied" if n == 0 else "already_at_or_past",
        )
        await _edit(lead_id, company=f"Edit {n} Co")
        await sweep_marketo_eligibility({})
        assert await _state(lead_id) == ("queued", None)
    assert (await _row(lead_id)).attempts == 0


@pytest.mark.parametrize("lift", ["group_mark", "gate_hold"])
async def test_a_lifted_worker_hold_is_decided_again_by_lookup_before_any_upsert(
    stub, lift
):
    owner = await _owner()
    stub.add_person("twice@example.com")
    stub.add_person("twice@example.com")
    event_id, lead_id = await _queued(owner, stub.fingerprint, "twice@example.com")
    await _run(stub)
    assert await _state(lead_id) == ("held", "marketo_ambiguous")
    if lift == "group_mark":
        async with SessionLocal() as db, db.begin():
            await consent.mark_group_reevaluate(db, event_id, "twice@example.com")
        await sweep_marketo_eligibility({})
    else:
        await _sql("UPDATE event SET marketo_enabled = false WHERE id = :id", id=event_id)
        await sweep_marketo_eligibility({})
        assert await _state(lead_id) == ("held", "disabled")
        await _sql("UPDATE event SET marketo_enabled = true WHERE id = :id", id=event_id)
        await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("queued", None)
    stub.calls.clear()
    await _run(stub)
    assert stub.calls == ["lookup"]
    assert await _state(lead_id) == ("held", "marketo_ambiguous")
    async with SessionLocal() as db:
        assert (await db.execute(select(MarketoSync.attempts))).scalar_one() == 0


async def test_a_second_claimer_gets_the_next_due_rows_not_nothing(stub):
    owner = await _owner()
    event_id, first = await _queued(owner, stub.fingerprint, "first.due@example.com")
    second = await _lead(event_id, owner, email="second.due@example.com")
    await sweep_marketo_eligibility({})
    await _sql(
        "UPDATE marketo_sync SET next_attempt_at = now() - interval '1 minute' "
        "WHERE lead_id = :id", id=first,
    )
    holding = SessionLocal()
    try:
        await holding.begin()
        [mine] = await marketo_sync.claim_rows(holding, limit=1)  # uncommitted
        assert mine.lead_id == first

        async def claim_other():
            async with SessionLocal() as db, db.begin():
                return await marketo_sync.claim_rows(db, limit=1)

        [theirs] = await asyncio.wait_for(claim_other(), timeout=10)  # never waits
        assert theirs.lead_id == second
        await holding.commit()
    finally:
        await holding.close()


async def test_leases_on_existing_persons_are_taken_in_person_id_order(stub):
    """Two runs that lease the same persons must lock them in one order, or they deadlock.
    The corrected emails are chosen to sort opposite to the person ids."""
    owner = await _owner()
    event_id, one = await _queued(owner, stub.fingerprint, "one.person@example.com")
    two = await _lead(event_id, owner, email="two.person@example.com")
    await sweep_marketo_eligibility({})
    await _run(stub)
    persons = sorted([(await _person_of(one)).id, (await _person_of(two)).id])
    low = one if (await _person_of(one)).id == persons[0] else two
    high = two if low == one else one
    await _correct(owner, low, "zzz.moved@example.com")
    await _correct(owner, high, "aaa.moved@example.com")
    await sweep_marketo_eligibility({})
    leased: list[uuid.UUID] = []

    def record(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("UPDATE marketo_person SET lease_token"):
            leased.extend(p for p in parameters if isinstance(p, uuid.UUID) and p in persons)

    sa_event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        assert (await _run(stub)).synced == 2
    finally:
        sa_event.remove(engine.sync_engine, "before_cursor_execute", record)
    assert leased == persons


async def test_a_lead_deleted_during_its_first_upsert_leaves_no_person(stub):
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint, "gone.soon@example.com")
    gate = _Gate(stub, "upsert_by_email")
    worker = asyncio.create_task(_run(stub))
    await gate.wait_entered()  # the person exists under the run's lease, with no binding yet
    async with SessionLocal() as db, db.begin():
        await _remove(owner, lead_id, db)
    gate.release.set()
    assert (await asyncio.wait_for(worker, timeout=20)).synced == 0
    async with SessionLocal() as db:
        left = (await db.execute(select(MarketoPerson.email_lower))).scalars().all()
    assert left == []  # the deleted lead's email is not kept


async def test_a_lead_edited_then_deleted_during_its_first_upsert_leaves_no_person(stub):
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint, "first.address@example.com")
    gate = _Gate(stub, "upsert_by_email")
    worker = asyncio.create_task(_run(stub))
    await gate.wait_entered()
    await _edit(lead_id, email="second.address@example.com")
    async with SessionLocal() as db, db.begin():
        await _remove(owner, lead_id, db)
    gate.release.set()
    await asyncio.wait_for(worker, timeout=20)
    async with SessionLocal() as db:
        left = (await db.execute(select(MarketoPerson.email_lower))).scalars().all()
    assert left == []


async def test_a_run_removes_unbound_persons_whose_lease_ran_out(stub):
    """A worker that died mid-call leaves its new person: no Marketo id, no row, a lapsed
    lease. Nobody else would remove it, so the next run does. A live lease is left alone."""
    owner = await _owner()
    await _queued(owner, stub.fingerprint, "unrelated@example.com")
    async with SessionLocal() as db, db.begin():
        connection = await marketo_sync.register_connection(db)
        for email, lease in (("lapsed@example.com", "-1"), ("live@example.com", "+60")):
            await db.execute(
                MarketoPerson.__table__.insert().values(
                    id=uuid.uuid4(), connection_id=connection.id, email_lower=email,
                    lease_token=uuid.uuid4(),
                    lease_expires_at=func.now() + text(f"interval '{lease} seconds'"),
                )
            )
    await _run(stub)
    async with SessionLocal() as db:
        left = set((await db.execute(select(MarketoPerson.email_lower))).scalars())
    assert left == {"live@example.com", "unrelated@example.com"}


async def test_a_locked_sibling_still_gets_its_conflict_hold_after_a_move(stub):
    owner = await _owner()
    _, first = await _queued(owner, stub.fingerprint, "old.mail@example.com")
    _, second = await _queued(owner, stub.fingerprint, "old.mail@example.com")
    await _run(stub)
    await _correct(owner, first, "new.mail@example.com")
    await sweep_marketo_eligibility({})
    holding = SessionLocal()
    try:
        await holding.begin()
        await holding.execute(
            text("SELECT 1 FROM lead WHERE id = :id FOR UPDATE"), {"id": second}
        )
        mover = asyncio.create_task(_run(stub))
        await _until_waiting(mover)  # the hold waits for the sibling instead of skipping it
        await holding.commit()
    finally:
        await holding.close()
    await asyncio.wait_for(mover, timeout=20)
    assert await _state(second) == ("held", "marketo_email_conflict")


async def test_a_refund_with_no_throttle_leaves_the_due_time_as_it_was(stub, monkeypatch):
    """A refund is an exact undo: the attempt and the due time come back as before the claim.
    Both through release_claim itself and through a run that stops on its call budget."""
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint, "due.kept@example.com")
    await _sql(
        "UPDATE marketo_sync SET next_attempt_at = timestamptz '2026-01-02 03:04:05+00' "
        "WHERE lead_id = :id", id=lead_id,
    )
    due = (await _row(lead_id)).next_attempt_at
    async with SessionLocal() as db, db.begin():
        [claim] = await marketo_sync.claim_rows(db)
    assert (await _row(lead_id)).next_attempt_at == due  # the claim leaves it alone
    async with SessionLocal() as db, db.begin():
        assert await marketo_sync.release_claim(db, claim)
    row = await _row(lead_id)
    assert (row.state, row.attempts, row.next_attempt_at) == ("queued", 0, due)

    stub.before_call = CallBudget(1, None)  # the lookup only
    await _run(stub)
    row = await _row(lead_id)
    assert (row.state, row.attempts, row.next_attempt_at) == ("queued", 0, due)


async def test_a_throttle_give_back_that_raises_logs_the_class_and_gives_back_the_rest(
    stub, monkeypatch, caplog
):
    # Alembic's fileConfig in the session setup disables existing loggers, this one too.
    monkeypatch.setattr(marketo_sync.logger, "disabled", False)
    owner = await _owner()
    first = (await _queued(owner, stub.fingerprint, "first.throttled@example.com"))[1]
    second = (await _queued(owner, stub.fingerprint, "second.unreached@example.com"))[1]
    third = (await _queued(owner, stub.fingerprint, "third.unreached@example.com"))[1]
    stub.fail_next("lookup", MarketoError("606"))
    real = marketo_sync._Run.give_back
    calls = 0

    async def fails_once(self, claims, error):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ValueError("deadlock detected: second.unreached@example.com")
        return await real(self, claims, error)

    monkeypatch.setattr(marketo_sync._Run, "give_back", fails_once)
    with caplog.at_level("ERROR"):
        await _run(stub)  # a throttle is not the run's error: nothing is raised
    assert stub.calls == ["lookup"]
    assert "rows not given back (ValueError)" in caplog.text
    assert "@example.com" not in caplog.text
    assert (await _row(first)).state == "queued"  # the throttled event, with its backoff
    assert (await _row(second)).state == "running"  # logged; the stale reclaim takes it
    assert (await _row(third)).state == "queued"  # a failed give-back does not stop the rest
    # Each row given back is refunded and backs off past the 606 window, not merely queued.
    async with SessionLocal() as db:
        now = (await db.execute(select(func.now()))).scalar_one()
    for lead_id in (first, third):
        row = await _row(lead_id)
        assert (row.attempts, row.claim_token) == (0, None)
        assert row.next_attempt_at >= now + timedelta(seconds=15)
        assert row.last_error == str(MarketoError("606"))


async def test_a_checkpoint_that_rolls_back_leaves_the_row_for_the_fault_requeue(
    stub, monkeypatch
):
    """The upsert reached Marketo, and the checkpoint did its writes but its transaction rolled
    back. Nothing of it is true: the row is not sent and the lease is still the run's, so the
    fault path requeues the row (attempt spent) and releases the lease."""
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint, "rolled.back@example.com")
    real = marketo_sync._checkpoint_upsert

    async def writes_then_fails(*args, **kwargs):
        await real(*args, **kwargs)
        raise RuntimeError("commit failed")  # inside the transaction: it rolls back

    monkeypatch.setattr(marketo_sync, "_checkpoint_upsert", writes_then_fails)
    with pytest.raises(RuntimeError, match="commit failed"):
        await _run(stub)
    row = await _row(lead_id)
    assert (row.state, row.claim_token, row.attempts, row.phase) == ("queued", None, 1, None)
    assert row.last_error == marketo_sync.UNEXPECTED_ERROR
    async with SessionLocal() as db:
        leased = (
            await db.execute(
                text("SELECT count(*) FROM marketo_person WHERE lease_token IS NOT NULL")
            )
        ).scalar_one()
    assert leased == 0
