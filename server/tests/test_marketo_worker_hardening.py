"""The sync worker's error paths and scale bounds (spec MKT-1, MKT-3, MKT-4), against
StubMarketoClient. These cover the failure branches the main worker suite does not reach:
the retry budget running out, a transient membership failure, a person deleted in Marketo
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
from app.database import SessionLocal
from app.models import MarketoPerson
from app.worker import sweep_marketo_eligibility
from tests.test_marketo_sync import (
    PROGRAM,
    STATUS,
    _count,
    _edit,
    _event,
    _lead,
    _owner,
    _row,
    _sql,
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


async def test_transient_errors_until_the_tries_run_out_fail_the_row_and_end_the_claims(
    stub, monkeypatch
):
    monkeypatch.setattr(settings, "marketo_max_tries", 2)
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint)
    for attempt in (1, 2):
        stub.fail_next("upsert_by_email", MarketoError("http_5xx"))
        await _run(stub)
        row = await _row(lead_id)
        assert (row.state, row.attempts, row.claim_token) == (
            "queued" if attempt == 1 else "failed", attempt, None,
        )
        assert row.last_error == "Marketo http_5xx: Marketo server error"
        await _due(lead_id)
    assert (row.state, row.phase) == ("failed", None)
    # No email stays behind that Marketo never took, and the failed row is not claimed again.
    assert await _count(MarketoPerson) == 0
    assert (await _run(stub)).claimed == 0


async def test_a_transient_membership_error_keeps_the_upsert_and_resumes_membership_only(stub):
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint)
    stub.fail_next("set_program_status", MarketoError("connection"))
    await _run(stub)
    row = await _row(lead_id)
    assert (row.state, row.phase, row.upsert_outcome, row.attempts) == (
        "queued", "upserted", "created", 1,
    )
    assert row.membership_outcome is None
    assert row.last_error == "Marketo connection: could not reach Marketo"
    await _due(lead_id)
    stub.calls.clear()
    await _run(stub)
    assert stub.calls == ["lookup", "set_program_status"]  # the upsert is never repeated
    _assert_synced(await _row(lead_id))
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
    stub.fail_next("lookup", MarketoError("603"))
    await _run(stub)
    assert stub.calls == ["lookup"]
    for lead_id in (first, second):
        row = await _row(lead_id)
        # A failed lookup is recorded as a failed upsert, so it survives a hold (§13 PR 9).
        assert (row.state, row.claim_token, row.upsert_outcome) == ("failed", None, "failed")
        assert row.last_error == "Marketo 603: access denied: check the API role's permissions"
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
    leads = {}
    for k in range(3):
        event_id = await _event(owner, stub.fingerprint)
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
    assert set(stub.memberships) == {(PROGRAM, p.marketo_lead_id) for p in persons}
    assert set(stub.memberships.values()) == {STATUS}


# --- proposed contract ----------------------------------------------------------------------- #


@pytest.mark.xfail(
    strict=False,
    reason="PROPOSED CONTRACT: an unexpected exception in one event's batch leaves the rows "
    "of events the run never reached claimed ('running', attempt spent) for the 30-minute "
    "stale-claim window; they were never sent, so they could go back like a throttle's.",
)
async def test_proposed_contract_rows_of_unreached_events_go_back_after_an_unexpected_error(
    stub,
):
    owner = await _owner()
    _, first = await _queued(owner, stub.fingerprint, "first@example.com")
    _, second = await _queued(owner, stub.fingerprint, "second@example.com")
    real = stub.lookup
    calls = 0

    async def broken_once(emails):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("database connection lost")  # not a MarketoError
        return await real(emails)

    stub.lookup = broken_once
    with pytest.raises(RuntimeError):
        await _run(stub)
    assert calls == 1  # the second event was never tried
    rows = [await _row(first), await _row(second)]
    untouched = [r for r in rows if r.state == "running"]
    assert len(untouched) <= 1, "the event the run never reached is still claimed"


def _smallest_accepted_lease() -> int:
    for seconds in range(1, 3600):
        try:
            Settings(_env_file=None, marketo_lease_seconds=seconds)
        except ValueError:
            continue
        return seconds
    raise AssertionError("no lease length is accepted")


@pytest.mark.xfail(
    strict=False,
    reason="PROPOSED CONTRACT: at the smallest MARKETO_LEASE_SECONDS the validator accepts "
    "(31), the send path leaves about 1 s for the last check (renewal gives now()+31; the "
    "check needs clock+30 left), so a 1.2 s lock wait sends every row back with no call and no "
    "attempt spent, run after run, with no error recorded.",
)
async def test_proposed_contract_the_smallest_accepted_lease_survives_a_slow_last_check(
    stub, monkeypatch
):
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
