"""The retry accounting of the sync worker (spec §13 PR 9, the owner-approved design of the
fourth gate): the claim never writes `next_attempt_at`; a refund is an exact undo (the attempt
and the due time come back as they were) unless a throttle's backoff or a lease's wait sets a
new due time; a run takes its events oldest due first by the smallest due time of each event's
claimed rows, then the event id; and a checkpoint is true in memory only once it commits.

Every refund path a run can take is driven here through `sync_marketo_leads`, against
StubMarketoClient, and compared with the row as it was before the claim.
"""

from datetime import datetime, timedelta

import pytest
from sqlalchemy import func, select, text

from app.config import settings
from app.core import marketo_sync
from app.core.marketo import MarketoError, StubMarketoClient
from app.core.marketo_budget import WINDOW_SECONDS, CallBudget
from app.database import SessionLocal
from tests.test_marketo_sync import _event, _owner, _row, _sql
from tests.test_marketo_worker import _assert_synced, _queued, _run, _wrap
from tests.test_marketo_worker_hardening import _leased


@pytest.fixture
def stub(monkeypatch):
    monkeypatch.setattr(settings, "marketo_provider", "stub")
    monkeypatch.setattr(settings, "marketo_base_url", "https://mkto.example")
    monkeypatch.setattr(settings, "marketo_client_id", "scanme-tests")
    return StubMarketoClient()


PAST = "timestamptz '2026-01-02 03:04:05+00'"


async def _db_now() -> datetime:
    async with SessionLocal() as db:
        return (await db.execute(select(func.now()))).scalar_one()


async def _retried(lead_id, *, due: str = PAST, attempts: int = 1) -> datetime:
    """A queued row that already spent `attempts` on transient errors, due at `due`."""
    await _sql(
        f"UPDATE marketo_sync SET attempts = :n, next_attempt_at = {due}, "
        "last_error = 'Marketo http_5xx: Marketo server error' WHERE lead_id = :id",
        n=attempts,
        id=lead_id,
    )
    return (await _row(lead_id)).next_attempt_at


def _after_claim(monkeypatch, statement: str, **params):
    """Run `statement` in the claim's own transaction, right after the claim: something that
    changed between the claim and the run's first re-validation."""
    real = marketo_sync.claim_rows

    async def claim_then_change(db, **kwargs):
        claims = await real(db, **kwargs)
        await db.execute(text(statement), params)
        return claims

    monkeypatch.setattr(marketo_sync, "claim_rows", claim_then_change)


# --- the claim ------------------------------------------------------------------------------ #


async def test_neither_a_fresh_claim_nor_a_stale_reclaim_writes_the_due_time(stub):
    owner = await _owner()
    _, queued = await _queued(owner, stub.fingerprint, "queued.claim@example.com")
    _, stale = await _queued(owner, stub.fingerprint, "stale.claim@example.com")
    due = await _retried(queued)
    await _sql(
        "UPDATE marketo_sync SET state = 'running', claim_token = gen_random_uuid(), "
        "attempts = 2, started_at = now() - interval '1 hour', "
        "next_attempt_at = timestamptz '2025-12-01 00:00:00+00' WHERE lead_id = :id",
        id=stale,
    )
    stale_due = (await _row(stale)).next_attempt_at
    async with SessionLocal() as db, db.begin():
        claims = await marketo_sync.claim_rows(db)
    assert sorted(c.lead_id for c in claims) == sorted([queued, stale])
    assert {c.lead_id: c.attempts for c in claims} == {queued: 2, stale: 3}
    assert (await _row(queued)).next_attempt_at == due
    assert (await _row(stale)).next_attempt_at == stale_due


# --- every refund without a throttle is an exact undo ----------------------------------------- #


