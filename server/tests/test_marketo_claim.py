"""The Marketo claim and the dry run (spec MKT-4): the claim SQL with its token, attempts bound,
and stale reclaim; every later write fenced by the claim token; the dry run, which records
facts and never values and makes no client call.

The sync worker that loops over claims comes later (spec PR 9); these tests call the core
functions it will call.
"""

import asyncio
import logging
from datetime import timedelta

import pytest
from sqlalchemy import select, text

from app.config import settings
from app.core import consent, marketo, marketo_sync
from app.core.marketo import StubMarketoClient, connection_fingerprint
from app.database import SessionLocal
from app.deps import CurrentUser
from app.models import AdminActivity, Event, Lead, MarketoSync
from app.worker import sweep_marketo_eligibility
from tests.test_marketo_sync import (
    PROGRAM,
    STATUS,
    _digest,
    _edit,
    _event,
    _lead,
    _owner,
    _person,
    _row,
    _sql,
    _state,
    _synced,
)

SENTINEL_EMAIL = "zq.sentinel+claim@sentinel-qz.example"
SENTINEL_COMPANY = "Sentinelqz Fictional Corp"


@pytest.fixture
def marketo_on(monkeypatch):
    monkeypatch.setattr(settings, "marketo_provider", "stub")
    monkeypatch.setattr(settings, "marketo_base_url", "https://mkto.example")
    monkeypatch.setattr(settings, "marketo_client_id", "scanme-tests")
    return connection_fingerprint(settings)


@pytest.fixture
def stub(monkeypatch):
    """The configured client, if anything asked for one. Nothing here should."""
    client = StubMarketoClient()
    monkeypatch.setattr(marketo, "get_marketo_client", lambda: client)
    return client


async def _connection() -> marketo_sync.Connection:
    async with SessionLocal() as db, db.begin():
        return await marketo_sync.register_connection(db)


async def _claim(**kwargs) -> list[marketo_sync.Claim]:
    async with SessionLocal() as db, db.begin():
        return await marketo_sync.claim_rows(db, **kwargs)


async def _dry(claim) -> marketo_sync.DryRunOutcome:
    connection = await _connection()
    async with SessionLocal() as db, db.begin():
        return await marketo_sync.run_dry(db, claim, connection)


async def _queued(owner, fp, *, dry_run=False, **lead):
    event_id = await _event(owner, fp, dry_run=dry_run)
    lead_id = await _lead(event_id, owner, **lead)
    await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("queued", None)
    return event_id, lead_id


# --- the claim ------------------------------------------------------------------------------- #


async def test_the_claim_takes_due_queued_rows_within_the_attempts_bound(marketo_on):
    owner = await _owner()
    event_id, due = await _queued(owner, marketo_on)
    later = await _lead(event_id, owner, email="later@example.com")
    spent = await _lead(event_id, owner, email="spent@example.com")
    held = await _lead(event_id, owner, email="held@example.com", needs_review=True)
    await sweep_marketo_eligibility({})
    await _sql(
        "UPDATE marketo_sync SET next_attempt_at = now() + interval '5 minutes' "
        "WHERE lead_id = :id", id=later,
    )
    # Exhausted but not yet swept to failed: the claim's own bound refuses it.
    await _sql(
        "UPDATE marketo_sync SET attempts = :n WHERE lead_id = :id",
        n=settings.marketo_max_tries, id=spent,
    )
    before = await _row(due)

    [claim] = await _claim()
    assert claim.lead_id == due and claim.event_id == event_id
    async with SessionLocal() as db:
        lead = await db.get(Lead, due)
        generation = (await db.get(Event, event_id)).marketo_config_generation
    assert claim.generation == generation
    row = await _row(due)
    assert (row.state, row.claim_token, row.attempts) == ("running", claim.token, 1)
    assert row.claim_at is not None and row.started_at == row.claim_at
    assert row.snapshot_lead_updated_at == lead.updated_at == claim.lead_updated_at
    assert row.snapshot_payload_digest == await _digest(due) == claim.payload_digest
    assert row.updated_at > before.updated_at  # the state changed
    for lead_id, state in ((later, "queued"), (spent, "queued"), (held, "held")):
        assert (await _row(lead_id)).state == state
    # A running row is not claimed again while its claim is fresh.
    assert await _claim() == []


