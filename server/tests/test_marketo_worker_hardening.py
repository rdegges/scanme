"""The sync worker's error paths and scale bounds (spec MKT-1, MKT-3, MKT-4), against
StubMarketoClient. These cover the failure branches the main worker suite does not reach:
the retry budget, a transient membership failure, a person deleted in Marketo
between the lookup and the update, malformed answers, an oversized record, a non-retryable
lookup error, and the backoff windows.
"""

import asyncio
import uuid
from datetime import timedelta

import pytest
from sqlalchemy import func, select

from app.config import Settings, settings
from app.core import marketo_sync
from app.core.marketo import MarketoError, UpsertResult
from app.core.marketo_budget import WINDOW_SECONDS, CallBudget
from app.database import SessionLocal
from app.models import Event, MarketoPerson
from app.worker import sweep_marketo_eligibility
from tests.test_marketo_sync import (
    STATUS,
    _count,
    _edit,
    _event,
    _lead,
    _owner,
    _row,
    _sql,
    _state,
)
from tests.test_marketo_worker import (
    _assert_synced,
    _correct,
    _due,
    _person_of,
    _queued,
    _run,
    _wrap,
)


@pytest.fixture
def stub(monkeypatch):
    from app.core.marketo import StubMarketoClient

    monkeypatch.setattr(settings, "marketo_provider", "stub")
    monkeypatch.setattr(settings, "marketo_base_url", "https://mkto.example")
    monkeypatch.setattr(settings, "marketo_client_id", "scanme-tests")
    return StubMarketoClient()


async def _leased() -> int:
    async with SessionLocal() as db:
        return (
            await db.execute(
                select(func.count()).where(MarketoPerson.lease_token.is_not(None))
            )
        ).scalar_one()


# --- the retry budget ------------------------------------------------------------------------ #


async def test_transient_errors_past_the_tries_never_fail_the_row_and_end_each_claim(
    stub, monkeypatch
):
    """MKT-4 amendment: a Marketo-side transient error refunds the attempt, so the attempts
    bound never ends it; each run still ends its claim."""
    monkeypatch.setattr(settings, "marketo_max_tries", 2)
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint)
    for retry in (1, 2, 3, 4):
        stub.fail_next("upsert_by_email", MarketoError("http_5xx"))
        await _run(stub)
        row = await _row(lead_id)
        assert (row.state, row.attempts, row.retries, row.claim_token, row.phase) == (
            "queued", 0, retry, None, None,
        )
        assert row.last_error == "Marketo http_5xx: Marketo server error"
        await _due(lead_id)
    # No email stays behind that Marketo never took.
    assert await _count(MarketoPerson) == 0
    await _run(stub)
    _assert_synced(await _row(lead_id))
    assert (await _row(lead_id)).retries == 0


async def test_a_transient_membership_error_keeps_the_upsert_and_resumes_membership_only(stub):
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint)
    stub.fail_next("set_program_status", MarketoError("connection"))
    await _run(stub)
    row = await _row(lead_id)
    # The upsert checkpoint started the errors in a row again; the membership error is one.
    assert (row.state, row.phase, row.upsert_outcome, row.attempts, row.retries) == (
        "queued", "upserted", "created", 0, 1,
    )
    assert row.membership_outcome is None
    assert row.last_error == "Marketo connection: could not reach Marketo"
    for retry in (2, 3):
        await _due(lead_id)
        stub.calls.clear()
        stub.fail_next("set_program_status", MarketoError("http_5xx"))
        await _run(stub)
        assert stub.calls == ["lookup", "set_program_status"]  # the upsert is never repeated
        row = await _row(lead_id)
        assert (row.state, row.phase, row.attempts, row.retries) == (
            "queued", "upserted", 0, retry,
        )
    await _due(lead_id)
    stub.calls.clear()
    await _run(stub)
    assert stub.calls == ["lookup", "set_program_status"]
    _assert_synced(await _row(lead_id))
    assert (await _row(lead_id)).retries == 0
    assert len(stub.people) == 1


# --- answers the worker must not trust ------------------------------------------------------- #