REFUNDS = {
    # The call budget is spent before the first call.
    "budget": ("budget", None),
    # The event's settings moved to a new generation after the claim (_check in _prepare).
    "generation": (
        "after_claim",
        "UPDATE event SET marketo_config_generation = marketo_config_generation + 1",
    ),
    # The event switched to a dry run after the claim: a new generation (run_dry's check).
    "dry_run": (
        "after_claim",
        "UPDATE event SET marketo_dry_run = true, "
        "marketo_config_generation = marketo_config_generation + 1",
    ),
    # The lead was edited after the claim: its payload is no longer the one claimed.
    "edited": ("after_claim", "UPDATE lead SET company = 'Edited After Claim Co'"),
}


@pytest.mark.parametrize("path", sorted(REFUNDS))
async def test_a_refund_with_no_throttle_restores_the_attempts_and_the_due_time(
    stub, monkeypatch, path
):
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint, "refund.path@example.com")
    due = await _retried(lead_id, attempts=2)
    kind, statement = REFUNDS[path]
    if kind == "budget":
        stub.before_call = CallBudget(1, None, clock=lambda: 0.0)
        await stub.before_call()  # the window is spent before the run starts
    else:
        _after_claim(monkeypatch, statement)
    run = await _run(stub)
    assert (run.claimed, run.synced, stub.calls) == (1, 0, [])
    row = await _row(lead_id)
    assert (row.state, row.hold_reason, row.claim_token, row.claim_at) == (
        "queued", None, None, None,
    )
    assert (row.attempts, row.next_attempt_at) == (2, due)
    assert row.last_error == "Marketo http_5xx: Marketo server error"  # not overwritten
    assert await _leased() == 0


async def test_a_lease_lost_before_the_upsert_refunds_exactly_then_waits_on_the_new_holder(
    stub,
):
    """Another worker takes the creation lease while the lookup is in flight. The renew before
    the upsert loses it: the row goes back with the attempt and the due time as they were (a
    lost lease is not a wait). The next run finds the lease held, and that wait is the only
    thing that sets a new due time: no later than LEASE_RECHECK from now."""
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint, "lease.lost@example.com")
    due = await _retried(lead_id)

    async def steal():
        await _sql(
            "UPDATE marketo_person SET lease_token = gen_random_uuid(), "
            "lease_expires_at = now() + interval '10 minutes'"
        )

    _wrap(stub, "lookup", before=steal)
    await _run(stub)
    assert stub.calls == ["lookup"]  # the upsert was never sent
    row = await _row(lead_id)
    assert (row.state, row.claim_token, row.attempts, row.next_attempt_at) == (
        "queued", None, 1, due,
    )

    before = await _db_now()
    await _run(stub)
    assert stub.calls == ["lookup"]  # waiting on a lease sends nothing
    row = await _row(lead_id)
    assert (row.state, row.claim_token, row.attempts) == ("queued", None, 1)
    assert before < row.next_attempt_at <= before + marketo_sync.LEASE_RECHECK + timedelta(
        seconds=5
    )


# --- a throttle's refund is the only refund that backs off ------------------------------------ #


@pytest.mark.parametrize(
    ("code", "low", "high"), [("606", 20, 30), ("615", 5, 15), ("607", 3600, 4200)]
)
async def test_a_throttle_refunds_every_held_row_with_its_window_and_keeps_the_attempts(
    stub, code, low, high
):
    owner = await _owner()
    _, hit = await _queued(owner, stub.fingerprint, "throttled.event@example.com")
    _, unreached = await _queued(owner, stub.fingerprint, "unreached.event@example.com")
    await _retried(hit, due="timestamptz '2026-01-01 00:00:00+00'", attempts=1)
    await _retried(unreached, attempts=3)
    stub.fail_next("lookup", MarketoError(code))
    before = await _db_now()
    await _run(stub)  # a throttle ends the run quietly
    after = await _db_now()
    assert stub.calls == ["lookup"]
    for lead_id, attempts in ((hit, 1), (unreached, 3)):
        row = await _row(lead_id)
        assert (row.state, row.claim_token, row.attempts) == ("queued", None, attempts)
        assert before + timedelta(seconds=low) <= row.next_attempt_at
        assert row.next_attempt_at <= after + timedelta(seconds=high)
        assert row.last_error == str(MarketoError(code))
    assert await _leased() == 0



