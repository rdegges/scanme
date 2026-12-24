"""The Marketo sync worker (spec MKT-1, MKT-3, MKT-4) against StubMarketoClient.

Every run here goes through `marketo_sync.sync_marketo_leads`, the function the cron calls, with
a stub whose person store plays Marketo. A test that needs something to happen while a call is
in flight wraps that stub operation; a test that needs two workers runs two of them at once,
each with its own transactions, and holds one inside a call until the other has finished.
"""

import asyncio
import logging
import time
from datetime import timedelta

import pytest
from sqlalchemy import event as sa_event
from sqlalchemy import func, select, text

from app.config import Settings, settings
from app.core import consent, marketo_sync
from app.core import leads as lead_ops
from app.core.marketo import (
    MarketoError,
    MembershipResult,
    StubMarketoClient,
    connection_fingerprint,
)
from app.core.marketo_budget import CallBudget
from app.database import SessionLocal, engine
from app.deps import CurrentUser
from app.models import AdminActivity, Event, ExtractionJob, Lead, MarketoPerson, MarketoSync
from app.worker import sweep_marketo_backstop, sweep_marketo_eligibility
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
    _state,
)

SENTINEL_EMAIL = "zq.sentinel+worker@sentinel-qz.example"
SENTINEL_COMPANY = "Sentinelqz Worker Corp"


@pytest.fixture
def marketo_on(monkeypatch):
    monkeypatch.setattr(settings, "marketo_provider", "stub")
    monkeypatch.setattr(settings, "marketo_base_url", "https://mkto.example")
    monkeypatch.setattr(settings, "marketo_client_id", "scanme-tests")
    return connection_fingerprint(settings)


@pytest.fixture
def stub(marketo_on):
    return StubMarketoClient()


async def _run(client, **kwargs):
    async with SessionLocal() as db, db.begin():
        connection = await marketo_sync.register_connection(db)
    return await marketo_sync.sync_marketo_leads(client, connection, **kwargs)


async def _queued(owner, fp, email="pat.lane@example.com", *, event_id=None, **lead):
    if event_id is None:
        event_id = await _event(owner, fp)
    lead_id = await _lead(event_id, owner, email=email, **lead)
    await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("queued", None)
    return event_id, lead_id


async def _person_of(lead_id) -> MarketoPerson | None:
    async with SessionLocal() as db:
        return (
            await db.execute(
                select(MarketoPerson)
                .join(MarketoSync, MarketoSync.person_id == MarketoPerson.id)
                .where(MarketoSync.lead_id == lead_id)
            )
        ).scalar_one_or_none()


async def _due(*lead_ids):
    """Make rows due now (a deferral or backoff has passed)."""
    for lead_id in lead_ids:
        await _sql(
            "UPDATE marketo_sync SET next_attempt_at = now() WHERE lead_id = :id", id=lead_id
        )


def _wrap(client, operation, *, before=None, after=None):
    """Run `before` as the call starts and `after` once Marketo has answered, while the worker
    still waits for the result: something that happens during the call."""
    real = getattr(client, operation)

    async def wrapped(*args):
        if before is not None:
            await before()
        result = await real(*args)
        if after is not None:
            await after()
        return result

    setattr(client, operation, wrapped)


class _Gate:
    """Holds the first call of one operation until released."""

    def __init__(self, client, operation):
        self.entered, self.release, self.used = asyncio.Event(), asyncio.Event(), False

        async def hold():
            if not self.used:
                self.used = True
                self.entered.set()
                await self.release.wait()

        _wrap(client, operation, before=hold)

    async def wait_entered(self):
        await asyncio.wait_for(self.entered.wait(), timeout=20)


def _assert_synced(row, *, outcome="created", membership="applied"):
    assert (row.state, row.hold_reason, row.phase) == ("synced", None, "complete")
    assert (row.upsert_outcome, row.membership_outcome) == (outcome, membership)
    assert (row.sent_mode, row.claim_token, row.attempts, row.last_error) == (
        "live", None, 0, None,
    )
    assert row.synced_at is not None and row.person_id is not None


# --- one ordinary run ------------------------------------------------------------------------ #


async def test_a_queued_lead_is_looked_up_created_and_given_the_program_status(stub):
    owner = await _owner()
    event_id, lead_id = await _queued(owner, stub.fingerprint)
    run = await _run(stub)
    assert stub.calls == ["lookup", "upsert_by_email", "set_program_status"]
    assert (run.claimed, run.synced) == (1, 1)
    row = await _row(lead_id)
    _assert_synced(row)
    person = await _person_of(lead_id)
    assert person.email_lower == "pat.lane@example.com" and person.lease_token is None
    assert stub.people[person.marketo_lead_id]["company"] == "Fictional Co"
    assert stub.memberships == {(PROGRAM, person.marketo_lead_id): STATUS}
    async with SessionLocal() as db:
        lead = await db.get(Lead, lead_id)
        generation = (await db.get(Event, event_id)).marketo_config_generation
    assert row.sent_lead_updated_at == lead.updated_at and row.target_generation == generation
    assert row.sent_payload_digest == row.snapshot_payload_digest
    # Nothing is left to do: the sweep restores nothing and the next run claims nothing.
    await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("synced", None)
    assert (await _run(stub)).claimed == 0


async def test_a_bound_lead_is_confirmed_by_lookup_and_updated_by_id(stub):
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint)
    await _run(stub)
    await _edit(lead_id, company="Renamed Co")
    await sweep_marketo_eligibility({})
    stub.calls.clear()
    await _run(stub)
    assert stub.calls == ["lookup", "update_by_id", "set_program_status"]
    row = await _row(lead_id)
    _assert_synced(row, outcome="updated", membership="already_at_or_past")
    assert row.membership_code == 1037
    assert len(stub.people) == 1
    assert stub.people[(await _person_of(lead_id)).marketo_lead_id]["company"] == "Renamed Co"


# --- the claim fence, crashes, and membership-only resume ------------------------------------ #