async def test_a_person_deleted_in_marketo_after_the_lookup_resolves_again_by_email(stub):
    """1004 from update_by_id: the bound id is gone. The row forgets it and the next run
    creates the person again by email, so the lead is never left bound to a dead id."""
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint)
    await _run(stub)
    old_id = (await _person_of(lead_id)).marketo_lead_id
    await _edit(lead_id, company="Renamed Co")
    await sweep_marketo_eligibility({})

    async def delete_in_marketo():
        stub.people.pop(old_id)

    _wrap(stub, "update_by_id", before=delete_in_marketo)
    stub.calls.clear()
    await _run(stub)
    assert stub.calls == ["lookup", "update_by_id"]
    row = await _row(lead_id)
    assert (row.state, row.claim_token) == ("queued", None)
    person = await _person_of(lead_id)
    assert person.marketo_lead_id is None and person.lease_token is None
    await _due(lead_id)
    stub.calls.clear()
    await _run(stub)
    assert stub.calls == ["lookup", "upsert_by_email", "set_program_status"]
    _assert_synced(await _row(lead_id))
    new_id = (await _person_of(lead_id)).marketo_lead_id
    assert new_id not in (None, old_id)
    assert stub.people[new_id]["company"] == "Renamed Co"


async def test_an_upsert_answer_with_a_missing_result_fails_the_row_and_keeps_no_person(stub):
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint)
    real = stub.upsert_by_email

    async def short(records):
        await real(records)
        return []  # Marketo took the record, but the answer does not say so

    stub.upsert_by_email = short
    await _run(stub)
    row = await _row(lead_id)
    assert (row.state, row.upsert_outcome, row.claim_token) == ("failed", "failed", None)
    assert row.last_error == "Marketo malformed: response not understood"
    assert stub.calls == ["lookup", "upsert_by_email"]  # never membership on a guess
    assert await _count(MarketoPerson) == 0


async def test_an_update_answered_for_another_id_never_rebinds_the_person(stub):
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint)
    await _run(stub)
    before = await _person_of(lead_id)
    await _edit(lead_id, company="Renamed Co")
    await sweep_marketo_eligibility({})
    real = stub.update_by_id

    async def other_id(records):
        await real(records)
        return [UpsertResult(status="updated", lead_id=before.marketo_lead_id + 99)]

    stub.update_by_id = other_id
    stub.calls.clear()
    await _run(stub)
    assert stub.calls == ["lookup", "update_by_id"]
    row = await _row(lead_id)
    assert (row.state, row.upsert_outcome) == ("failed", "failed")
    assert row.last_error == "Marketo malformed: response not understood"
    after = await _person_of(lead_id)
    assert (after.id, after.marketo_lead_id, after.lease_token) == (
        before.id, before.marketo_lead_id, None,
    )


async def test_an_oversized_record_fails_alone_before_any_upsert(stub, monkeypatch):
    monkeypatch.setattr(settings, "marketo_field_conference_notes", "conferenceNotes")
    # The notes cap keeps every real record far below the request limit; lift it past what
    # its setting allows so that the size guard behind it is still exercised.
    monkeypatch.setattr(settings, "marketo_conference_notes_max_bytes", 2 * 1024 * 1024)
    owner = await _owner()
    event_id = await _event(owner, stub.fingerprint)
    big = await _lead(event_id, owner, email="big@example.com", notes="x" * (950 * 1024))
    small = await _lead(event_id, owner, email="small@example.com")
    await sweep_marketo_eligibility({})
    await _run(stub)
    row = await _row(big)
    assert (row.state, row.upsert_outcome, row.last_error) == (
        "failed", "failed", marketo_sync.RECORD_TOO_LARGE,
    )
    _assert_synced(await _row(small))
    # The big record never reached Marketo, and nothing of it is kept as a person.
    assert [p["email"] for p in stub.people.values()] == ["small@example.com"]
    async with SessionLocal() as db:
        emails = set((await db.execute(select(MarketoPerson.email_lower))).scalars())
    assert emails == {"small@example.com"}


async def test_a_non_retryable_lookup_error_fails_the_batch_with_no_write(stub):
    owner = await _owner()
    event_id, first = await _queued(owner, stub.fingerprint)
    second = await _lead(event_id, owner, email="second@example.com")
    await sweep_marketo_eligibility({})
    stub.fail_next("lookup", MarketoError("1003"))
    await _run(stub)
    assert stub.calls == ["lookup"]
    for lead_id in (first, second):
        row = await _row(lead_id)
        # A failed lookup is recorded as a failed upsert, so it survives a hold (§13 PR 9).
        assert (row.state, row.claim_token, row.upsert_outcome) == ("failed", None, "failed")
        assert row.last_error == "Marketo 1003: invalid data"
    assert await _count(MarketoPerson) == 0 and stub.people == {}


