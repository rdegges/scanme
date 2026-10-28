"""Marketo-side transient errors are retried forever (spec MKT-4 amendment, BDFL M5).

A 5xx, a timeout, a lost connection, or a 601/602 refunds the attempt, queues the row again,
and counts one more error in a row (`retries`); the full-jitter backoff grows with the count up
to MARKETO_MAX_BACKOFF_SECONDS. Everything else behaves as before. Every run goes through the
stub; the clock is the rows' `next_attempt_at`, moved by SQL, because the database's now() is
the worker's clock.
"""

from datetime import timedelta

import pytest
from sqlalchemy import func, select

from app import worker
from app.config import Settings, settings
from app.core import marketo_sync
from app.core.marketo import MarketoError, StubMarketoClient
from app.database import SessionLocal
from app.deps import CurrentUser
from app.worker import sweep_marketo_eligibility
from tests.test_marketo_sync import _event, _lead, _owner, _row, _sql, _synced
from tests.test_marketo_worker import _assert_synced, _correct, _due, _queued, _run

TRANSIENT = ("http_5xx", "timeout", "connection", "601", "602")


@pytest.fixture
def stub(monkeypatch):
    monkeypatch.setattr(settings, "marketo_provider", "stub")
    monkeypatch.setattr(settings, "marketo_base_url", "https://mkto.example")
    monkeypatch.setattr(settings, "marketo_client_id", "scanme-tests")
    return StubMarketoClient()


@pytest.fixture
def longest(monkeypatch) -> list[tuple[float, float]]:
    """Every backoff draws its longest wait; returns the (low, high) of each draw."""
    draws: list[tuple[float, float]] = []

    def uniform(low, high):
        draws.append((low, high))
        return high

    monkeypatch.setattr(marketo_sync.random, "uniform", uniform)
    return draws


async def _tick(stub) -> int:
    return await worker.marketo_tick({"marketo": stub})


async def _later(lead_id, seconds: int) -> None:
    """The fake clock: `seconds` pass for the row's backoff."""
    await _sql(
        "UPDATE marketo_sync SET next_attempt_at = next_attempt_at - make_interval(secs => :s) "
        "WHERE lead_id = :id",
        s=seconds, id=lead_id,
    )


def _wait(row) -> timedelta:
    # Both are now() of the one requeue statement, so this is the backoff exactly.
    return row.next_attempt_at - row.last_attempt_at


async def _db_now():
    async with SessionLocal() as db:
        return (await db.execute(select(func.now()))).scalar_one()


# --- retry forever, on the tick ---------------------------------------------------------------- #


async def test_twenty_5xx_in_a_row_on_the_10_second_tick_never_fail_and_back_off_capped(
    stub, longest
):
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint)
    for n in range(20):
        stub.fail_next("lookup", MarketoError("http_5xx"))
        await _tick(stub)
        row = await _row(lead_id)
        assert (row.state, row.attempts, row.retries, row.claim_token) == (
            "queued", 0, n + 1, None,
        )
        assert row.last_error == "Marketo http_5xx: Marketo server error"
        assert row.queued_at is None  # a retry never starts the health check's wait again
        ceiling = min(settings.marketo_max_backoff_seconds, 30 * 2**n)
        assert longest[-1] == (0, ceiling)  # full jitter: anywhere from no wait to the ceiling
        assert _wait(row) == timedelta(seconds=ceiling)
        # Each tick 10 s on finds the row not due yet: no claim, no Marketo call.
        calls = len(stub.calls)
        for _ in range(2):
            await _later(lead_id, 10)
            assert await _tick(stub) == 0
        assert len(stub.calls) == calls
        await _due(lead_id)  # the rest of the backoff passes
    assert [high for _, high in longest] == [min(3600, 30 * 2**n) for n in range(20)]
    assert longest[-13:] == [(0, 3600)] * 13  # capped from the 8th error in a row
    assert await _tick(stub) == 1
    row = await _row(lead_id)
    _assert_synced(row)
    assert row.retries == 0  # the success starts the count again


async def test_the_real_waits_are_jittered_under_their_ceilings(stub):
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint)
    waits = []
    for n in range(20):
        stub.fail_next("lookup", MarketoError("timeout"))
        await _run(stub)
        row = await _row(lead_id)
        assert (row.state, row.attempts, row.retries) == ("queued", 0, n + 1)
        waits.append(_wait(row))
        assert timedelta(0) <= waits[-1] <= timedelta(seconds=min(3600, 30 * 2**n))
        await _due(lead_id)
    assert len(set(waits)) == len(waits)
    assert max(waits) <= timedelta(seconds=3600)


def test_the_backoff_is_full_jitter_up_to_the_cap(monkeypatch):
    for retries, ceiling in ((0, 30), (1, 60), (3, 240), (6, 1920), (7, 3600), (10_000, 3600)):
        waits = [marketo_sync.transient_backoff(retries).total_seconds() for _ in range(500)]
        assert all(0 <= w <= ceiling for w in waits)
        assert min(waits) < ceiling / 4 and max(waits) > ceiling * 3 / 4
    monkeypatch.setattr(settings, "marketo_max_backoff_seconds", 120)
    assert all(marketo_sync.transient_backoff(9) <= timedelta(seconds=120) for _ in range(200))