async def test_a_reclaimed_worker_returning_late_writes_nothing(stub):
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint)
    await _run(stub)
    await _edit(lead_id, company="Second Co")
    await sweep_marketo_eligibility({})
    gate = _Gate(stub, "update_by_id")
    late = asyncio.create_task(_run(stub))
    await gate.wait_entered()
    # The first worker looks dead: its claim goes stale (and its lease long ago ran out), and
    # a second worker takes the row over.
    await _sql(
        "UPDATE marketo_sync SET started_at = now() - interval '1 day' WHERE lead_id = :id",
        id=lead_id,
    )
    await _sql("UPDATE marketo_person SET lease_expires_at = now() - interval '1 second'")
    current = await _run(stub)
    assert current.synced == 1
    before = await _row(lead_id)
    person_before = await _person_of(lead_id)
    calls = len(stub.calls)
    gate.release.set()
    stale = await asyncio.wait_for(late, timeout=20)
    assert stale.synced == 0
    after = await _row(lead_id)
    columns = [c.key for c in MarketoSync.__table__.columns]
    assert {c: getattr(after, c) for c in columns} == {c: getattr(before, c) for c in columns}
    person_after = await _person_of(lead_id)
    assert (person_after.email_lower, person_after.marketo_lead_id, person_after.updated_at) == (
        person_before.email_lower, person_before.marketo_lead_id, person_before.updated_at,
    )
    assert stub.calls[calls:] == ["update_by_id"]  # its own late call; never membership


class _Crash(BaseException):
    """The worker process dying: nothing in the worker catches it."""


async def test_a_crash_between_upsert_and_membership_resumes_membership_only(stub):
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint)
    real = stub.set_program_status

    async def crash(*args):
        raise _Crash()

    stub.set_program_status = crash
    with pytest.raises(_Crash):
        await _run(stub)
    row = await _row(lead_id)
    assert (row.state, row.phase, row.upsert_outcome) == ("running", "upserted", "created")
    stub.set_program_status = real
    assert (await _run(stub)).claimed == 0  # the claim is still fresh
    await _sql(
        "UPDATE marketo_sync SET started_at = now() - interval '1 hour' WHERE lead_id = :id",
        id=lead_id,
    )
    stub.calls.clear()
    await _run(stub)
    assert stub.calls == ["lookup", "set_program_status"]  # the upsert is never repeated
    _assert_synced(await _row(lead_id))
    assert len(stub.people) == 1


def _membership_returns(stub, *, failed_code: str, only=None):
    """Membership answers with a per-record failure (for `only`, or for everyone); a failed
    record's status is not applied."""
    real = stub.set_program_status

    async def wrapped(program_id, status_name, lead_ids):
        refused = [i for i in lead_ids if only is None or i in only]
        applied = await real(program_id, status_name, [i for i in lead_ids if i not in refused])
        failed = [MembershipResult(lead_id=i, status="failed", code=failed_code) for i in refused]
        return applied + failed

    stub.set_program_status = wrapped
    return real


async def test_a_returned_membership_error_keeps_phase_upserted_and_retry_resumes_membership(
    stub,
):
    owner = await _owner()
    event_id, lead_id = await _queued(owner, stub.fingerprint)
    real = _membership_returns(stub, failed_code="1013")
    await _run(stub)
    row = await _row(lead_id)
    assert (row.state, row.phase, row.upsert_outcome) == ("failed", "upserted", "created")
    assert (row.membership_outcome, row.membership_code) == ("failed", 1013)
    assert row.last_error == "Marketo 1013: unrecognized Marketo error"
    assert row.claim_token is None and row.attempts == 1
    # The failure stays put: the sweep does not requeue it and a run claims nothing.
    await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("failed", None)
    assert (await _run(stub)).claimed == 0

    stub.set_program_status = real
    async with SessionLocal() as db, db.begin():
        await marketo_sync.retry_failed(
            db, actor=CurrentUser(id=owner, role="owner"), request_id="t", event_id=event_id
        )
    await sweep_marketo_eligibility({})
    stub.calls.clear()
    await _run(stub)
    assert stub.calls == ["lookup", "set_program_status"]
    row = await _row(lead_id)
    _assert_synced(row)  # attempts back to 0, the failed outcome replaced
    assert row.membership_code is None


async def test_a_failed_lookup_on_a_membership_resume_is_a_membership_failure(stub):
    owner = await _owner()
    event_id, lead_id = await _queued(owner, stub.fingerprint)
    real = _membership_returns(stub, failed_code="1003")
    await _run(stub)
    assert (await _row(lead_id)).membership_code == 1003
    stub.set_program_status = real
    async with SessionLocal() as db, db.begin():
        await marketo_sync.retry_failed(
            db, actor=CurrentUser(id=owner, role="owner"), request_id="t", event_id=event_id
        )
    await sweep_marketo_eligibility({})
    stub.fail_next("lookup", MarketoError("1003"))
    stub.calls.clear()
    await _run(stub)
    assert stub.calls == ["lookup"]
    row = await _row(lead_id)
    assert (row.state, row.phase) == ("failed", "upserted")
    assert (row.upsert_outcome, row.upsert_code) == ("created", None)  # the upsert stands
    assert (row.membership_outcome, row.membership_code) == ("failed", 1003)


async def test_mixed_1037_and_error_membership_results_in_one_batch(stub):
    owner = await _owner()
    event_id = await _event(owner, stub.fingerprint)
    there = stub.add_person("already.there@example.com")
    stub.memberships[(PROGRAM, there.id)] = STATUS
    leads = {
        email: await _lead(event_id, owner, email=email)
        for email in ("already.there@example.com", "fresh.one@example.com", "refused@example.com")
    }
    await sweep_marketo_eligibility({})
    real_upsert = stub.upsert_by_email
    refused_ids: set[int] = set()

    async def upsert(records):
        results = await real_upsert(records)
        for record, result in zip(records, results, strict=True):
            if record["email"] == "refused@example.com":
                refused_ids.add(result.lead_id)
        return results

    stub.upsert_by_email = upsert
    _membership_returns(stub, failed_code="1013", only=refused_ids)
    await _run(stub)
    assert stub.calls.count("set_program_status") == 1  # one call for the whole batch
    already = await _row(leads["already.there@example.com"])
    _assert_synced(already, outcome="updated", membership="already_at_or_past")
    assert already.membership_code == 1037
    _assert_synced(await _row(leads["fresh.one@example.com"]))
    refused = await _row(leads["refused@example.com"])
    assert (refused.state, refused.phase, refused.membership_outcome) == (
        "failed", "upserted", "failed",
    )


# --- eligibility between the upsert checkpoint and membership -------------------------------- #


async def _decline(lead_id, event_id):
    await _edit(
        lead_id, consent_decision="declined", consent_method="attendee_screen",
        consent_basis="none",
    )


async def _reopen_review(lead_id, event_id):
    await _edit(lead_id, needs_review=True)