# --- branches between the claim and the call ---------------------------------------------- #


async def test_a_claimed_row_whose_payload_is_already_sent_finishes_with_no_call(stub):
    """A change Marketo cannot see (updated_at only) is claimed, found covered by what was
    sent, and finished: no call, attempts back to 0."""
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint)
    await _run(stub)
    sent = await _row(lead_id)
    await _sql(
        "UPDATE marketo_sync SET state = 'queued', next_attempt_at = now() WHERE lead_id = :id",
        id=lead_id,
    )
    stub.calls.clear()
    run = await _run(stub)
    assert (run.claimed, stub.calls) == (1, [])
    row = await _row(lead_id)
    assert (row.state, row.attempts, row.claim_token) == ("synced", 0, None)
    assert row.sent_payload_digest == sent.sent_payload_digest


async def test_an_edit_between_the_claim_and_the_first_check_goes_back_unsent(
    stub, monkeypatch
):
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint)
    real = marketo_sync._Run.event

    async def edit_first(self, claims):
        await _edit(lead_id, company="Edited After Claim")
        return await real(self, claims)

    monkeypatch.setattr(marketo_sync._Run, "event", edit_first)
    await _run(stub)
    assert stub.calls == []  # the claimed snapshot is no longer the lead: nothing is sent
    row = await _row(lead_id)
    assert (row.state, row.attempts, row.claim_token) == ("queued", 0, None)
    monkeypatch.setattr(marketo_sync._Run, "event", real)
    await _run(stub)
    _assert_synced(await _row(lead_id))
    assert stub.people[(await _person_of(lead_id)).marketo_lead_id]["company"] == (
        "Edited After Claim"
    )


async def test_a_bound_person_unsubscribed_in_marketo_holds_before_the_update(stub):
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint)
    await _run(stub)
    marketo_id = (await _person_of(lead_id)).marketo_lead_id
    stub.people[marketo_id]["unsubscribed"] = True
    await _edit(lead_id, company="Renamed Co")
    await sweep_marketo_eligibility({})
    stub.calls.clear()
    await _run(stub)
    assert stub.calls == ["lookup"]
    row = await _row(lead_id)
    assert (row.state, row.hold_reason, row.claim_token) == ("held", "marketo_suppressed", None)
    assert stub.people[marketo_id]["company"] == "Fictional Co"
    assert (await _person_of(lead_id)).lease_token is None


async def test_an_email_recorded_by_another_person_during_a_move_holds_a_collision(stub):
    """A correction moves the person by id; while the call is in flight another person is
    recorded with the new email. The checkpoint cannot take that email: the row holds
    `marketo_person_collision` as changed during the send, and the person keeps its old
    email and binding."""
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint, "old.mail@example.com")
    await _run(stub)
    person = await _person_of(lead_id)
    await _correct(owner, lead_id, "new.mail@example.com")
    await sweep_marketo_eligibility({})

    async def record_new_email():
        await _sql(
            "INSERT INTO marketo_person (id, connection_id, email_lower, created_at, updated_at)"
            " VALUES (:id, :c, 'new.mail@example.com', now(), now())",
            id=uuid.uuid4(), c=person.connection_id,
        )

    _wrap(stub, "update_by_id", before=record_new_email)
    stub.calls.clear()
    await _run(stub)
    assert stub.calls == ["lookup", "update_by_id"]
    row = await _row(lead_id)
    assert (row.state, row.hold_reason, row.last_error) == (
        "held", "marketo_person_collision", marketo_sync.CHANGED_DURING_SEND,
    )
    after = await _person_of(lead_id)
    assert (after.id, after.email_lower, after.marketo_lead_id, after.lease_token) == (
        person.id, "old.mail@example.com", person.marketo_lead_id, None,
    )


async def test_two_leads_of_one_batch_with_one_email_share_one_person(stub):
    """Two leads of one event whose emails differ only in case: one person, one push per
    person per run. The second waits for the first (a new person, then a bound one) and
    then binds to the same person; Marketo never gets two."""
    owner = await _owner()
    event_id = await _event(owner, stub.fingerprint)
    first = await _lead(event_id, owner, email="Same.Person@example.com")
    second = await _lead(event_id, owner, email="same.person@example.com")
    await sweep_marketo_eligibility({})
    for _ in range(2):  # the first write, then an edit of both (the bound person)
        for _ in range(3):
            await _run(stub)
            await _due(first, second)
        rows = [await _row(first), await _row(second)]
        assert [r.state for r in rows] == ["synced", "synced"]
        assert rows[0].person_id == rows[1].person_id
        assert len(stub.people) == 1
        await _edit(first, company="Both Renamed")
        await _edit(second, company="Both Renamed")
        await sweep_marketo_eligibility({})
    assert await _count(MarketoPerson) == 1 and await _leased() == 0