async def test_a_throttle_whose_own_events_give_back_fails_still_backs_off_the_later_events(
    stub, monkeypatch
):
    """Spec §13: on 606/615/607 every row the run still holds goes back with next_attempt_at
    after Marketo's window. Here the give-back of the throttled event's own rows fails (a
    database error in `_Run.event`'s throttle handler). The later event's rows are still rows
    the run held when Marketo throttled it, so they must not come back due inside the window.
    Step 4a guards only the give-back of the later batches, not this one: the error escapes the
    handler as a plain exception and the run gives the rest back with no backoff."""
    owner = await _owner()
    _, first = await _queued(owner, stub.fingerprint, "throttled.first@example.com")
    _, later = await _queued(owner, stub.fingerprint, "throttled.later@example.com")
    await _retried(first, due="now() - interval '2 hours'", attempts=0)
    await _retried(later, due="now() - interval '1 hour'", attempts=0)
    stub.fail_next("lookup", MarketoError("606"))
    real = marketo_sync.release_claim
    backed_off = 0

    async def first_backoff_fails(db, claim, **kwargs):
        nonlocal backed_off
        if kwargs.get("not_before") is not None:
            backed_off += 1
            if backed_off == 1:
                raise ValueError("deadlock detected")
        return await real(db, claim, **kwargs)

    monkeypatch.setattr(marketo_sync, "release_claim", first_backoff_fails)
    before = await _db_now()
    try:
        await _run(stub)
    except ValueError:
        pass  # whether this run raises is the maker's call; the due time below is not
    assert stub.calls == ["lookup"]
    row = await _row(later)
    assert row.state == "queued" and row.attempts == 0
    assert row.next_attempt_at >= before + timedelta(seconds=20), (
        "a row the throttled run held came back due inside Marketo's 606 window"
    )


# --- the event order --------------------------------------------------------------------------- #


async def test_the_event_with_the_oldest_due_row_goes_first_whatever_its_other_rows(
    stub, monkeypatch
):
    """The key is the smallest due time among an event's claimed rows. Event A holds the
    oldest row and the newest; event B's single row sits between them. The budget covers one
    event, so the order decides alone."""
    stub.before_call = CallBudget(3, None)  # lookup, upsert, membership
    owner = await _owner()
    a_event, a_old = await _queued(owner, stub.fingerprint, "a.old@example.com")
    _, a_new = await _queued(owner, stub.fingerprint, "a.new@example.com", event_id=a_event)
    _, b_mid = await _queued(owner, stub.fingerprint, "b.mid@example.com")
    await _retried(a_old, due="now() - interval '3 hours'", attempts=0)
    await _retried(a_new, due="now() - interval '1 minute'", attempts=0)
    b_due = await _retried(b_mid, due="now() - interval '2 hours'", attempts=0)
    run = await _run(stub)
    assert (run.claimed, run.synced) == (3, 2)
    _assert_synced(await _row(a_old))
    _assert_synced(await _row(a_new))
    row = await _row(b_mid)
    assert (row.state, row.attempts, row.next_attempt_at) == ("queued", 0, b_due)


async def test_events_due_at_the_same_time_go_in_event_id_order(stub, monkeypatch):
    stub.before_call = CallBudget(3, None)
    owner = await _owner()
    one_event, one = await _queued(owner, stub.fingerprint, "tie.one@example.com")
    two_event, two = await _queued(owner, stub.fingerprint, "tie.two@example.com")
    for lead_id in (one, two):
        await _retried(lead_id, attempts=0)
    first, second = (one, two) if one_event < two_event else (two, one)
    await _run(stub)
    _assert_synced(await _row(first))
    assert (await _row(second)).state == "queued"