async def _open_extraction(lead_id, event_id):
    async with SessionLocal() as db, db.begin():
        db.add(ExtractionJob(lead_id=lead_id, image_object_key="k/ocr.jpg", state="queued"))


async def _disable(lead_id, event_id):
    await _sql("UPDATE event SET marketo_enabled = false WHERE id = :id", id=event_id)


async def _switch_to_dry_run(lead_id, event_id):
    async with SessionLocal() as db, db.begin():
        event = await db.get(Event, event_id)
        owner = event.created_by
        await marketo_sync.set_marketo_settings(
            db, actor=CurrentUser(id=owner, role="owner"), request_id="t", event_id=event_id,
            program_id=event.marketo_program_id, member_status=event.marketo_member_status,
            hot_member_status=None, dry_run=True, enabled=True,
        )


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (_decline, ("held", "consent_declined")),
        (_reopen_review, ("held", "review")),
        (_open_extraction, ("held", "extraction_pending")),
        (_disable, ("held", "disabled")),
        (_switch_to_dry_run, ("queued", None)),
    ],
    ids=["decline", "review", "extraction", "disable", "dry_run"],
)
async def test_an_eligibility_change_after_the_upsert_checkpoint_skips_membership(
    stub, monkeypatch, change, expected
):
    owner = await _owner()
    event_id, lead_id = await _queued(owner, stub.fingerprint)
    real = marketo_sync._checkpoint_upserts

    async def then_change(*args, **kwargs):
        result = await real(*args, **kwargs)
        await change(lead_id, event_id)
        return result

    monkeypatch.setattr(marketo_sync, "_checkpoint_upserts", then_change)
    await _run(stub)
    assert "set_program_status" not in stub.calls
    assert stub.memberships == {}
    row = await _row(lead_id)
    assert (row.state, row.hold_reason) == expected
    assert (row.phase, row.upsert_outcome, row.membership_outcome) == ("upserted", "created", None)
    assert row.claim_token is None
    assert row.last_error is None  # nothing was in flight when it changed


async def test_a_decline_after_the_lease_and_before_the_lookup_discloses_nothing(
    stub, monkeypatch
):
    owner = await _owner()
    event_id, lead_id = await _queued(owner, stub.fingerprint)
    real = marketo_sync._Run._resolve

    async def resolve_then_decline(self, pushes):
        ready = await real(self, pushes)
        await _decline(lead_id, event_id)  # while the run holds the new person's lease
        return ready

    monkeypatch.setattr(marketo_sync._Run, "_resolve", resolve_then_decline)
    await _run(stub)
    assert stub.calls == []  # every call re-validates the rows it carries first
    row = await _row(lead_id)
    assert (row.state, row.hold_reason, row.attempts) == ("held", "consent_declined", 0)
    assert await _count(MarketoPerson) == 0  # the lease and its new person went with it


async def test_a_lease_renewal_never_waits_between_the_last_check_and_a_call(
    stub, monkeypatch
):
    owner = await _owner()
    event_id, lead_id = await _queued(owner, stub.fingerprint)
    real = marketo_sync._Run._resolve
    holders = []

    async def resolve_then_lock_the_person(self, pushes):
        ready = await real(self, pushes)
        holder = SessionLocal()
        await holder.begin()
        await holder.execute(text("SELECT 1 FROM marketo_person FOR UPDATE"))

        async def decline_then_unlock():
            await asyncio.sleep(0.5)
            await _decline(lead_id, event_id)
            await holder.commit()
            await holder.close()

        holders.append(asyncio.create_task(decline_then_unlock()))
        return ready

    monkeypatch.setattr(marketo_sync._Run, "_resolve", resolve_then_lock_the_person)
    await asyncio.wait_for(_run(stub), timeout=20)
    await asyncio.gather(*holders)
    assert "lookup" not in stub.calls  # the busy person sent the row back; nothing went out
    assert (await _row(lead_id)).state in ("queued", "held")


@pytest.mark.parametrize(
    "lost",
    [
        "lease_token = gen_random_uuid()",  # another run took the person over
        "lease_expires_at = clock_timestamp() + interval '5 seconds'",  # outlives no call
    ],
    ids=["taken_over", "about_to_lapse"],
)
async def test_a_lease_taken_over_during_the_last_check_stops_the_call(stub, monkeypatch, lost):
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint)
    real = marketo_sync._Run._check

    async def check_then_lose_the_lease(self, db, pushes, **kwargs):
        checked = await real(self, db, pushes, **kwargs)
        # The check waited on a lock for most of the lease, or past it.
        async with SessionLocal() as other, other.begin():
            await other.execute(text(f"UPDATE marketo_person SET {lost}"))
        return checked

    monkeypatch.setattr(marketo_sync._Run, "_check", check_then_lose_the_lease)
    await _run(stub)
    assert stub.calls == []
    row = await _row(lead_id)
    assert (row.state, row.claim_token, row.attempts) == ("queued", None, 0)


async def test_a_decline_during_the_send_is_recorded_truthfully(stub):
    owner = await _owner()
    event_id, lead_id = await _queued(owner, stub.fingerprint)
    _wrap(stub, "upsert_by_email", after=lambda: _decline(lead_id, event_id))
    await _run(stub)
    assert "set_program_status" not in stub.calls
    row = await _row(lead_id)
    # The upsert happened and scanme cannot unsend it; it says so and holds.
    assert (row.state, row.hold_reason, row.phase) == ("held", "consent_declined", "upserted")
    assert row.upsert_outcome == "created"
    assert row.last_error == marketo_sync.CHANGED_DURING_SEND == "changed_during_send"
    await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("held", "consent_declined")


async def test_a_rep_edit_during_the_send_keeps_the_snapshot_and_the_sweep_requeues(stub):
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint)
    async with SessionLocal() as db:
        snapshot = (await db.get(Lead, lead_id)).updated_at
    _wrap(stub, "upsert_by_email", after=lambda: _edit(lead_id, company="Edited Mid-Send Co"))
    await _run(stub)
    row = await _row(lead_id)
    async with SessionLocal() as db:
        edited = (await db.get(Lead, lead_id)).updated_at
    assert edited > snapshot
    assert row.sent_lead_updated_at == snapshot  # what was sent, not what the lead is now
    _assert_synced(row)
    await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("queued", None)  # the edit goes out on the next run