# --- backoff windows ------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("code", "attempts", "low", "high"),
    [
        ("606", 3, 20, 30),
        ("615", 3, 5, 15),
        ("607", 3, 3600, 4200),
        ("http_5xx", 0, 30, 45),
        ("http_5xx", 1, 30, 45),
        ("http_5xx", 3, 120, 135),
        ("timeout", 50, 900, 915),  # capped: no overflow, no hour-long wait for a transient
    ],
)
def test_backoff_stays_inside_its_window(code, attempts, low, high):
    for _ in range(200):
        wait = marketo_sync.backoff(MarketoError(code), attempts)
        assert timedelta(seconds=low) <= wait <= timedelta(seconds=high)


# --- scale ----------------------------------------------------------------------------------- #


async def test_a_full_claim_batch_of_one_event_costs_three_calls(stub):
    """Calls are per batch, not per lead: 100 leads of one event are one lookup, one upsert,
    and one membership call. The 101st waits for the next run."""
    owner = await _owner()
    event_id = await _event(owner, stub.fingerprint)
    for n in range(marketo_sync.CLAIM_BATCH + 1):
        await _lead(event_id, owner, email=f"scale{n:03d}@example.com")
    await sweep_marketo_eligibility({})
    run = await _run(stub)
    assert stub.calls == ["lookup", "upsert_by_email", "set_program_status"]
    assert (run.claimed, run.synced, run.calls) == (100, 100, 3)
    assert await _leased() == 0
    stub.calls.clear()
    run = await _run(stub)
    assert (run.claimed, run.synced) == (1, 1)


async def test_three_concurrent_runs_converge_to_one_person_per_email(stub):
    """Three workers at once over three events that share every email: each email is one
    lead per event, so first writes, bound writes, and leases contend. No run deadlocks or
    raises; every row ends synced; Marketo and scanme each hold one person per email."""
    owner = await _owner()
    emails = [f"shared{n:02d}@example.com" for n in range(15)]
    leads, programs = {}, set()
    for k in range(3):
        event_id = await _event(owner, stub.fingerprint)
        async with SessionLocal() as db:
            programs.add((await db.get(Event, event_id)).marketo_program_id)
        for i in range(len(emails)):
            email = emails[(i + 5 * k) % len(emails)]
            leads[await _lead(event_id, owner, email=email)] = email
    await sweep_marketo_eligibility({})
    for _ in range(15):
        await asyncio.wait_for(asyncio.gather(*(_run(stub) for _ in range(3))), timeout=60)
        rows = {lead_id: await _row(lead_id) for lead_id in leads}
        if all(r.state == "synced" for r in rows.values()):
            break
        assert {r.state for r in rows.values()} <= {"synced", "queued", "running"}, {
            (r.state, r.hold_reason, r.last_error) for r in rows.values()
        }
        await _due(*leads)  # a lease wait has passed
    assert all(r.state == "synced" for r in rows.values()), {
        (r.state, r.hold_reason, r.last_error) for r in rows.values()
    }
    assert sorted(p["email"] for p in stub.people.values()) == emails
    async with SessionLocal() as db:
        persons = (await db.execute(select(MarketoPerson))).scalars().all()
    assert sorted(p.email_lower for p in persons) == emails
    assert all(p.marketo_lead_id is not None and p.lease_token is None for p in persons)
    by_id = {p.id: p for p in persons}
    for lead_id, row in rows.items():
        assert by_id[row.person_id].email_lower == leads[lead_id]
    # One program per event, and every email has a lead in every event.
    assert set(stub.memberships) == {
        (program, p.marketo_lead_id) for program in programs for p in persons
    }
    assert set(stub.memberships.values()) == {STATUS}