def test_the_max_backoff_is_bounded():
    assert Settings.model_fields["marketo_max_backoff_seconds"].default == 3600
    for good in (30, 3600, 86400):
        s = Settings(_env_file=None, marketo_max_backoff_seconds=good)
        assert s.marketo_max_backoff_seconds == good
    for bad in (0, 29, 86401, 3_600_000):
        with pytest.raises(ValueError, match="MARKETO_MAX_BACKOFF_SECONDS must be at least 30"):
            Settings(_env_file=None, marketo_max_backoff_seconds=bad)


# --- which errors retry forever ---------------------------------------------------------------- #


@pytest.mark.parametrize("code", TRANSIENT)
@pytest.mark.parametrize("operation", ["lookup", "upsert_by_email"])
async def test_each_transient_error_refunds_the_attempt_and_counts_one_more(
    stub, longest, code, operation, monkeypatch
):
    monkeypatch.setattr(settings, "marketo_max_tries", 1)
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint)
    await _sql("UPDATE marketo_sync SET retries = 3 WHERE lead_id = :id", id=lead_id)
    stub.fail_next(operation, MarketoError(code))
    await _run(stub)
    row = await _row(lead_id)
    assert (row.state, row.attempts, row.retries, row.phase) == ("queued", 0, 4, None)
    assert row.last_error == str(MarketoError(code))
    assert row.claim_at is not None and row.last_attempt_at is not None  # Marketo saw it
    assert _wait(row) == timedelta(seconds=240)  # 30 s doubled for the 3 before it


@pytest.mark.parametrize("code", ["603", "http_status", "malformed", "program_not_found", "1003"])
async def test_any_other_error_still_fails_the_row_and_ends_the_errors_in_a_row(stub, code):
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint)
    await _sql("UPDATE marketo_sync SET retries = 3 WHERE lead_id = :id", id=lead_id)
    stub.fail_next("lookup", MarketoError(code))
    await _run(stub)
    row = await _row(lead_id)
    assert (row.state, row.attempts, row.retries) == ("failed", 1, 0)
    assert row.last_error == str(MarketoError(code))


@pytest.mark.parametrize("code", ["606", "607", "615"])
async def test_a_throttle_stays_refunded_and_leaves_the_errors_in_a_row(stub, code):
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint)
    await _sql("UPDATE marketo_sync SET retries = 3 WHERE lead_id = :id", id=lead_id)
    stub.fail_next("lookup", MarketoError(code))
    await _run(stub)
    row = await _row(lead_id)
    assert (row.state, row.attempts, row.retries, row.claim_at) == ("queued", 0, 3, None)


async def test_a_membership_error_after_this_runs_upsert_backs_off_from_the_first_wait(
    stub, longest
):
    """The upsert checkpoint ends the errors in a row, so the membership error that follows
    in the same run is the first: the shortest ceiling, and the run resumes at membership."""
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint)
    await _sql("UPDATE marketo_sync SET retries = 5 WHERE lead_id = :id", id=lead_id)
    stub.fail_next("set_program_status", MarketoError("http_5xx"))
    await _run(stub)
    row = await _row(lead_id)
    assert (row.state, row.phase, row.attempts, row.retries) == ("queued", "upserted", 0, 1)
    assert _wait(row) == timedelta(seconds=30)
    await _due(lead_id)
    stub.calls.clear()
    await _run(stub)
    assert stub.calls == ["lookup", "set_program_status"]
    _assert_synced(await _row(lead_id))


# --- Retry and the health check's age ---------------------------------------------------------- #


async def test_retry_for_one_event_and_for_every_event_ends_the_errors_in_a_row(stub):
    owner = await _owner()
    first_event, first = await _queued(owner, stub.fingerprint, "first@example.com")
    _, second = await _queued(owner, stub.fingerprint, "second@example.com")
    await _sql(
        "UPDATE marketo_sync SET state = 'failed', retries = 5, attempts = :n, "
        "last_error = 'unexpected_error', queued_at = now() - interval '2 days'",
        n=settings.marketo_max_tries,
    )
    actor = CurrentUser(id=owner, role="owner")
    async with SessionLocal() as db, db.begin():
        assert await marketo_sync.retry_failed(
            db, actor=actor, request_id="t", event_id=first_event
        ) == 1
    row = await _row(first)
    assert (row.state, row.attempts, row.retries) == ("queued", 0, 0)
    assert row.queued_at >= await _db_now() - timedelta(minutes=1)
    assert ((await _row(second)).state, (await _row(second)).retries) == ("failed", 5)
    async with SessionLocal() as db, db.begin():
        assert await marketo_sync.retry_failed(
            db, actor=actor, request_id="t", event_id=None
        ) == 1
    row = await _row(second)
    assert (row.state, row.attempts, row.retries) == ("queued", 0, 0)