@pytest.mark.parametrize("during", ["lookup", "upsert_by_email"])
async def test_a_settings_change_during_a_call_releases_the_row_before_the_next_call(
    stub, during
):
    owner = await _owner()
    event_id, lead_id = await _queued(owner, stub.fingerprint)
    _wrap(stub, during, after=lambda: _switch_to_dry_run(lead_id, event_id))
    await _run(stub)
    nxt = {"lookup": "upsert_by_email", "upsert_by_email": "set_program_status"}[during]
    assert nxt not in stub.calls and stub.calls[-1] == during
    row = await _row(lead_id)
    assert (row.state, row.claim_token, row.attempts) == ("queued", None, 0)
    assert row.phase == (None if during == "lookup" else "upserted")
    assert (await _person_of(lead_id) is None) == (during == "lookup")
    async with SessionLocal() as db:
        leased = (
            await db.execute(select(func.count()).where(MarketoPerson.lease_token.is_not(None)))
        ).scalar_one()
    assert leased == 0


# --- per-record results, errors, and the call budget ----------------------------------------- #


async def test_one_failed_record_does_not_fail_the_batch(stub, caplog):
    caplog.set_level(logging.DEBUG)
    owner = await _owner()
    event_id = await _event(owner, stub.fingerprint)
    good = await _lead(event_id, owner, email="good@example.com", company=SENTINEL_COMPANY)
    bad = await _lead(event_id, owner, email="zq.sentinel@skip-1006.example")
    await sweep_marketo_eligibility({})
    await _run(stub)
    assert stub.calls == ["lookup", "upsert_by_email", "set_program_status"]
    _assert_synced(await _row(good))
    row = await _row(bad)
    assert (row.state, row.phase, row.upsert_outcome, row.upsert_code) == (
        "failed", None, "failed", 1006,
    )
    assert row.last_error == "Marketo 1006: field not found"
    assert row.person_id is None and row.claim_token is None
    # The failed record leaves no person behind: no email is kept that Marketo never took.
    assert await _count(MarketoPerson) == 1
    async with SessionLocal() as db:
        stored = (
            await db.execute(
                text("SELECT string_agg(row_to_json(s)::text, '') FROM marketo_sync s")
            )
        ).scalar_one()
        activity = [
            str((r.changed_fields, r.counts))
            for r in (await db.execute(select(AdminActivity))).scalars()
        ]
    for haystack in (stored, *activity, caplog.text):
        assert "sentinel" not in haystack.lower()


async def test_an_email_the_lookup_cannot_carry_fails_its_row_only(stub):
    owner = await _owner()
    event_id = await _event(owner, stub.fingerprint)
    comma = await _lead(event_id, owner, email="last,first@example.com")
    good = await _lead(event_id, owner, email="good@example.com")
    await sweep_marketo_eligibility({})
    assert await _state(comma) == ("queued", None)  # scanme accepts the address
    real = stub.lookup

    async def like_the_live_client(emails):
        if any("," in e for e in emails):  # filterValues is comma-separated
            raise ValueError("an email with a comma cannot be looked up")
        return await real(emails)

    stub.lookup = like_the_live_client
    await _run(stub)
    row = await _row(comma)
    assert (row.state, row.claim_token) == ("failed", None)
    assert row.last_error == marketo_sync.EMAIL_NOT_LOOKUP_SAFE
    _assert_synced(await _row(good))


async def test_a_failed_lookup_survives_a_hold_until_retry(stub):
    owner = await _owner()
    event_id, lead_id = await _queued(owner, stub.fingerprint)
    stub.fail_next("lookup", MarketoError("1003"))
    await _run(stub)
    row = await _row(lead_id)
    assert (row.state, row.upsert_outcome, row.upsert_code) == ("failed", "failed", 1003)
    assert row.last_error == str(MarketoError("1003"))
    # A hold that comes and goes (the event off, then on) does not send it again.
    await _sql("UPDATE event SET marketo_enabled = false WHERE id = :id", id=event_id)
    await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("held", "disabled")
    await _sql("UPDATE event SET marketo_enabled = true WHERE id = :id", id=event_id)
    await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("failed", None)
    stub.calls.clear()
    await _run(stub)
    assert stub.calls == []
    # Retry sends it again.
    async with SessionLocal() as db, db.begin():
        await marketo_sync.retry_failed(
            db, actor=CurrentUser(id=owner, role="owner"), request_id="t", event_id=event_id
        )
    await sweep_marketo_eligibility({})
    await _run(stub)
    assert stub.calls == ["lookup", "upsert_by_email", "set_program_status"]
    _assert_synced(await _row(lead_id))


async def test_a_rate_limit_backs_off_through_next_attempt_at_without_sleeping(stub):
    owner = await _owner()
    _, first = await _queued(owner, stub.fingerprint)
    _, second = await _queued(owner, stub.fingerprint, "other@example.com")
    stub.fail_next("lookup", MarketoError("606"))
    started = time.monotonic()
    await _run(stub)
    assert time.monotonic() - started < 5  # the backoff is at least 20 s: no sleep happened
    assert stub.calls == ["lookup"]  # the run stops: the other event is not tried either
    async with SessionLocal() as db:
        db_now = (await db.execute(select(func.now()))).scalar_one()
    for lead_id in (first, second):
        row = await _row(lead_id)
        assert (row.state, row.claim_token, row.attempts) == ("queued", None, 0)
        assert db_now + timedelta(seconds=15) < row.next_attempt_at < db_now + timedelta(seconds=60)
        assert row.last_error == "Marketo 606: rate limit reached (100 calls per 20 seconds)"
    assert await _count(MarketoPerson) == 0  # the lease and its new person went with it
    assert (await _run(stub)).claimed == 0  # not due yet


async def test_a_transient_error_refunds_the_attempt_and_backs_off(stub):
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint)
    stub.fail_next("upsert_by_email", MarketoError("http_5xx"))
    await _run(stub)
    row = await _row(lead_id)
    assert (row.state, row.attempts, row.retries, row.phase) == ("queued", 0, 1, None)
    assert row.last_error == "Marketo http_5xx: Marketo server error"
    async with SessionLocal() as db:
        db_now = (await db.execute(select(func.now()))).scalar_one()
    assert row.next_attempt_at > db_now