async def test_a_lease_whose_renewal_met_a_locked_person_goes_back_with_its_row(stub):
    """The renewal before a call never waits: a person another transaction holds (a concurrent
    run's lookup or checkpoint) counts as lost for this run. The lease is still this run's
    token, so the row's run must give it back; left behind, it keeps every other row of that
    person waiting until it expires, and the next runs cannot sync them."""
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint)
    await _run(stub)
    person_id = (await _person_of(lead_id)).id
    await _edit(lead_id, company="Renamed Co")
    await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("queued", None)

    async def another_transaction_holds_the_person():
        db = SessionLocal()
        await db.begin()
        await db.execute(
            select(MarketoPerson.id).where(MarketoPerson.id == person_id).with_for_update()
        )

        async def release():
            await asyncio.sleep(0.2)
            await db.commit()
            await db.close()

        # Holds the row through the upsert's renewal; released while the run gives the lease back.
        stub.releasing = asyncio.create_task(release())

    _wrap(stub, "lookup", after=another_transaction_holds_the_person)
    stub.calls.clear()
    await _run(stub)
    await stub.releasing
    del stub.lookup  # back to the class's lookup, which no longer holds the person
    assert stub.calls == ["lookup"]  # the update was never sent
    assert await _state(lead_id) == ("queued", None)
    assert await _leased() == 0
    await _run(stub)
    _assert_synced(await _row(lead_id), outcome="updated", membership="already_at_or_past")
    assert stub.people[(await _person_of(lead_id)).marketo_lead_id]["company"] == "Renamed Co"




# --- an unexpected fault ends the run (spec §13 PR 9) ----------------------------------------- #


def _break_once(stub, operation, *, after_marketo: bool = False):
    """The first call of `operation` raises a non-Marketo error (a bug, a lost connection),
    before Marketo saw the call, or after Marketo took it when `after_marketo`."""
    real = getattr(stub, operation)
    seen = []

    async def broken(*args):
        seen.append(operation)
        if len(seen) == 1 and not after_marketo:
            raise RuntimeError("database connection lost")
        result = await real(*args)
        if len(seen) == 1:
            raise RuntimeError("database connection lost")
        return result

    setattr(stub, operation, broken)
    return seen


async def test_an_unexpected_error_spends_its_events_attempt_and_refunds_the_unreached_event(
    stub,
):
    """Two events: the first one's lookup raises, the second is never reached. The first
    row spends its attempt and backs off with a fixed error; the second goes back with no
    attempt spent. No lease is kept. The next run syncs only the second; once the first is
    due again, a run syncs it."""
    owner = await _owner()
    _, first = await _queued(owner, stub.fingerprint, "first@example.com")
    _, second = await _queued(owner, stub.fingerprint, "second@example.com")
    seen = _break_once(stub, "lookup")
    with pytest.raises(RuntimeError):
        await _run(stub)
    assert seen == ["lookup"]  # the second event was never tried
    async with SessionLocal() as db:
        db_now = (await db.execute(select(func.now()))).scalar_one()
    row = await _row(first)
    assert (row.state, row.claim_token, row.attempts, row.phase) == ("queued", None, 1, None)
    assert row.last_error == "unexpected_error" and row.next_attempt_at > db_now
    row = await _row(second)
    assert (row.state, row.claim_token, row.attempts, row.phase) == ("queued", None, 0, None)
    assert await _leased() == 0
    assert stub.people == {}
    await _run(stub)
    _assert_synced(await _row(second))
    assert await _state(first) == ("queued", None)
    await _due(first)
    await _run(stub)
    _assert_synced(await _row(first))
    assert len(stub.people) == 2


async def test_an_unexpected_error_after_marketo_took_the_upsert_resends_without_a_duplicate(
    stub,
):
    """The upsert reached Marketo but the run broke before its checkpoint: the row is not
    marked sent, so it goes back; the next run finds the person by email and updates it."""
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint)
    _break_once(stub, "upsert_by_email", after_marketo=True)
    with pytest.raises(RuntimeError):
        await _run(stub)
    row = await _row(lead_id)
    assert (row.state, row.claim_token, row.attempts) == ("queued", None, 1)
    assert await _leased() == 0
    assert len(stub.people) == 1  # Marketo has it
    await _due(lead_id)
    await _run(stub)
    row = await _row(lead_id)
    assert (row.state, row.phase, row.membership_outcome) == ("synced", "complete", "applied")
    assert len(stub.people) == 1
    assert (await _person_of(lead_id)).marketo_lead_id == next(iter(stub.people))