async def test_a_stale_claim_is_reclaimed_with_a_new_token(marketo_on):
    owner = await _owner()
    _, lead_id = await _queued(owner, marketo_on)
    [first] = await _claim()
    await _sql(
        "UPDATE marketo_sync SET started_at = now() - CAST(:age AS interval) WHERE lead_id = :id",
        age=marketo_sync.CLAIM_STALE_AFTER - timedelta(minutes=1), id=lead_id,
    )
    assert await _claim() == []  # not stale yet
    await _sql(
        "UPDATE marketo_sync SET started_at = now() - CAST(:age AS interval) WHERE lead_id = :id",
        age=marketo_sync.CLAIM_STALE_AFTER + timedelta(minutes=1), id=lead_id,
    )
    [second] = await _claim()
    assert second.lead_id == lead_id and second.token != first.token
    row = await _row(lead_id)
    assert (row.state, row.claim_token, row.attempts) == ("running", second.token, 2)


async def test_a_stale_claim_with_no_attempts_left_fails(marketo_on):
    owner = await _owner()
    _, lead_id = await _queued(owner, marketo_on)
    await _claim()
    await _sql(
        "UPDATE marketo_sync SET attempts = :n, started_at = now() - interval '1 day' "
        "WHERE lead_id = :id", n=settings.marketo_max_tries, id=lead_id,
    )
    assert await _claim() == []
    row = await _row(lead_id)
    assert (row.state, row.hold_reason, row.claim_token) == ("failed", None, None)
    assert row.last_error == marketo_sync.STALE_CLAIM_ERROR


async def test_a_reclaimed_claims_late_writes_change_nothing(marketo_on):
    owner = await _owner()
    _, lead_id = await _queued(owner, marketo_on, dry_run=True)
    [late] = await _claim()
    await _sql(
        "UPDATE marketo_sync SET started_at = now() - interval '1 day' WHERE lead_id = :id",
        id=lead_id,
    )
    [current] = await _claim()
    before = await _row(lead_id)

    outcome = await _dry(late)
    assert outcome.recorded is False and outcome.preview is None
    async with SessionLocal() as db, db.begin():
        assert await marketo_sync.release_claim(db, late) is False
        assert await marketo_sync.release_claim(db, late, hold_reason="review") is False
    after = await _row(lead_id)
    columns = [c.key for c in MarketoSync.__table__.columns]
    assert {c: getattr(after, c) for c in columns} == {c: getattr(before, c) for c in columns}

    assert (await _dry(current)).recorded is True
    assert await _state(lead_id) == ("dry_run", None)


async def test_the_claim_skips_locked_rows_without_waiting(marketo_on):
    owner = await _owner()
    _, lead_id = await _queued(owner, marketo_on)
    for lock in (
        "SELECT 1 FROM marketo_sync WHERE lead_id = :id FOR UPDATE",
        "SELECT 1 FROM lead WHERE id = :id FOR UPDATE",
    ):
        async with SessionLocal() as holder, holder.begin():
            await holder.execute(text(lock), {"id": lead_id})
            assert await asyncio.wait_for(_claim(), timeout=10) == []
    [claim] = await _claim()
    assert claim.lead_id == lead_id


async def test_a_release_refunds_the_attempt_and_says_why(marketo_on):
    owner = await _owner()
    _, lead_id = await _queued(owner, marketo_on)
    [claim] = await _claim()
    async with SessionLocal() as db, db.begin():
        assert await marketo_sync.release_claim(db, claim, hold_reason="review") is True
    row = await _row(lead_id)
    assert (row.state, row.hold_reason, row.claim_token, row.attempts) == (
        "held", "review", None, 0,
    )
    await _sql(
        "UPDATE marketo_sync SET state = 'queued', hold_reason = NULL WHERE lead_id = :id",
        id=lead_id,
    )
    [claim] = await _claim()
    async with SessionLocal() as db, db.begin():
        assert await marketo_sync.release_claim(db, claim) is True
    row = await _row(lead_id)
    assert (row.state, row.claim_token, row.attempts) == ("queued", None, 0)
    assert row.next_attempt_at is not None