async def test_a_fault_in_one_event_spends_its_tries_and_the_other_event_syncs(
    stub, monkeypatch
):
    owner = await _owner()
    _, faulty = await _queued(owner, stub.fingerprint, "faulty@example.com")
    _, other = await _queued(owner, stub.fingerprint, "other@example.com")
    real = marketo_sync.run_kind

    def run_kind(row, event, digest):
        if row.lead_id == faulty and row.state == "running":  # the worker's call, not the sweep's
            raise RuntimeError("a bug")
        return real(row, event, digest)

    monkeypatch.setattr(marketo_sync, "run_kind", run_kind)
    for n in range(settings.marketo_max_tries):
        with pytest.raises(RuntimeError):
            await _run(stub)
        if n == 1:
            _assert_synced(await _row(other))  # given back unspent, then synced by run two
        await _due(faulty)
    row = await _row(faulty)
    assert (row.state, row.attempts, row.claim_token) == (
        "failed", settings.marketo_max_tries, None,
    )
    assert row.last_error == marketo_sync.UNEXPECTED_ERROR == "unexpected_error"
    assert (await _run(stub)).claimed == 0  # failed until a Retry or a lead change


async def test_a_checkpoint_that_always_raises_sends_at_most_max_tries_upserts(
    stub, monkeypatch
):
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint)

    async def broken(*args, **kwargs):
        raise RuntimeError("a bug")

    monkeypatch.setattr(marketo_sync, "_checkpoint_upsert", broken)
    for _ in range(settings.marketo_max_tries + 2):
        try:
            await _run(stub)
        except RuntimeError:
            pass
        await _due(lead_id)
    assert stub.calls.count("upsert_by_email") <= settings.marketo_max_tries
    row = await _row(lead_id)
    assert (row.state, row.last_error) == ("failed", "unexpected_error")
    assert len(stub.people) == 1  # every resend found the same person by email


async def test_each_call_is_bounded_by_its_timeout(stub, monkeypatch):
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint)
    monkeypatch.setattr(marketo_sync, "CALL_TIMEOUT_SECONDS", 0.05)
    hang = asyncio.Event()
    _wrap(stub, "lookup", before=hang.wait)
    started = time.monotonic()
    await _run(stub)
    assert time.monotonic() - started < 5
    row = await _row(lead_id)
    assert (row.state, row.attempts, row.retries) == ("queued", 0, 1)
    assert row.last_error == "Marketo timeout: Marketo did not answer in time"


async def test_a_run_stops_when_its_20_second_window_is_spent(stub):
    owner = await _owner()
    leads = []
    for n in range(15):  # three calls per event batch: 15 batches would need 45
        _, lead_id = await _queued(owner, stub.fingerprint, f"budget{n:02d}@example.com")
        leads.append(lead_id)
    stub.before_call = CallBudget(40, None, clock=lambda: 0.0)
    run = await _run(stub)
    assert len(stub.calls) == run.calls == 40
    assert run.synced == 13
    states = [await _row(lead_id) for lead_id in leads]
    waiting = [r for r in states if r.state != "synced"]
    assert len(waiting) == 2
    for row in waiting:  # given back untouched, for the next run
        assert (row.state, row.claim_token, row.attempts) == ("queued", None, 0)
    async with SessionLocal() as db:
        leased = (
            await db.execute(select(func.count()).where(MarketoPerson.lease_token.is_not(None)))
        ).scalar_one()
    assert leased == 0


async def test_a_run_past_its_deadline_starts_no_call_and_gives_every_row_back(
    stub, monkeypatch
):
    monkeypatch.setattr(marketo_sync, "RUN_DEADLINE_SECONDS", 0)
    owner = await _owner()
    leads = [
        (await _queued(owner, stub.fingerprint, f"deadline{n}@example.com"))[1] for n in range(3)
    ]
    for lead_id in leads:
        await _sql(
            "UPDATE marketo_sync SET attempts = 2, next_attempt_at = "
            "timestamptz '2026-01-02 03:04:05+00' WHERE lead_id = :id",
            id=lead_id,
        )
    before = {lead_id: (await _row(lead_id)).next_attempt_at for lead_id in leads}
    run = await _run(stub)
    assert (run.claimed, run.synced, run.calls, stub.calls) == (3, 0, 0, [])
    for lead_id in leads:
        row = await _row(lead_id)
        assert (row.state, row.claim_token, row.attempts) == ("queued", None, 2)
        assert row.next_attempt_at == before[lead_id]


async def test_a_finished_run_resets_the_attempts_and_clears_an_old_failure(stub):
    owner = await _owner()
    event_id, lead_id = await _queued(owner, stub.fingerprint, "x@skip-1006.example")
    await _run(stub)
    assert (await _row(lead_id)).upsert_outcome == "failed"
    async with SessionLocal() as db, db.begin():
        await lead_ops.correct(
            db, actor=CurrentUser(id=owner, role="owner"), request_id="t", lead_id=lead_id,
            expected_updated_at=None, changes={"email": "fixed@example.com"}, custom_values=None,
        )
    await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("queued", None)
    await _run(stub)
    row = await _row(lead_id)
    _assert_synced(row)
    assert (row.upsert_code, row.membership_code) == (None, None)


async def test_a_mark_made_during_the_run_survives_and_one_made_before_is_cleared(stub):
    owner = await _owner()
    event_id, before = await _queued(owner, stub.fingerprint)
    during = await _lead(event_id, owner, email="during@example.com")
    await sweep_marketo_eligibility({})
    async with SessionLocal() as db, db.begin():
        await consent.mark_group_reevaluate(db, event_id, "pat.lane@example.com")

    async def mark():
        async with SessionLocal() as db, db.begin():
            await consent.mark_group_reevaluate(db, event_id, "during@example.com")

    _wrap(stub, "upsert_by_email", after=mark)
    await _run(stub)
    assert (await _row(before)).reevaluate_at is None
    assert (await _row(during)).reevaluate_at is not None


# --- the creation lease (MKT-3) -------------------------------------------------------------- #


async def _two_events_one_email(owner, fp, email="shared.person@example.com"):
    one, first = await _queued(owner, fp, email)
    _, second = await _queued(owner, fp, email)
    return one, first, second


