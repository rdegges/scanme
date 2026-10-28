"""Edges of the retry-forever rule (spec MKT-4 amendment) and migration 0025's requeue that the
maker's suite does not reach: the requeue of a row the old code failed after its upsert, of a
row whose event was turned off since, a second run of the requeue, the health check's view of
a requeued row, and the ends of a claim that start the errors in a row again (a stale claim
that fails, a finished dry run, adoption) or must not (a give-back, a crash).

Every run goes through the stub; no test reaches Marketo.
"""

import uuid
from datetime import timedelta

import pytest
from sqlalchemy import func, select, text

from app import worker
from app.config import settings
from app.core import marketo_sync
from app.core.marketo import MarketoError, StubMarketoClient
from app.database import SessionLocal
from app.deps import CurrentUser
from app.models import MarketoSync
from tests.test_marketo_sync import _owner, _row, _sql, _state
from tests.test_marketo_worker import _assert_synced, _due, _queued, _run
from tests.test_migration_0025 import _migration

HTTP_5XX = str(MarketoError("http_5xx"))


@pytest.fixture
def stub(monkeypatch):
    monkeypatch.setattr(settings, "marketo_provider", "stub")
    monkeypatch.setattr(settings, "marketo_base_url", "https://mkto.example")
    monkeypatch.setattr(settings, "marketo_client_id", "scanme-tests")
    return StubMarketoClient()


async def _tick(stub) -> int:
    return await worker.marketo_tick({"marketo": stub})


async def _requeue() -> None:
    await _sql(_migration().REQUEUE)


async def _db_now():
    async with SessionLocal() as db:
        return (await db.execute(select(func.now()))).scalar_one()


async def _health(at):
    async with SessionLocal() as db:
        return await marketo_sync.health(db, at=at)


async def _as_the_old_code_failed_it(lead_id) -> None:
    """The old `_requeued` on the last try: the same row as the new code's transient requeue,
    but `failed` with every try spent (spec MKT-4 before the amendment)."""
    await _sql(
        "UPDATE marketo_sync SET state = 'failed', attempts = :n, retries = 0, "
        "next_attempt_at = now() + interval '15 min' WHERE lead_id = :id",
        n=settings.marketo_max_tries, id=lead_id,
    )


# --- migration 0025's requeue ------------------------------------------------------------------ #


async def test_a_row_the_old_code_failed_after_its_upsert_resumes_at_membership_only(stub):
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint)
    stub.fail_next("set_program_status", MarketoError("http_5xx"))
    await _run(stub)
    await _as_the_old_code_failed_it(lead_id)
    row = await _row(lead_id)
    assert (row.state, row.phase, row.upsert_outcome, row.last_error) == (
        "failed", "upserted", "created", HTTP_5XX,
    )
    people = len(stub.people)
    await _requeue()
    stub.calls.clear()
    assert await _tick(stub) == 1
    assert stub.calls == ["lookup", "set_program_status"]  # the upsert is never repeated
    _assert_synced(await _row(lead_id))
    assert len(stub.people) == people  # no second person


async def test_a_requeued_row_of_an_event_turned_off_since_is_held_and_never_sent(stub):
    owner = await _owner()
    event_id, lead_id = await _queued(owner, stub.fingerprint)
    stub.fail_next("lookup", MarketoError("timeout"))
    await _run(stub)
    await _as_the_old_code_failed_it(lead_id)
    await _sql("UPDATE event SET marketo_enabled = false WHERE id = :id", id=event_id)
    await _requeue()
    assert (await _row(lead_id)).state == "queued"
    stub.calls.clear()
    await _tick(stub)
    assert stub.calls == []  # the push is off: nothing goes to Marketo
    assert await _state(lead_id) == ("held", "disabled")


async def test_the_requeue_run_a_second_time_changes_nothing(stub):
    owner = await _owner()
    _, retried = await _queued(owner, stub.fingerprint, "retried@example.com")
    _, refused = await _queued(owner, stub.fingerprint, "refused@example.com")
    await _sql(
        "UPDATE marketo_sync SET state = 'failed', attempts = 5, last_error = :e "
        "WHERE lead_id = :id",
        e=HTTP_5XX, id=retried,
    )
    await _sql(
        "UPDATE marketo_sync SET state = 'failed', attempts = 5, last_error = :e "
        "WHERE lead_id = :id",
        e=str(MarketoError("603")), id=refused,
    )

    async def snapshot():
        async with SessionLocal() as db:
            return [
                tuple(r)
                for r in (
                    await db.execute(
                        text("SELECT * FROM marketo_sync ORDER BY lead_id")
                    )
                ).all()
            ]

    await _requeue()
    first = await snapshot()
    assert (await _row(retried)).state == "queued"
    assert (await _row(refused)).state == "failed"
    await _requeue()
    assert await snapshot() == first