# --- the dry run ----------------------------------------------------------------------------- #


async def test_a_dry_run_records_facts_never_values_and_makes_no_call(marketo_on, stub, caplog):
    caplog.set_level(logging.DEBUG)
    owner = await _owner()
    event_id, lead_id = await _queued(
        owner, marketo_on, dry_run=True, email=SENTINEL_EMAIL, company=SENTINEL_COMPANY,
    )
    [claim] = await _claim()
    outcome = await _dry(claim)

    assert stub.calls == []
    assert outcome.recorded and (outcome.state, outcome.hold_reason) == ("dry_run", None)
    preview = outcome.preview
    assert preview.partition == "createOrUpdate"
    sizes = dict((f.name, f.size) for f in preview.fields)
    assert sizes["email"] == len(SENTINEL_EMAIL.encode())
    assert sizes["company"] == len(SENTINEL_COMPANY.encode())
    assert "id" not in sizes
    assert SENTINEL_EMAIL not in repr(preview) and "Sentinelqz" not in repr(preview)

    row = await _row(lead_id)
    async with SessionLocal() as db:
        lead = await db.get(Lead, lead_id)
        generation = (await db.get(Event, event_id)).marketo_config_generation
    assert (row.state, row.hold_reason, row.phase, row.sent_mode) == (
        "dry_run", None, "complete", "dry_run",
    )
    assert row.sent_payload_digest == await _digest(lead_id)
    assert row.sent_lead_updated_at == lead.updated_at
    assert row.target_generation == generation
    assert (row.claim_token, row.attempts, row.last_error) == (None, 0, None)
    assert row.last_attempt_at is not None and row.synced_at is None
    assert row.upsert_outcome is None and row.membership_outcome is None

    # No value anywhere scanme stores or logs.
    async with SessionLocal() as db:
        stored = (
            await db.execute(
                text("SELECT row_to_json(s)::text FROM marketo_sync s WHERE lead_id = :id"),
                {"id": lead_id},
            )
        ).scalar_one()
        activity = [
            str((r.changed_fields, r.counts, r.request_id))
            for r in (await db.execute(select(AdminActivity))).scalars()
        ]
    for haystack in (stored, *activity, caplog.text):
        assert "sentinel" not in haystack.lower()

    # Rule (a) does not queue it again: the facts say a dry run already covers this payload.
    for _ in range(2):
        await sweep_marketo_eligibility({})
        assert await _state(lead_id) == ("dry_run", None)
    assert await _claim() == []
    assert stub.calls == []


async def test_the_preview_is_a_pure_function_of_the_payload(marketo_on):
    payload = {"email": "a@example.com", "lastName": "Ç"}
    unbound = marketo_sync.dry_run_preview(payload, marketo_lead_id=None)
    assert unbound.partition == "createOrUpdate"
    assert [(f.name, f.size) for f in unbound.fields] == [("email", 13), ("lastName", 2)]
    bound = marketo_sync.dry_run_preview(payload, marketo_lead_id=123456)
    assert bound.partition == "updateOnly"
    assert [(f.name, f.size) for f in bound.fields] == [
        ("email", 13), ("id", 6), ("lastName", 2),
    ]
    assert bound.record_bytes == len(
        '{"email":"a@example.com","lastName":"Ç","id":123456}'.encode()
    )


async def test_a_bound_row_previews_the_update_by_id_partition(marketo_on):
    owner = await _owner()
    event_id, lead_id = await _queued(owner, marketo_on, dry_run=True)
    person_id = await _person("pat.lane@example.com", marketo_lead_id=31337)
    await _sql(
        "UPDATE marketo_sync SET person_id = :p WHERE lead_id = :id", p=person_id, id=lead_id
    )
    [claim] = await _claim()
    outcome = await _dry(claim)
    assert outcome.preview.partition == "updateOnly"
    assert ("id", 5) in [(f.name, f.size) for f in outcome.preview.fields]
    assert (await _row(lead_id)).person_id == person_id  # a dry run never moves a binding