async def test_the_lease_defers_a_second_events_first_write_and_both_end_bound_to_one_person(
    stub,
):
    owner = await _owner()
    _, first, second = await _two_events_one_email(owner, stub.fingerprint)
    await _sql(
        "UPDATE marketo_sync SET next_attempt_at = now() + interval '1 hour' WHERE lead_id = :id",
        id=second,
    )
    gate = _Gate(stub, "upsert_by_email")
    creating = asyncio.create_task(_run(stub))
    await gate.wait_entered()  # the first worker holds the lease inside its upsert

    await _due(second)
    calls = len(stub.calls)
    deferred = await _run(stub)
    assert deferred.claimed == 1 and stub.calls[calls:] == []  # deferred before any call
    row = await _row(second)
    async with SessionLocal() as db:
        lease = (await db.execute(select(MarketoPerson))).scalar_one()
        db_now = (await db.execute(select(func.now()))).scalar_one()
    assert (row.state, row.claim_token, row.attempts, row.phase) == ("queued", None, 0, None)
    assert row.next_attempt_at <= lease.lease_expires_at
    assert row.next_attempt_at <= db_now + timedelta(seconds=15)

    gate.release.set()
    assert (await asyncio.wait_for(creating, timeout=20)).synced == 1
    await _due(second)
    stub.calls.clear()
    await _run(stub)
    assert stub.calls == ["lookup", "update_by_id", "set_program_status"]
    _assert_synced(await _row(second), outcome="updated", membership="applied")  # its own program
    assert (await _row(first)).person_id == (await _row(second)).person_id
    assert await _count(MarketoPerson) == 1 and len(stub.people) == 1


async def test_a_lease_lost_during_a_slow_call_refuses_the_late_checkpoint(stub):
    owner = await _owner()
    _, first, second = await _two_events_one_email(owner, stub.fingerprint)
    await _sql(
        "UPDATE marketo_sync SET next_attempt_at = now() + interval '1 hour' WHERE lead_id = :id",
        id=second,
    )
    gate = _Gate(stub, "upsert_by_email")
    slow = asyncio.create_task(_run(stub))
    await gate.wait_entered()
    # The call outlasts the lease; a second worker acquires it and binds the person.
    await _sql("UPDATE marketo_person SET lease_expires_at = now() - interval '1 second'")
    await _due(second)
    assert (await _run(stub)).synced == 1
    bound = await _person_of(second)
    assert bound.marketo_lead_id is not None and bound.lease_token is None

    gate.release.set()
    assert (await asyncio.wait_for(slow, timeout=20)).synced == 0
    row = await _row(first)
    assert (row.state, row.claim_token, row.phase, row.upsert_outcome) == (
        "queued", None, None, None,
    )
    assert row.person_id is None
    person = await _person_of(second)
    assert (person.marketo_lead_id, person.updated_at) == (bound.marketo_lead_id, bound.updated_at)

    stub.calls.clear()
    await _run(stub)  # the requeued row re-resolves by lookup and finds the bound person
    assert stub.calls == ["lookup", "update_by_id", "set_program_status"]
    _assert_synced(await _row(first), outcome="updated", membership="applied")  # its own program
    assert await _count(MarketoPerson) == 1 and len(stub.people) == 1


async def test_a_failed_revalidation_releases_the_lease_in_the_same_run(stub):
    owner = await _owner()
    _, first, second = await _two_events_one_email(owner, stub.fingerprint)
    await _sql(
        "UPDATE marketo_sync SET next_attempt_at = now() + interval '1 hour' WHERE lead_id = :id",
        id=second,
    )
    gate = _Gate(stub, "lookup")
    acquired = asyncio.create_task(_run(stub))
    await gate.wait_entered()
    await _due(second)
    await _run(stub)
    assert (await _row(second)).state == "queued"  # waiting on the lease
    await _edit(first, needs_review=True)  # the first lead loses its basis mid-run
    gate.release.set()
    await asyncio.wait_for(acquired, timeout=20)
    assert "upsert_by_email" not in stub.calls
    row = await _row(first)
    assert (row.state, row.hold_reason, row.attempts) == ("held", "review", 0)
    async with SessionLocal() as db:
        leased = (
            await db.execute(select(func.count()).where(MarketoPerson.lease_token.is_not(None)))
        ).scalar_one()
    assert leased == 0
    # The waiting row's deferral is at most 15 seconds; once due it proceeds.
    await _due(second)
    await _run(stub)
    _assert_synced(await _row(second))


# --- identities: corrections, conflicts, collisions, ambiguity -------------------------------- #


async def _correct(owner, lead_id, email):
    async with SessionLocal() as db, db.begin():
        await lead_ops.correct(
            db, actor=CurrentUser(id=owner, role="owner"), request_id="t", lead_id=lead_id,
            expected_updated_at=None, changes={"email": email}, custom_values=None,
        )


async def test_a_corrected_email_updates_by_id_and_the_other_lead_holds_an_email_conflict(stub):
    owner = await _owner()
    _, first, second = await _two_events_one_email(
        owner, stub.fingerprint, "old.address@example.com"
    )
    await _run(stub)
    person = await _person_of(first)
    assert (await _row(second)).person_id == person.id

    await _correct(owner, first, "New.Address@example.com")
    await sweep_marketo_eligibility({})
    stub.calls.clear()
    await _run(stub)
    assert stub.calls == ["lookup", "update_by_id", "set_program_status"]
    _assert_synced(await _row(first), outcome="updated", membership="already_at_or_past")
    moved = await _person_of(first)
    assert moved.id == person.id and moved.email_lower == "new.address@example.com"
    assert stub.people[person.marketo_lead_id]["email"] == "new.address@example.com"
    # The other lead still carries the old email: it holds now, not only after its next run,
    # and the hourly backstop keeps it held.
    assert await _state(second) == ("held", "marketo_email_conflict")
    await sweep_marketo_backstop({})
    assert await _state(second) == ("held", "marketo_email_conflict")

    await _edit(second, company="Other Event Co")
    await sweep_marketo_eligibility({})
    stub.calls.clear()
    await _run(stub)
    assert stub.calls == []  # never sent by id with the old email: that would move it back
    assert await _state(second) == ("held", "marketo_email_conflict")
    assert await _count(MarketoPerson) == 1 and len(stub.people) == 1
    assert stub.people[person.marketo_lead_id]["email"] == "new.address@example.com"


async def test_a_person_collision_holds_and_use_existing_person_resolves_it(stub):
    owner = await _owner()
    _, owner_lead = await _queued(owner, stub.fingerprint, "taken@example.com")
    _, mover = await _queued(owner, stub.fingerprint, "mover@example.com")
    await _run(stub)
    taken = await _person_of(owner_lead)
    left = await _person_of(mover)

    await _correct(owner, mover, "taken@example.com")
    await sweep_marketo_eligibility({})
    stub.calls.clear()
    await _run(stub)
    assert stub.calls == []  # refused before any call: that email belongs to another person
    assert await _state(mover) == ("held", "marketo_person_collision")
    assert stub.people[left.marketo_lead_id]["email"] == "mover@example.com"

    async with SessionLocal() as db, db.begin():
        assert await marketo_sync.use_existing_person(db, lead_id=owner_lead) is False
        assert await marketo_sync.use_existing_person(db, lead_id=mover) is True
    row = await _row(mover)
    assert (row.state, row.person_id, row.phase, row.attempts) == ("queued", taken.id, None, 0)
    async with SessionLocal() as db:
        assert await db.get(MarketoPerson, left.id) is None  # its last lead moved away

    await _run(stub)
    assert stub.calls == ["lookup", "update_by_id", "set_program_status"]
    _assert_synced(await _row(mover), outcome="updated", membership="applied")  # its own program
    assert len(stub.people) == 2  # no person was created
    assert stub.people[left.marketo_lead_id]["email"] == "mover@example.com"  # never touched