async def test_a_requeued_row_shows_as_retrying_and_healthy_until_the_max_age_passes(stub):
    """docs/operations.md "A long Marketo outage": the requeued lead is not failed, counts as
    retrying, and the age rule raises the banner after MARKETO_HEALTH_MAX_AGE_MINUTES."""
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint)
    await _sql(
        "UPDATE marketo_sync SET state = 'failed', attempts = 5, last_error = :e, "
        "created_at = now() - interval '3 days' WHERE lead_id = :id",
        e=HTTP_5XX, id=lead_id,
    )
    await _sql(
        "UPDATE lead SET updated_at = now() - interval '3 days' WHERE id = :id", id=lead_id
    )
    stamp = await _db_now()
    before = await _health(stamp)
    assert not before.healthy and before.failed == 1
    await _requeue()
    soon = await _health(stamp + timedelta(minutes=14))
    assert soon.healthy, soon
    (event,) = soon.events
    assert (event.failed, event.retrying, event.late) == (0, 1, 0)
    late = await _health(stamp + timedelta(minutes=16))
    assert not late.healthy and late.late == 1 and late.failed == 0


# --- the ends of a claim and the errors in a row ---------------------------------------------- #


async def test_a_stale_claim_that_fails_ends_the_errors_in_a_row(stub):
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint)
    await _sql(
        "UPDATE marketo_sync SET state = 'running', claim_token = :t, started_at = now() - "
        "interval '1 day', claim_at = now() - interval '1 day', attempts = :n, retries = 7 "
        "WHERE lead_id = :id",
        t=uuid.uuid4(), n=settings.marketo_max_tries, id=lead_id,
    )
    async with SessionLocal() as db, db.begin():
        assert await marketo_sync.claim_rows(db) == []
    row = await _row(lead_id)
    assert (row.state, row.retries, row.last_error) == (
        "failed", 0, marketo_sync.STALE_CLAIM_ERROR,
    )


async def test_a_crashed_claim_still_spends_its_try_when_a_transient_error_follows(stub):
    """The refund is one try for the one claim that Marketo answered; the crash before it
    keeps its try, so a fault of scanme still ends in failed."""
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint)
    await _sql(
        "UPDATE marketo_sync SET state = 'running', claim_token = :t, started_at = now() - "
        "interval '1 day', claim_at = now() - interval '1 day', attempts = 1, retries = 2 "
        "WHERE lead_id = :id",
        t=uuid.uuid4(), id=lead_id,
    )
    stub.fail_next("lookup", MarketoError("connection"))
    await _run(stub)
    row = await _row(lead_id)
    assert (row.state, row.attempts, row.retries) == ("queued", 1, 3)


async def test_a_finished_dry_run_ends_the_errors_in_a_row(stub):
    owner = await _owner()
    event_id, lead_id = await _queued(owner, stub.fingerprint)
    await _sql("UPDATE event SET marketo_dry_run = true WHERE id = :id", id=event_id)
    await _sql("UPDATE marketo_sync SET retries = 4 WHERE lead_id = :id", id=lead_id)
    await _run(stub)
    row = await _row(lead_id)
    assert (row.state, row.retries) == ("dry_run", 0)
    assert stub.calls == []  # a dry run sends nothing


async def test_a_give_back_keeps_the_errors_in_a_row_and_the_wait(stub):
    """A throttle that ends the run gives the row back (release_claim): Marketo did not take
    it, so the count and `queued_at` stay as they were."""
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint)
    stub.fail_next("lookup", MarketoError("http_5xx"))
    await _run(stub)
    await _due(lead_id)
    stub.fail_next("lookup", MarketoError("606"))
    await _run(stub)
    row = await _row(lead_id)
    assert (row.state, row.attempts, row.retries, row.queued_at) == ("queued", 0, 1, None)


async def test_adoption_ends_the_errors_in_a_row(stub, monkeypatch):
    owner = await _owner()
    event_id, lead_id = await _queued(owner, stub.fingerprint)
    stub.fail_next("lookup", MarketoError("http_5xx"))
    await _run(stub)
    await _sql("UPDATE marketo_sync SET retries = 6 WHERE lead_id = :id", id=lead_id)
    monkeypatch.setattr(settings, "marketo_base_url", "https://new-mkto.example")
    result = await marketo_sync.check_event(
        StubMarketoClient(),
        actor=CurrentUser(id=owner, role="owner"),
        request_id="t",
        event_id=event_id,
    )
    assert result.adopted == 1
    async with SessionLocal() as db:
        row = await db.get(MarketoSync, lead_id)
    # The connection change turned the push off, so the adopted row waits held; the count of
    # the old instance's errors does not follow it to the new one.
    assert (row.retries, row.attempts, row.last_error) == (0, 0, None)
    assert row.state != "failed"


# --- the bound on the count -------------------------------------------------------------------- #


async def test_the_retries_column_refuses_a_negative_count(stub):
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint)
    with pytest.raises(Exception, match="check"):
        await _sql("UPDATE marketo_sync SET retries = -1 WHERE lead_id = :id", id=lead_id)