async def test_an_unexpected_error_after_the_upsert_keeps_the_claim_for_a_membership_resume(
    stub,
):
    """A row Marketo already took stays claimed; the stale reclaim resumes it at membership,
    and the upsert is never sent twice."""
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint)
    _break_once(stub, "set_program_status")
    with pytest.raises(RuntimeError):
        await _run(stub)
    row = await _row(lead_id)
    assert (row.state, row.phase, row.upsert_outcome) == ("running", "upserted", "created")
    assert (await _run(stub)).claimed == 0  # the claim is still fresh
    await _sql(
        "UPDATE marketo_sync SET started_at = now() - interval '1 hour' WHERE lead_id = :id",
        id=lead_id,
    )
    stub.calls.clear()
    await _run(stub)
    assert stub.calls == ["lookup", "set_program_status"]
    _assert_synced(await _row(lead_id))
    assert len(stub.people) == 1


async def test_a_give_back_that_fails_logs_the_class_only_and_raises_the_runs_own_error(
    stub, monkeypatch, caplog
):
    # The test session's alembic upgrade (fileConfig) disables loggers that already exist,
    # this one included; without this line caplog sees nothing and the test proves nothing.
    monkeypatch.setattr(marketo_sync.logger, "disabled", False)
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint, "zq.sentinel@sentinel-qz.example")
    real = stub.lookup

    async def broken(emails):
        async def refuse(*args, **kwargs):
            raise ValueError("duplicate key: zq.sentinel@sentinel-qz.example")

        monkeypatch.setattr(marketo_sync, "_finish", refuse)
        await real(emails)
        raise RuntimeError("the run's own fault")

    stub.lookup = broken
    with caplog.at_level("ERROR"), pytest.raises(RuntimeError, match="the run's own fault"):
        await _run(stub)
    assert "rows not given back (ValueError)" in caplog.text
    assert "sentinel" not in caplog.text.lower()
    # Nothing was written for it: the row stays claimed until the stale reclaim.
    assert (await _row(lead_id)).state == "running"


async def test_a_failed_give_back_of_unreached_events_is_logged_and_the_runs_error_raised(
    stub, monkeypatch, caplog
):
    monkeypatch.setattr(marketo_sync.logger, "disabled", False)  # see the test above
    owner = await _owner()
    _, first = await _queued(owner, stub.fingerprint, "first@example.com")
    _, second = await _queued(owner, stub.fingerprint, "second@example.com")
    _break_once(stub, "lookup")

    async def refuse(self, claims, error):
        raise ValueError("deadlock detected: second@example.com")

    monkeypatch.setattr(marketo_sync._Run, "give_back", refuse)
    with caplog.at_level("ERROR"), pytest.raises(RuntimeError, match="connection lost"):
        await _run(stub)
    assert "rows not given back (ValueError)" in caplog.text
    assert "@example.com" not in caplog.text
    states = sorted([(await _row(first)).state, (await _row(second)).state])
    assert states == ["queued", "running"]  # the reached event went back; the other waits


# --- failures and holds after the rework (spec §13 PR 9) -------------------------------------- #


async def test_a_failed_lookup_is_sent_again_after_the_lead_changes(stub):
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint)
    stub.fail_next("lookup", MarketoError("1003"))
    await _run(stub)
    assert (await _state(lead_id)) == ("failed", None)
    await _edit(lead_id, company="Edited Co")
    await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("queued", None)
    await _run(stub)
    _assert_synced(await _row(lead_id))


async def test_a_comma_email_failure_survives_a_hold_and_a_correction_sends_it(stub):
    owner = await _owner()
    event_id = await _event(owner, stub.fingerprint)
    lead_id = await _lead(event_id, owner, email="last,first@example.com")
    await sweep_marketo_eligibility({})
    real = stub.lookup

    async def like_the_live_client(emails):
        if any("," in e for e in emails):
            raise ValueError("an email with a comma cannot be looked up")
        return await real(emails)

    stub.lookup = like_the_live_client
    await _run(stub)
    row = await _row(lead_id)
    assert (row.state, row.upsert_outcome) == ("failed", "failed")
    await _sql("UPDATE event SET marketo_enabled = false WHERE id = :id", id=event_id)
    await sweep_marketo_eligibility({})
    await _sql("UPDATE event SET marketo_enabled = true WHERE id = :id", id=event_id)
    await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("failed", None)
    assert stub.calls == []
    await _correct(owner, lead_id, "first.last@example.com")
    await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("queued", None)
    await _run(stub)
    _assert_synced(await _row(lead_id))
    assert [p["email"] for p in stub.people.values()] == ["first.last@example.com"]