async def test_an_ambiguous_lookup_holds_without_a_write(stub):
    owner = await _owner()
    stub.add_person("twice@example.com")
    stub.add_person("twice@example.com")
    _, lead_id = await _queued(owner, stub.fingerprint, "Twice@Example.com")
    await _run(stub)
    assert stub.calls == ["lookup"]
    assert await _state(lead_id) == ("held", "marketo_ambiguous")
    row = await _row(lead_id)
    assert (row.attempts, row.claim_token, row.person_id) == (0, None, None)
    assert await _count(MarketoPerson) == 0


async def test_a_suppressed_person_holds_with_the_lookup_time_as_its_as_of(stub):
    owner = await _owner()
    stub.add_person("gone@example.com", unsubscribed=True)
    _, lead_id = await _queued(owner, stub.fingerprint, "gone@example.com")
    await _run(stub)
    assert stub.calls == ["lookup"]
    row = await _row(lead_id)
    assert (row.state, row.hold_reason) == ("held", "marketo_suppressed")
    assert row.last_attempt_at is not None


async def test_a_bound_id_the_email_lookup_does_not_return_holds_and_is_kept(stub):
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint)
    await _run(stub)
    assert (await _person_of(lead_id)).marketo_lead_id == 1
    stub.people[1]["email"] = "changed.in.marketo@example.com"  # someone edited it there
    await _edit(lead_id, company="Edited Co")
    await sweep_marketo_eligibility({})
    stub.calls.clear()
    await _run(stub)
    assert stub.calls == ["lookup"]  # no write to Marketo
    assert await _state(lead_id) == ("held", "marketo_ambiguous")
    assert len(stub.people) == 1
    assert (await _person_of(lead_id)).marketo_lead_id == 1  # the binding is kept


async def test_two_stub_instances_with_different_people_under_one_id_never_cross(marketo_on):
    owner = await _owner()
    first = StubMarketoClient()
    _, lead_id = await _queued(owner, first.fingerprint, "ada@one.example")
    await _run(first)
    bound = await _person_of(lead_id)
    assert bound.marketo_lead_id == 1

    # Same settings, same connection, another store: its id 1 is somebody else.
    other = StubMarketoClient()
    stranger = other.add_person("stranger@two.example")
    assert stranger.id == bound.marketo_lead_id
    await _edit(lead_id, company="Changed Co")
    await sweep_marketo_eligibility({})
    await _run(other)
    assert other.calls == ["lookup"]  # the id did not come back for this lead's email
    assert other.people[stranger.id] == {
        "email": "stranger@two.example", "unsubscribed": False, "marketingSuspended": False,
    }
    assert (PROGRAM, stranger.id) not in other.memberships
    assert await _state(lead_id) == ("held", "marketo_ambiguous")
    assert (await _person_of(lead_id)).marketo_lead_id == bound.marketo_lead_id


async def test_another_rows_result_with_the_same_id_never_confirms_a_binding(marketo_on):
    owner = await _owner()
    first = StubMarketoClient()
    event_id, bound = await _queued(owner, first.fingerprint, "ada@one.example")
    await _run(first)
    assert (await _person_of(bound)).marketo_lead_id == 1
    # The other store's id 1 is the person of a second lead in the same batch.
    other = StubMarketoClient()
    other.add_person("bea@two.example")
    await _edit(bound, company="Alpha Co")
    newcomer = await _lead(event_id, owner, email="bea@two.example", company="Beta Co")
    await sweep_marketo_eligibility({})
    await _run(other)
    assert "update_by_id" not in other.calls
    assert other.people[1]["email"] == "bea@two.example"
    assert other.people[1]["company"] == "Beta Co"  # the newcomer's own update by email
    _assert_synced(await _row(newcomer), outcome="updated")
    assert await _state(bound) == ("held", "marketo_ambiguous")  # its binding was not confirmed


async def test_a_decline_during_one_partition_stops_the_next_partitions_send(stub):
    owner = await _owner()
    event_id, bound = await _queued(owner, stub.fingerprint, "bound.one@example.com")
    await _run(stub)
    await _edit(bound, company="Changed Co")
    newcomer = await _lead(event_id, owner, email="new.one@example.com")
    await sweep_marketo_eligibility({})
    stub.calls.clear()
    _wrap(stub, "upsert_by_email", after=lambda: _decline(bound, event_id))
    await _run(stub)
    assert stub.calls == ["lookup", "upsert_by_email", "set_program_status"]
    row = await _row(bound)
    assert (row.state, row.hold_reason, row.last_error) == ("held", "consent_declined", None)
    assert stub.people[(await _person_of(bound)).marketo_lead_id]["company"] == "Fictional Co"
    _assert_synced(await _row(newcomer))


async def _change_status(stub, lead_id):
    """The lead's event moves to another member status, checked: only the membership is
    stale (a new generation alone is not, when the status sent is still the event's)."""
    async with SessionLocal() as db:  # one program per event: each event has its own
        event_id = (await db.get(Lead, lead_id)).event_id
        program = (await db.get(Event, event_id)).marketo_program_id
    await _sql(
        "UPDATE event SET marketo_config_generation = marketo_config_generation + 1, "
        "marketo_member_status = 'Attended', marketo_check_digest = :d WHERE id = :id",
        id=event_id, d=marketo_sync.check_digest(stub.fingerprint, program, "Attended"),
    )


async def _shared_person(owner, stub):
    """Two events' leads bound to one person under the old email."""
    _, first, second = await _two_events_one_email(owner, stub.fingerprint, "old.mail@example.com")
    await _run(stub)
    return first, second