async def _health(at):
    async with SessionLocal() as db:
        return await marketo_sync.health(db, at=at)


async def test_a_row_queued_again_waits_from_then_and_not_from_its_creation(stub):
    """BDFL P6 ruling 2's clean fix: a synced row that a program change queues again is aged
    from that moment, so an old lead does not read as late at once."""
    owner = await _owner()
    event_id = await _event(owner, stub.fingerprint)
    lead_id = await _lead(event_id, owner)
    await sweep_marketo_eligibility({})
    await _synced(lead_id, generation=1)
    await _sql(
        "UPDATE marketo_sync SET created_at = now() - interval '2 days', queued_at = NULL "
        "WHERE lead_id = :id",
        id=lead_id,
    )
    await _sql(
        "UPDATE lead SET updated_at = now() - interval '2 days' WHERE id = :id", id=lead_id
    )
    await _sql(
        "UPDATE marketo_sync s SET snapshot_lead_updated_at = l.updated_at, "
        "sent_lead_updated_at = l.updated_at FROM lead l WHERE l.id = s.lead_id"
    )
    stamp = await _db_now()
    assert (await _health(stamp)).healthy
    await _sql(
        "UPDATE event SET marketo_config_generation = 2 WHERE id = :id", id=event_id
    )
    await sweep_marketo_eligibility({})
    row = await _row(lead_id)
    assert row.state == "queued" and row.queued_at >= stamp
    assert (await _health(stamp + timedelta(minutes=14))).healthy
    late = await _health(stamp + timedelta(minutes=16))
    assert not late.healthy and late.late == 1


async def test_an_old_failure_retired_by_a_transient_error_never_comes_back_through_a_hold(stub):
    """A 1003 fails the row and records `upsert_outcome='failed'`; Retry sends it again, and a
    5xx answers. A hold that comes and goes must leave the row queued: the transient error
    retired the old failed outcome, so `_next` has no failure to restore."""
    owner = await _owner()
    event_id, lead_id = await _queued(owner, stub.fingerprint)
    stub.fail_next("lookup", MarketoError("1003"))
    await _run(stub)
    row = await _row(lead_id)
    assert (row.state, row.upsert_outcome) == ("failed", "failed")
    async with SessionLocal() as db, db.begin():
        await marketo_sync.retry_failed(
            db, actor=CurrentUser(id=owner, role="owner"), request_id="t", event_id=event_id
        )
    await sweep_marketo_eligibility({})
    stub.fail_next("lookup", MarketoError("http_5xx"))
    await _run(stub)
    row = await _row(lead_id)
    assert (row.state, row.retries) == ("queued", 1)
    assert (row.upsert_outcome, row.upsert_code) == (None, None)
    await _sql("UPDATE event SET marketo_enabled = false WHERE id = :id", id=event_id)
    await sweep_marketo_eligibility({})
    assert ((await _row(lead_id)).state, (await _row(lead_id)).hold_reason) == (
        "held", "disabled",
    )
    await _sql("UPDATE event SET marketo_enabled = true WHERE id = :id", id=event_id)
    await sweep_marketo_eligibility({})
    assert (await _row(lead_id)).state == "queued"  # not failed


async def test_a_collision_resolved_with_use_existing_person_waits_from_then(stub):
    """`use_existing_person` queues the row again; the health check ages it from that moment,
    not from an old lead or an old row."""
    owner = await _owner()
    _, owner_lead = await _queued(owner, stub.fingerprint, "taken@example.com")
    _, mover = await _queued(owner, stub.fingerprint, "mover@example.com")
    await _run(stub)
    await _correct(owner, mover, "taken@example.com")
    await sweep_marketo_eligibility({})
    await _run(stub)
    assert ((await _row(mover)).state, (await _row(mover)).hold_reason) == (
        "held", "marketo_person_collision",
    )
    old = "now() - make_interval(mins => :m)"
    minutes = settings.marketo_health_max_age_minutes + 45
    await _sql(
        f"UPDATE lead SET created_at = {old}, updated_at = {old} WHERE id = :id",
        m=minutes, id=mover,
    )
    await _sql(
        f"UPDATE marketo_sync s SET created_at = {old}, "
        "snapshot_lead_updated_at = l.updated_at FROM lead l "
        "WHERE l.id = s.lead_id AND s.lead_id = :id",
        m=minutes, id=mover,
    )
    stamp = await _db_now()
    async with SessionLocal() as db, db.begin():
        assert await marketo_sync.use_existing_person(db, lead_id=mover) is True
    row = await _row(mover)
    assert row.state == "queued" and row.queued_at >= stamp
    assert (await _health(await _db_now())).healthy
    late = await _health(stamp + timedelta(minutes=settings.marketo_health_max_age_minutes + 1))
    assert not late.healthy and late.late == 1