async def test_a_transient_lookup_failure_on_the_last_try_never_fails_the_row(
    stub, monkeypatch
):
    monkeypatch.setattr(settings, "marketo_max_tries", 1)
    owner = await _owner()
    event_id, lead_id = await _queued(owner, stub.fingerprint)
    stub.fail_next("lookup", MarketoError("http_5xx"))
    await _run(stub)
    assert await _state(lead_id) == ("queued", None)
    assert ((await _row(lead_id)).attempts, (await _row(lead_id)).retries) == (0, 1)
    await _sql("UPDATE event SET marketo_enabled = false WHERE id = :id", id=event_id)
    await sweep_marketo_eligibility({})
    await _sql("UPDATE event SET marketo_enabled = true WHERE id = :id", id=event_id)
    await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("queued", None)
    await _run(stub)
    _assert_synced(await _row(lead_id))


async def test_an_unconfirmed_binding_hold_lifts_on_a_gate_hold_and_resumes_by_id(stub):
    """The owner ruling's way out of a worker hold: a gate hold (event off, then on) queues
    the row again. While Marketo still does not return the id for the email it holds again
    with no write; once it does, the row updates the same person by id."""
    owner = await _owner()
    event_id, lead_id = await _queued(owner, stub.fingerprint)
    await _run(stub)
    bound = (await _person_of(lead_id)).marketo_lead_id
    stub.people[bound]["email"] = "changed.in.marketo@example.com"
    await _edit(lead_id, company="Edited Co")
    await sweep_marketo_eligibility({})
    await _run(stub)
    assert await _state(lead_id) == ("held", "marketo_ambiguous")

    async def gate_hold():
        await _sql("UPDATE event SET marketo_enabled = false WHERE id = :id", id=event_id)
        await sweep_marketo_eligibility({})
        await _sql("UPDATE event SET marketo_enabled = true WHERE id = :id", id=event_id)
        await sweep_marketo_eligibility({})

    await gate_hold()
    assert await _state(lead_id) == ("queued", None)
    stub.calls.clear()
    await _run(stub)
    assert stub.calls == ["lookup"]
    assert await _state(lead_id) == ("held", "marketo_ambiguous")
    stub.people[bound]["email"] = "pat.lane@example.com"  # fixed in Marketo
    await gate_hold()
    stub.calls.clear()
    await _run(stub)
    assert stub.calls == ["lookup", "update_by_id", "set_program_status"]
    # Membership was applied by the first run, so Marketo reports it already there.
    _assert_synced(await _row(lead_id), outcome="updated", membership="already_at_or_past")
    assert (await _person_of(lead_id)).marketo_lead_id == bound
    assert stub.people[bound]["company"] == "Edited Co"
    assert len(stub.people) == 1


# --- the lease bound (spec §13 PR 9) ---------------------------------------------------------- #


def _smallest_accepted_lease() -> int:
    """Searched, not hard-coded, so the test follows the validator if its bound moves."""
    for seconds in range(1, 3600):
        try:
            Settings(_env_file=None, marketo_lease_seconds=seconds)
        except ValueError:
            continue
        return seconds
    raise AssertionError("no lease length is accepted")


async def test_the_smallest_accepted_lease_survives_a_slow_last_check(stub, monkeypatch):
    monkeypatch.setattr(settings, "marketo_lease_seconds", _smallest_accepted_lease())
    real = marketo_sync._identity_holds

    async def slow(*args, **kwargs):
        await asyncio.sleep(1.2)  # a short lock wait inside the last check before a call
        return await real(*args, **kwargs)

    monkeypatch.setattr(marketo_sync, "_identity_holds", slow)
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint)
    for _ in range(3):
        await _run(stub)
        await _due(lead_id)
    row = await _row(lead_id)
    assert stub.calls, "three runs made no Marketo call"
    assert row.state == "synced"



async def test_a_move_to_an_email_only_marketo_knows_holds_a_collision_with_no_write(stub):
    """A bound lead corrected to an email that another Marketo person owns (unknown to
    scanme): the lookup shows the other id, so the row holds and nothing is written.
    use_existing_person() then binds it to that person, and the next run writes that one."""
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint, "mover@example.com")
    await _run(stub)
    old = (await _person_of(lead_id)).marketo_lead_id
    other_id = stub.add_person("taken@example.com").id
    await _correct(owner, lead_id, "taken@example.com")
    await sweep_marketo_eligibility({})
    stub.calls.clear()
    await _run(stub)
    assert stub.calls == ["lookup"]
    assert await _state(lead_id) == ("held", "marketo_person_collision")
    assert stub.people[old]["email"] == "mover@example.com"  # never moved
    async with SessionLocal() as db, db.begin():
        assert await marketo_sync.use_existing_person(db, lead_id=lead_id) is True
    stub.calls.clear()
    await _run(stub)
    # Recorded by email only, so it is written by email; it must land on that same person.
    assert stub.calls[0] == "lookup" and stub.calls[-1] == "set_program_status"
    assert (await _person_of(lead_id)).marketo_lead_id == other_id
    assert (await _row(lead_id)).state == "synced"
    assert stub.people[old]["email"] == "mover@example.com"
    assert len(stub.people) == 2