async def test_two_runs_never_write_one_bound_person_at_once(stub):
    owner = await _owner()
    first, second = await _shared_person(owner, stub)
    await _edit(second, company="Second Event Co")
    await sweep_marketo_eligibility({})
    gate = _Gate(stub, "lookup")
    sending_old = asyncio.create_task(_run(stub))  # the second lead, on the old email
    await gate.wait_entered()
    await _correct(owner, first, "new.mail@example.com")
    await sweep_marketo_eligibility({})
    calls = len(stub.calls)
    await _run(stub)  # the correction waits instead of moving the person under the other run
    assert stub.calls[calls:] == []
    assert await _state(first) == ("queued", None)
    gate.release.set()
    await asyncio.wait_for(sending_old, timeout=20)
    await _due(first)
    await _run(stub)
    person = await _person_of(first)
    assert person.email_lower == "new.mail@example.com"
    assert stub.people[person.marketo_lead_id]["email"] == "new.mail@example.com"
    assert len(stub.people) == 1


async def test_a_lookup_that_raced_a_move_does_not_forget_the_binding(stub):
    owner = await _owner()
    first, second = await _shared_person(owner, stub)
    # The second lead's event changes its status: a membership-only run, which takes no lease.
    await _change_status(stub, second)
    await sweep_marketo_eligibility({})
    bound = await _person_of(second)
    real_lookup = stub.lookup
    moved = False

    async def lookup_after_a_move(emails):
        nonlocal moved
        if not moved:
            moved = True
            # Before Marketo answers, another run moves the person to the corrected email.
            await _correct(owner, first, "new.mail@example.com")
            await sweep_marketo_eligibility({})
            await _run(stub)
        return await real_lookup(emails)

    stub.lookup = lookup_after_a_move
    await _run(stub)
    assert (await _person_of(first)).email_lower == "new.mail@example.com"
    person = await _person_of(second)
    assert (person.id, person.marketo_lead_id) == (bound.id, bound.marketo_lead_id)


async def test_a_person_moved_after_the_lookup_holds_the_membership_only_row(stub):
    owner = await _owner()
    first, second = await _shared_person(owner, stub)
    await _change_status(stub, second)
    await sweep_marketo_eligibility({})
    real_lookup = stub.lookup
    moved = False

    async def lookup_then_move(emails):
        nonlocal moved
        result = await real_lookup(emails)
        if not moved:
            moved = True
            # After Marketo answered, another run moves the person to the corrected email.
            await _correct(owner, first, "new.mail@example.com")
            await sweep_marketo_eligibility({})
            await _run(stub)
        return result

    stub.lookup = lookup_then_move
    stub.calls.clear()
    await _run(stub)
    assert stub.calls.count("set_program_status") == 1  # the mover's own; not the old row's
    assert await _state(second) == ("held", "marketo_email_conflict")
    await sweep_marketo_backstop({})
    assert await _state(second) == ("held", "marketo_email_conflict")


# --- the dry run through the worker ---------------------------------------------------------- #


async def test_a_dry_run_event_goes_through_the_worker_with_no_call(stub):
    owner = await _owner()
    event_id = await _event(owner, stub.fingerprint, dry_run=True)
    _, lead_id = await _queued(owner, stub.fingerprint, event_id=event_id)
    run = await _run(stub)
    assert stub.calls == [] and run.claimed == 1
    row = await _row(lead_id)
    assert (row.state, row.phase, row.sent_mode) == ("dry_run", "complete", "dry_run")


# --- the cron, the boot hooks, and the configuration ----------------------------------------- #


async def test_a_disabled_provider_makes_the_cron_a_no_op_with_zero_writes():
    from app.worker import sync_marketo_leads

    assert settings.marketo_provider == "disabled"
    statements: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    sa_event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        assert await sync_marketo_leads({"marketo": None}) == 0
        assert await sync_marketo_leads({}) == 0
    finally:
        sa_event.remove(engine.sync_engine, "before_cursor_execute", record)
    assert statements == []


async def test_the_cron_runs_the_worker_with_the_held_client(stub):
    from app.worker import sync_marketo_leads

    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint)
    assert await sync_marketo_leads({"marketo": stub}) == 1
    _assert_synced(await _row(lead_id))


def test_the_tick_is_registered_every_ten_seconds_once_with_a_bounded_timeout():
    from app.worker import (
        MARKETO_SWEEP_TIMEOUT_SECONDS,
        MARKETO_SYNC_TIMEOUT_SECONDS,
        MarketoWorkerSettings,
    )

    jobs = {job.coroutine.__name__: job for job in MarketoWorkerSettings.cron_jobs}
    job = jobs["marketo_tick"]
    assert job.minute is None and job.second == {0, 10, 20, 30, 40, 50}
    assert job.max_tries == 1  # the durable budget is the row's attempts
    assert job.timeout_s == MARKETO_SYNC_TIMEOUT_SECONDS
    # The tick's sweep is bounded and its run starts no call after its deadline, so a live
    # tick ends inside the timeout, and a tick cut off by its timeout leaves claims that go
    # stale only after it is dead.
    assert (
        MARKETO_SWEEP_TIMEOUT_SECONDS
        + marketo_sync.RUN_DEADLINE_SECONDS
        + marketo_sync.CALL_TIMEOUT_SECONDS
        < MARKETO_SYNC_TIMEOUT_SECONDS
        < marketo_sync.CLAIM_STALE_AFTER.total_seconds()
    )


async def test_startup_registers_the_connection_and_a_disabled_start_writes_nothing(
    monkeypatch,
):
    from app.worker import MarketoWorkerSettings

    monkeypatch.delenv("RENDER", raising=False)
    ctx: dict = {}
    await MarketoWorkerSettings.on_startup(ctx)
    assert ctx["marketo"] is None and await _count_connections() == 0
    await MarketoWorkerSettings.on_shutdown(ctx)

    monkeypatch.setattr(settings, "marketo_provider", "stub")
    monkeypatch.setattr(settings, "marketo_base_url", "https://mkto.example")
    ctx = {}
    await MarketoWorkerSettings.on_startup(ctx)
    try:
        assert isinstance(ctx["marketo"], StubMarketoClient)
        assert await _count_connections() == 1
    finally:
        await MarketoWorkerSettings.on_shutdown(ctx)


async def _count_connections() -> int:
    async with SessionLocal() as db:
        return (await db.execute(text("SELECT count(*) FROM marketo_connection"))).scalar_one()


@pytest.mark.parametrize("value", ["", "   ", "Disabled"])
def test_an_empty_provider_means_disabled(value):
    assert Settings(marketo_provider=value, _env_file=None).marketo_provider == "disabled"