async def test_a_stale_reclaimed_row_keeps_its_place_ahead_of_a_fresher_event(
    stub, monkeypatch
):
    """A worker died holding a row. Its due time is from before that claim, so the stale
    reclaim puts it ahead of an event that fell due later; the fresher event is refunded with
    its due time as it was."""
    stub.before_call = CallBudget(3, None)
    owner = await _owner()
    _, fresh = await _queued(owner, stub.fingerprint, "fresher.event@example.com")
    _, died = await _queued(owner, stub.fingerprint, "worker.died@example.com")
    fresh_due = await _retried(fresh, due="now() - interval '1 hour'", attempts=0)
    await _sql(
        "UPDATE marketo_sync SET state = 'running', claim_token = gen_random_uuid(), "
        "attempts = 1, started_at = now() - interval '2 hours', "
        "next_attempt_at = now() - interval '3 hours' WHERE lead_id = :id",
        id=died,
    )
    await _run(stub)
    _assert_synced(await _row(died))
    row = await _row(fresh)
    assert (row.state, row.attempts, row.next_attempt_at) == ("queued", 0, fresh_due)


async def test_a_budget_refund_keeps_its_place_across_runs_while_fresh_events_arrive(
    stub, monkeypatch
):
    """The row the budget stopped keeps its due time, so a fresher event never overtakes it:
    with a budget of one event per run it is reached on the very next run."""
    clock = [0.0]
    stub.before_call = CallBudget(3, None, clock=lambda: clock[0])
    owner = await _owner()
    _, first = await _queued(owner, stub.fingerprint, "first.due@example.com")
    _, second = await _queued(owner, stub.fingerprint, "second.due@example.com")
    await _retried(first, due="now() - interval '2 hours'", attempts=0)
    second_due = await _retried(second, due="now() - interval '1 hour'", attempts=0)
    await _run(stub)
    _assert_synced(await _row(first))
    assert (await _row(second)).next_attempt_at == second_due
    _, fresh = await _queued(owner, stub.fingerprint, "arrives.later@example.com")
    clock[0] += WINDOW_SECONDS  # the next run has a fresh window
    await _run(stub)
    _assert_synced(await _row(second))
    assert (await _row(fresh)).state == "queued"


async def test_a_faulting_event_falls_behind_by_its_backoff_and_the_other_event_goes_next(
    stub,
):
    """Event A is due first and its lookup raises (a bug, not Marketo). A spends its attempt
    and backs off; B, never reached, is refunded with its due time. Once A is due again it is
    behind B only by its backoff, so B is reached on the next run."""
    owner = await _owner()
    _, a = await _queued(owner, stub.fingerprint, "faults@example.com")
    _, b = await _queued(owner, stub.fingerprint, "waits@example.com")
    await _retried(a, due="now() - interval '2 hours'", attempts=0)
    b_due = await _retried(b, due="now() - interval '1 hour'", attempts=0)
    real = stub.lookup
    seen = []

    async def broken(*args):
        seen.append(args)
        if len(seen) == 1:
            raise RuntimeError("a bug")
        return await real(*args)

    stub.lookup = broken
    before = await _db_now()
    with pytest.raises(RuntimeError, match="a bug"):
        await _run(stub)
    row = await _row(a)
    assert (row.state, row.attempts, row.last_error) == (
        "queued", 1, marketo_sync.UNEXPECTED_ERROR,
    )
    assert row.next_attempt_at >= before + timedelta(seconds=30)  # the backoff of one attempt
    row = await _row(b)
    assert (row.state, row.attempts, row.next_attempt_at) == ("queued", 0, b_due)
    await _run(stub)
    _assert_synced(await _row(b))
    assert (await _row(a)).state == "queued"  # not due yet


# --- the checkpoint is true in memory only once it commits --------------------------------- #