# --- third gate: the order of a run's events, and the dry-run fault path (spec §13 PR 9) ---- #


async def test_a_due_retried_row_is_reached_while_fresh_events_keep_arriving(stub, monkeypatch):
    """Liveness. Each run's call budget covers one event, and a fresh event arrives before
    every run. A row that spent one attempt on a transient error and has been due the longest
    must be reached within a few runs; the run must not put it behind every newer event. A
    budget stop refunds its attempt, so a fewest-attempts-first order never lets it catch up."""
    clock = [0.0]
    stub.before_call = CallBudget(3, None, clock=lambda: clock[0])  # lookup, upsert, membership
    owner = await _owner()
    _, old = await _queued(owner, stub.fingerprint, "old.retry@example.com")
    await _sql(
        "UPDATE marketo_sync SET attempts = 1, next_attempt_at = now() - interval '1 hour', "
        "last_error = 'Marketo http_5xx: Marketo server error' WHERE lead_id = :id",
        id=old,
    )
    for n in range(4):
        await _queued(owner, stub.fingerprint, f"fresh{n}@example.com")
        clock[0] += WINDOW_SECONDS  # a fresh window for each run
        assert (await _run(stub)).synced == 1  # the budget covers exactly one event
        if (await _row(old)).state == "synced":
            break
    _assert_synced(await _row(old))


async def test_a_dry_run_event_that_faults_on_every_run_ends_failed_after_the_tries(
    stub, monkeypatch
):
    """The documented dry-run fault path: the rows stay claimed, the stale reclaim retries them
    and spends the attempt, so a fault that repeats is bounded by MARKETO_MAX_TRIES."""
    monkeypatch.setattr(settings, "marketo_max_tries", 2)
    owner = await _owner()
    event_id = await _event(owner, stub.fingerprint, dry_run=True)
    _, lead_id = await _queued(owner, stub.fingerprint, event_id=event_id)

    async def broken(*args, **kwargs):
        raise RuntimeError("a bug")

    monkeypatch.setattr(marketo_sync, "run_dry", broken)
    for _ in range(settings.marketo_max_tries):
        with pytest.raises(RuntimeError):
            await _run(stub)
        row = await _row(lead_id)
        assert (row.state, row.claim_token is not None) == ("running", True)
        await _sql(
            "UPDATE marketo_sync SET started_at = now() - interval '1 hour' WHERE lead_id = :id",
            id=lead_id,
        )
    assert (await _run(stub)).claimed == 0
    row = await _row(lead_id)
    assert (row.state, row.claim_token, row.attempts) == ("failed", None, 2)
    assert row.last_error == marketo_sync.STALE_CLAIM_ERROR
    assert stub.calls == []  # a dry run never reaches Marketo


async def test_a_fault_on_a_membership_resume_spends_the_attempt_and_resumes_without_an_upsert(
    stub,
):
    """A row at phase='upserted' is not sent by this run (`sent` is False), so a fault in its
    lookup requeues it with the attempt spent; the upsert still stands, and the next run
    resumes at membership."""
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint)
    stub.fail_next("set_program_status", MarketoError("connection"))
    await _run(stub)
    assert (await _row(lead_id)).phase == "upserted"
    await _due(lead_id)
    _break_once(stub, "lookup")
    with pytest.raises(RuntimeError):
        await _run(stub)
    row = await _row(lead_id)
    # The connection error refunded its attempt; the fault spends one and ends the errors in a
    # row.
    assert (row.state, row.phase, row.attempts, row.retries, row.claim_token) == (
        "queued", "upserted", 1, 0, None,
    )
    assert row.last_error == "unexpected_error"
    assert await _leased() == 0
    await _due(lead_id)
    stub.calls.clear()
    await _run(stub)
    assert stub.calls == ["lookup", "set_program_status"]
    _assert_synced(await _row(lead_id))
    assert len(stub.people) == 1