async def test_a_dry_run_releases_a_row_that_lost_its_basis_after_the_claim(marketo_on, stub):
    owner = await _owner()
    _, lead_id = await _queued(owner, marketo_on, dry_run=True)
    [claim] = await _claim()
    await _edit(lead_id, needs_review=True)
    outcome = await _dry(claim)
    assert not outcome.recorded and (outcome.state, outcome.hold_reason) == ("held", "review")
    row = await _row(lead_id)
    assert (row.state, row.hold_reason, row.claim_token, row.attempts) == (
        "held", "review", None, 0,
    )
    assert row.phase is None and row.sent_mode is None and row.sent_payload_digest is None
    assert stub.calls == []


async def test_a_dry_run_releases_on_a_group_decline_after_the_claim(marketo_on):
    owner = await _owner()
    event_id, lead_id = await _queued(owner, marketo_on, dry_run=True)
    [claim] = await _claim()
    # A duplicate record of the same person (mixed case) declines on the attendee screen.
    await _lead(
        event_id, owner, email="PAT.LANE@Example.com", dedup_state="duplicate",
        consent_decision="declined", consent_method="attendee_screen", consent_basis="none",
    )
    outcome = await _dry(claim)
    assert not outcome.recorded
    assert (outcome.state, outcome.hold_reason) == ("held", "consent_declined_group")


async def test_a_settings_change_after_the_claim_releases_the_row(marketo_on):
    owner = await _owner()
    actor = CurrentUser(id=owner, role="owner")
    event_id, lead_id = await _queued(owner, marketo_on, dry_run=True)
    [claim] = await _claim()
    async with SessionLocal() as db, db.begin():
        event = await db.get(Event, event_id)
        await marketo_sync.set_marketo_settings(
            db, actor=actor, request_id="t", event_id=event_id,
            program_id=event.marketo_program_id, member_status=event.marketo_member_status,
            hot_member_status=None, dry_run=False, enabled=True,
        )
    outcome = await _dry(claim)
    assert not outcome.recorded and (outcome.state, outcome.hold_reason) == ("queued", None)
    row = await _row(lead_id)
    assert (row.state, row.claim_token, row.attempts, row.sent_mode) == ("queued", None, 0, None)


async def test_a_dry_run_clears_only_marks_made_before_its_claim(marketo_on):
    owner = await _owner()
    event_id, before = await _queued(owner, marketo_on, dry_run=True)
    after = await _lead(event_id, owner, email="after@example.com")
    await sweep_marketo_eligibility({})
    async with SessionLocal() as db, db.begin():
        await consent.mark_group_reevaluate(db, event_id, "pat.lane@example.com")
    claims = {c.lead_id: c for c in await _claim()}
    async with SessionLocal() as db, db.begin():
        await consent.mark_group_reevaluate(db, event_id, "after@example.com")
    for lead_id in (before, after):
        assert (await _dry(claims[lead_id])).recorded
    assert (await _row(before)).reevaluate_at is None
    assert (await _row(after)).reevaluate_at is not None  # marked mid-run: the sweep looks again


async def test_repeated_dry_runs_never_exhaust_the_attempts(marketo_on):
    owner = await _owner()
    _, lead_id = await _queued(owner, marketo_on, dry_run=True)
    for n in range(settings.marketo_max_tries + 2):
        [claim] = await _claim()
        assert (await _dry(claim)).recorded
        await _edit(lead_id, company=f"Edit {n} Co")
        await sweep_marketo_eligibility({})
        assert await _state(lead_id) == ("queued", None)


async def test_a_dry_run_then_going_live_runs_the_whole_push(marketo_on):
    owner = await _owner()
    actor = CurrentUser(id=owner, role="owner")
    event_id, lead_id = await _queued(owner, marketo_on, dry_run=True)
    [claim] = await _claim()
    await _dry(claim)
    async with SessionLocal() as db, db.begin():
        event = await db.get(Event, event_id)
        await marketo_sync.set_marketo_settings(
            db, actor=actor, request_id="t", event_id=event_id,
            program_id=event.marketo_program_id, member_status=event.marketo_member_status,
            hot_member_status=None, dry_run=False, enabled=True,
        )
    await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("queued", None)
    [claim] = await _claim()
    assert claim.lead_id == lead_id
    # A dry run is never called on a live event's claim; if it is, it sends nothing.
    assert not (await _dry(claim)).recorded