async def test_a_rollback_of_one_checkpoint_keeps_the_committed_sibling_and_requeues_the_other(
    stub, monkeypatch
):
    """Two rows of one event in one upsert call. The first checkpoint (lead id order) commits;
    the second does its writes and rolls back. The first is sent: it stays claimed at
    phase='upserted', and the stale reclaim resumes it with membership only. The second is
    not: it is requeued with its attempt spent, and no lease is left behind."""
    owner = await _owner()
    event_id, x = await _queued(owner, stub.fingerprint, "sibling.x@example.com")
    _, y = await _queued(owner, stub.fingerprint, "sibling.y@example.com", event_id=event_id)
    committed, rolled = sorted([x, y])
    real = marketo_sync._checkpoint_upsert

    async def second_fails(sync, db, push, result):
        done = await real(sync, db, push, result)
        if push.claim.lead_id == rolled:
            raise RuntimeError("commit failed")
        return done

    monkeypatch.setattr(marketo_sync, "_checkpoint_upsert", second_fails)
    with pytest.raises(RuntimeError, match="commit failed"):
        await _run(stub)
    assert stub.calls == ["lookup", "upsert_by_email"]
    kept = await _row(committed)
    assert (kept.state, kept.phase, kept.attempts) == ("running", "upserted", 1)
    assert kept.claim_token is not None and kept.person_id is not None
    back = await _row(rolled)
    assert (back.state, back.phase, back.claim_token, back.attempts) == (
        "queued", None, None, 1,
    )
    assert back.last_error == marketo_sync.UNEXPECTED_ERROR
    assert back.person_id is None
    assert await _leased() == 0

    monkeypatch.setattr(marketo_sync, "_checkpoint_upsert", real)
    await _sql(
        "UPDATE marketo_sync SET started_at = now() - interval '1 hour' WHERE lead_id = :id",
        id=committed,
    )
    await _sql("UPDATE marketo_sync SET next_attempt_at = now() WHERE lead_id = :id", id=rolled)
    stub.calls.clear()
    await _run(stub)
    _assert_synced(await _row(committed))
    row = await _row(rolled)
    assert (row.state, row.phase, row.membership_outcome) == ("synced", "complete", "applied")
    # One upsert, for the rolled-back row; the committed one resumes with membership only.
    assert stub.calls.count("upsert_by_email") + stub.calls.count("update_by_id") == 1
    assert len(stub.people) == 2  # Marketo already had the rolled-back row's person: no copy


# --- the dry-run fault bound ------------------------------------------------------------------ #


async def test_a_dry_run_fault_is_bounded_and_spends_only_the_stale_reclaims(
    stub, monkeypatch
):
    """§13: a dry-run fault that repeats ends `failed` after at most MARKETO_MAX_TRIES stale
    windows. Each fault leaves the row claimed with its due time; each reclaim spends one
    attempt and nothing else does, and a live event behind it is refunded exactly each time."""
    monkeypatch.setattr(settings, "marketo_max_tries", 3)
    owner = await _owner()
    dry_event = await _event(owner, stub.fingerprint, dry_run=True)
    _, dry = await _queued(owner, stub.fingerprint, "dry.fault@example.com", event_id=dry_event)
    _, live = await _queued(owner, stub.fingerprint, "live.behind@example.com")
    dry_due = await _retried(dry, due="now() - interval '2 hours'", attempts=0)
    live_due = await _retried(live, due="now() - interval '1 hour'", attempts=0)

    async def broken(*args, **kwargs):
        raise RuntimeError("a bug")

    monkeypatch.setattr(marketo_sync, "run_dry", broken)
    for attempt in range(1, settings.marketo_max_tries + 1):
        with pytest.raises(RuntimeError):
            await _run(stub, limit=2)
        row = await _row(dry)
        assert (row.state, row.attempts, row.next_attempt_at) == ("running", attempt, dry_due)
        row = await _row(live)
        assert (row.state, row.attempts, row.next_attempt_at) == ("queued", 0, live_due)
        await _sql(
            "UPDATE marketo_sync SET started_at = now() - interval '1 hour' WHERE lead_id = :id",
            id=dry,
        )
    run = await _run(stub, limit=2)
    row = await _row(dry)
    assert (row.state, row.claim_token, row.attempts) == ("failed", None, 3)
    assert row.last_error == marketo_sync.STALE_CLAIM_ERROR
    assert run.synced == 1
    _assert_synced(await _row(live))