async def test_live_synced_rows_stay_synced_when_the_event_switches_to_dry_run(marketo_on):
    owner = await _owner()
    actor = CurrentUser(id=owner, role="owner")
    event_id, lead_id = await _queued(owner, marketo_on)
    await _synced(lead_id)
    async with SessionLocal() as db, db.begin():
        event = await db.get(Event, event_id)
        await marketo_sync.set_marketo_settings(
            db, actor=actor, request_id="t", event_id=event_id,
            program_id=event.marketo_program_id, member_status=event.marketo_member_status,
            hot_member_status=None, dry_run=True, enabled=True,
        )
    await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("synced", None)
    assert await _claim() == []


async def _retried_failure(owner, fp, *, dry_run, outcome):
    """A live failure (upsert or membership) that an admin then retried."""
    event_id, lead_id = await _queued(owner, fp)
    if outcome == "membership":
        await _synced(lead_id, phase="upserted")
        await _sql(
            "UPDATE marketo_sync SET membership_outcome = 'failed', membership_code = 1013, "
            "claim_at = now() WHERE lead_id = :id", id=lead_id,
        )
    else:
        await _sql(
            "UPDATE marketo_sync SET state = 'failed', upsert_outcome = 'failed', "
            "upsert_code = 1006, claim_at = now() WHERE lead_id = :id", id=lead_id,
        )
    if dry_run:
        await _sql("UPDATE event SET marketo_dry_run = true WHERE id = :id", id=event_id)
    await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("failed", None)
    async with SessionLocal() as db, db.begin():
        await marketo_sync.retry_failed(
            db, actor=CurrentUser(id=owner, role="owner"), request_id="t", event_id=event_id
        )
    await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("queued", None)
    return event_id, lead_id


async def _hold_and_lift(event_id):
    await _sql("UPDATE event SET marketo_enabled = false WHERE id = :id", id=event_id)
    await sweep_marketo_eligibility({})
    await _sql("UPDATE event SET marketo_enabled = true WHERE id = :id", id=event_id)
    await sweep_marketo_eligibility({})


async def test_a_released_retry_does_not_bring_the_old_failure_back(marketo_on):
    owner = await _owner()
    event_id, lead_id = await _retried_failure(
        owner, marketo_on, dry_run=False, outcome="membership"
    )
    [claim] = await _claim()
    async with SessionLocal() as db, db.begin():
        assert await marketo_sync.release_claim(db, claim, hold_reason="disabled")
    await _hold_and_lift(event_id)
    assert await _state(lead_id) == ("queued", None)  # the released claim attempted nothing


async def test_a_finished_dry_run_does_not_bring_an_old_live_failure_back(marketo_on):
    owner = await _owner()
    event_id, lead_id = await _retried_failure(owner, marketo_on, dry_run=True, outcome="upsert")
    [claim] = await _claim()
    assert (await _dry(claim)).recorded
    row = await _row(lead_id)
    assert (row.upsert_outcome, row.upsert_code) == (None, None)  # no current failure
    await _hold_and_lift(event_id)
    assert await _state(lead_id) == ("dry_run", None)


async def test_a_dry_run_releases_a_row_still_on_an_earlier_connection(marketo_on, monkeypatch):
    owner = await _owner()
    event_id, lead_id = await _queued(owner, marketo_on, dry_run=True)
    [claim] = await _claim()
    monkeypatch.setattr(settings, "marketo_base_url", "https://new-mkto.example")
    await _connection()  # the registry disables the event (MKT-5)
    # Re-checked and re-enabled without adoption, so only the row's connection is stale.
    await _sql(
        "UPDATE event SET marketo_enabled = true, marketo_checked_at = now(), "
        "marketo_check_digest = :d WHERE id = :id",
        id=event_id,
        d=marketo_sync.check_digest(connection_fingerprint(settings), PROGRAM, STATUS),
    )
    outcome = await _dry(claim)
    assert not outcome.recorded
    assert (outcome.state, outcome.hold_reason) == ("held", "connection_changed")
    assert (await _row(lead_id)).sent_payload_digest is None
