"""Marketo sync rows, the connection registry, and the eligibility sweep (spec MKT-2–MKT-4).

No test here reaches Marketo, and nothing here makes a client call: the sweep is a cron with no
network. Rows the worker would write (a bound person, a finished upsert, a worker hold) are
seeded with SQL, the way the worker's checkpoints will leave them.
"""

import uuid
from datetime import UTC, date, datetime

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from app.config import settings
from app.core import consent, marketo_sync
from app.core.export import csv_row, marketo_values
from app.core.lead_views import custom_values_by_lead
from app.core.marketo import connection_fingerprint
from app.database import SessionLocal
from app.models import (
    Event,
    ExtractionJob,
    Lead,
    LeadCustomValue,
    MarketoConnection,
    MarketoPerson,
    MarketoSync,
    User,
)
from app.worker import sweep_marketo_backstop, sweep_marketo_eligibility
from tests.helpers import seed_declined_group
from tests.test_consent import FICTIONAL

PROGRAM, STATUS = 1001, "Visited Booth"


@pytest.fixture
def marketo_on(monkeypatch):
    """The stub provider with a fictional instance; returns the connection fingerprint."""
    monkeypatch.setattr(settings, "marketo_provider", "stub")
    monkeypatch.setattr(settings, "marketo_base_url", "https://mkto.example")
    monkeypatch.setattr(settings, "marketo_client_id", "scanme-tests")
    return connection_fingerprint(settings)


async def _owner() -> uuid.UUID:
    async with SessionLocal() as db, db.begin():
        user = User(email="owner@example.com", role="owner")
        db.add(user)
        await db.flush()
        return user.id


async def _event(owner, fp, *, enabled=True, stale=False, dry_run=False, mode="event_default"):
    """An event checked against `fp` (or against another program when `stale`). The test's
    first one has PROGRAM; one program belongs to one event, so later ones get the next free
    id."""
    values = {}
    async with SessionLocal() as db:
        taken = set(
            (
                await db.execute(
                    select(Event.marketo_program_id).where(Event.marketo_program_id.is_not(None))
                )
            ).scalars()
        )
    if enabled:
        program_id = PROGRAM if PROGRAM not in taken else max(taken) + 1
        program = program_id + 1 if stale else program_id
        values = {
            "marketo_enabled": True,
            "marketo_program_id": program_id,
            "marketo_member_status": STATUS,
            "marketo_checked_at": datetime.now(UTC),
            "marketo_check_digest": marketo_sync.check_digest(fp, program, STATUS),
        }
    async with SessionLocal() as db, db.begin():
        event = Event(
            name="Sync Booth", timezone="UTC", starts_at=date(2026, 5, 4), created_by=owner,
            consent_mode=mode, marketo_dry_run=dry_run, marketo_config_generation=1, **values,
        )
        db.add(event)
        await db.flush()
        return event.id


async def _lead(event_id, owner, email="pat.lane@example.com", **extra) -> uuid.UUID:
    values = {
        "event_id": event_id, "captured_by": owner, "client_uuid": uuid.uuid4(),
        "email": email, "first_name": "Pat", "last_name": "Lane", "company": "Fictional Co",
        "scorable": True, "consent_basis": "legitimate_interest", "notice_version": "v1",
        "captured_at": datetime(2026, 5, 4, 17, 0, tzinfo=UTC),
    }
    async with SessionLocal() as db, db.begin():
        lead = Lead(**(values | extra))
        db.add(lead)
        await db.flush()
        return lead.id


async def _sql(statement: str, **params):
    async with SessionLocal() as db, db.begin():
        return await db.execute(text(statement), params)


async def _row(lead_id) -> MarketoSync | None:
    async with SessionLocal() as db:
        return (
            await db.execute(select(MarketoSync).where(MarketoSync.lead_id == lead_id))
        ).scalar_one_or_none()


async def _count(model) -> int:
    async with SessionLocal() as db:
        return (await db.execute(select(func.count()).select_from(model))).scalar_one()


async def _state(lead_id) -> tuple[str, str | None]:
    row = await _row(lead_id)
    return row.state, row.hold_reason


async def _digest(lead_id) -> str:
    async with SessionLocal() as db:
        lead = await db.get(Lead, lead_id)
        custom = {
            cv.key: cv.value for cv in (await custom_values_by_lead(db, [lead_id])).get(lead_id, [])
        }
        return marketo_sync.payload_digest(marketo_sync.marketo_payload(lead, custom))


async def _connection_id() -> uuid.UUID:
    async with SessionLocal() as db:
        return (
            await db.execute(
                select(MarketoConnection.id).where(MarketoConnection.retired_at.is_(None))
            )
        ).scalar_one()


async def _person(email: str, marketo_lead_id: int = 7) -> uuid.UUID:
    async with SessionLocal() as db, db.begin():
        person = MarketoPerson(
            connection_id=await _connection_id_in(db), email_lower=email.lower(),
            marketo_lead_id=marketo_lead_id,
        )
        db.add(person)
        await db.flush()
        return person.id


async def _connection_id_in(db) -> uuid.UUID:
    return (
        await db.execute(select(MarketoConnection.id).where(MarketoConnection.retired_at.is_(None)))
    ).scalar_one()


async def _synced(lead_id, *, person: bool = True, mode="live", phase="complete", generation=1):
    """Leave the row as a finished worker run would: upserted (and maybe membership applied)
    for the lead as it is now."""
    row = await _row(lead_id)
    assert row is not None, "the sweep made no row"
    person_id = None
    if person:
        async with SessionLocal() as db:
            email = (await db.get(Lead, lead_id)).email
        person_id = await _person(email)
    state = "dry_run" if mode == "dry_run" else ("synced" if phase == "complete" else "failed")
    await _sql(
        "UPDATE marketo_sync s SET state = :state, hold_reason = NULL, person_id = :person, "
        "phase = :phase, sent_mode = :mode, target_generation = :gen, "
        "sent_payload_digest = :digest, sent_lead_updated_at = l.updated_at, "
        "snapshot_lead_updated_at = l.updated_at, upsert_outcome = 'created', "
        "membership_outcome = :membership, "
        "attempts = 1, synced_at = now(), reevaluate_at = NULL "
        "FROM lead l WHERE l.id = s.lead_id AND s.lead_id = :id",
        state=state, person=person_id, phase=phase, mode=mode, gen=generation,
        membership="applied" if phase == "complete" else None,
        digest=await _digest(lead_id), id=lead_id,
    )


async def _edit(lead_id, **columns):
    """A lead change the way every writer makes one: the columns and a later updated_at."""
    sets = "".join(f", {k} = :{k}" for k in columns)
    await _sql(
        f"UPDATE lead SET updated_at = updated_at + interval '1 second'{sets} WHERE id = :id",
        id=lead_id, **columns,
    )


async def _run_kind(lead_id) -> str | None:
    async with SessionLocal() as db:
        row = (
            await db.execute(select(MarketoSync).where(MarketoSync.lead_id == lead_id))
        ).scalar_one()
        event = await db.get(Event, row.event_id)
    return marketo_sync.run_kind(row, event, await _digest(lead_id))


# --- the registry and the no-op rules -------------------------------------------------------- #


async def test_disabled_provider_writes_nothing_not_even_a_connection_row():
    assert settings.marketo_provider == "disabled"
    owner = await _owner()
    # Enabled with a digest for the blank settings a fake connection would hash.
    event_id = await _event(owner, connection_fingerprint(settings.model_copy(
        update={"marketo_provider": "live"})))
    await _lead(event_id, owner)
    async with SessionLocal() as db, db.begin():
        assert await marketo_sync.register_connection(db) is None
    assert await sweep_marketo_eligibility({}) == 0
    assert await sweep_marketo_backstop({}) == 0
    assert await _count(MarketoConnection) == 0
    assert await _count(MarketoSync) == 0
    assert await _count(MarketoPerson) == 0


async def test_the_registry_records_the_current_connection_and_retires_the_others(
    marketo_on, monkeypatch
):
    async with SessionLocal() as db, db.begin():
        first = await marketo_sync.register_connection(db)
    async with SessionLocal() as db, db.begin():
        again = await marketo_sync.register_connection(db)
    assert again == first and first.fp == marketo_on
    assert await _count(MarketoConnection) == 1

    monkeypatch.setattr(settings, "marketo_base_url", "https://other-mkto.example")
    async with SessionLocal() as db, db.begin():
        second = await marketo_sync.register_connection(db)
    assert second.id != first.id
    async with SessionLocal() as db:
        rows = {
            c.id: c for c in (await db.execute(select(MarketoConnection))).scalars().all()
        }
    assert rows[first.id].retired_at is not None and rows[second.id].retired_at is None

    # Switching back makes the first current again: the same instance, the same bindings.
    monkeypatch.setattr(settings, "marketo_base_url", "https://mkto.example")
    async with SessionLocal() as db, db.begin():
        assert (await marketo_sync.register_connection(db)).id == first.id
    async with SessionLocal() as db:
        retired = dict(
            (await db.execute(select(MarketoConnection.id, MarketoConnection.retired_at))).all()
        )
    assert retired[first.id] is None and retired[second.id] is not None


async def test_events_that_are_off_or_unchecked_get_no_rows(marketo_on):
    owner = await _owner()
    off = await _event(owner, marketo_on, enabled=False)
    stale = await _event(owner, marketo_on, stale=True)
    await _lead(off, owner)
    await _lead(stale, owner, email="other@example.com")
    assert await sweep_marketo_eligibility({}) == 0
    assert await sweep_marketo_backstop({}) == 0
    assert await _count(MarketoSync) == 0
    assert await _count(MarketoConnection) == 1  # the provider is on; the registry is not a row


async def test_the_schema_refuses_rows_the_states_do_not_allow(marketo_on):
    owner = await _owner()
    event_id = await _event(owner, marketo_on)
    lead_id = await _lead(event_id, owner)
    await sweep_marketo_eligibility({})
    for statement in (
        "UPDATE marketo_sync SET state = 'bogus' WHERE lead_id = :id",
        "UPDATE marketo_sync SET state = 'held', hold_reason = NULL WHERE lead_id = :id",
        "UPDATE marketo_sync SET state = 'queued', hold_reason = 'review' WHERE lead_id = :id",
        "UPDATE marketo_sync SET state = 'held', hold_reason = 'bogus' WHERE lead_id = :id",
        "UPDATE marketo_sync SET phase = 'halfway' WHERE lead_id = :id",
        "UPDATE marketo_sync SET sent_mode = 'maybe' WHERE lead_id = :id",
        "UPDATE event SET marketo_checked_at = NULL WHERE id = :event",
    ):
        with pytest.raises(IntegrityError):
            await _sql(statement, id=lead_id, event=event_id)


# --- eligibility and hold reasons (MKT-2) ----------------------------------------------------- #


async def test_new_primaries_get_a_row_queued_or_held_with_the_reason(marketo_on):
    owner = await _owner()
    event_id = await _event(owner, marketo_on)
    attendee_event = await _event(owner, marketo_on, mode="attendee_opt_in")
    leads = {
        None: await _lead(event_id, owner, email="eligible@example.com"),
        "no_email": await _lead(event_id, owner, email=None),
        "consent": await _lead(event_id, owner, email="nobasis@example.com", consent_basis="none"),
        "consent_pending": await _lead(
            event_id, owner, email="pending@example.com", consent_decision="pending",
            consent_method="legacy_toggle", consent_basis="none",
        ),
        "consent_not_asked": await _lead(attendee_event, owner, email="notasked@example.com"),
        "consent_declined": await _lead(
            event_id, owner, email="declined@example.com", consent_decision="declined",
            consent_method="admin_declined", consent_basis="none",
        ),
        "review": await _lead(event_id, owner, email="review@example.com", needs_review=True),
        "extraction_pending": await _lead(
            event_id, owner, email="ocr@example.com", extraction_state="pending",
        ),
    }
    invalid = await _lead(event_id, owner, email="not-an-email")
    failed_ocr = await _lead(event_id, owner, email="failed@example.com", extraction_state="failed")
    job_open = await _lead(event_id, owner, email="job@example.com", extraction_state="done")
    async with SessionLocal() as db, db.begin():
        db.add(ExtractionJob(lead_id=job_open, image_object_key="k/1.jpg", state="queued"))
    duplicate = await _lead(event_id, owner, email="eligible@example.com", dedup_state="duplicate")

    assert await sweep_marketo_eligibility({}) == 11
    for reason, lead_id in leads.items():
        assert await _state(lead_id) == (("queued", None) if reason is None else ("held", reason))
    assert await _state(invalid) == ("held", "no_email")
    # Spec MKT-2: extraction must be NULL, done, or needs_review, with no open job.
    assert await _state(failed_ocr) == ("held", "extraction_pending")
    assert await _state(job_open) == ("held", "extraction_pending")
    assert await _row(duplicate) is None  # one row per primary lead
    row = await _row(leads[None])
    assert row.attempts == 0 and row.phase is None and row.next_attempt_at is not None
    assert row.connection_id == await _connection_id() and row.event_id == event_id
    assert row.snapshot_lead_updated_at is not None and row.reevaluate_at is None


async def test_the_shared_declined_group_holds_only_its_primary(marketo_on):
    owner = await _owner()
    event_id = await _event(owner, marketo_on)
    async with SessionLocal() as db:
        leads = {k: v.id for k, v in (await seed_declined_group(db, event_id, owner)).items()}
    await sweep_marketo_eligibility({})
    assert await _state(leads["primary"]) == ("held", "consent_declined_group")
    assert await _state(leads["control"]) == ("queued", None)
    assert await _row(leads["declined"]) is None  # a duplicate record
    assert await _row(leads["elsewhere"]) is None  # its event is not enabled


async def test_a_lead_that_became_a_duplicate_holds(marketo_on):
    owner = await _owner()
    event_id = await _event(owner, marketo_on)
    lead_id = await _lead(event_id, owner)
    await sweep_marketo_eligibility({})
    await _edit(lead_id, dedup_state="duplicate")
    await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("held", "duplicate")


async def test_disabling_or_unchecking_an_event_holds_its_rows_and_reenabling_requeues(
    marketo_on,
):
    owner = await _owner()
    event_id = await _event(owner, marketo_on)
    lead_id = await _lead(event_id, owner)
    await sweep_marketo_eligibility({})
    await _sql(
        "UPDATE event SET marketo_enabled = false, marketo_checked_at = NULL, "
        "marketo_check_digest = NULL WHERE id = :id", id=event_id,
    )
    await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("held", "disabled")
    # Enabled, but the stored Check was for another program: still not sendable.
    await _sql(
        "UPDATE event SET marketo_enabled = true, marketo_checked_at = now(), "
        "marketo_check_digest = :digest WHERE id = :id",
        id=event_id, digest=marketo_sync.check_digest(marketo_on, PROGRAM + 1, STATUS),
    )
    await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("held", "disabled")
    await _sql(
        "UPDATE event SET marketo_check_digest = :digest WHERE id = :id",
        id=event_id, digest=marketo_sync.check_digest(marketo_on, PROGRAM, STATUS),
    )
    await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("queued", None)


async def test_a_connection_change_holds_old_rows(marketo_on, monkeypatch):
    owner = await _owner()
    event_id = await _event(owner, marketo_on)
    lead_id = await _lead(event_id, owner)
    await sweep_marketo_eligibility({})
    await _synced(lead_id)
    monkeypatch.setattr(settings, "marketo_base_url", "https://new-mkto.example")
    new_fp = connection_fingerprint(settings)
    # The registry notices the new connection and disables the event (MKT-5).
    async with SessionLocal() as db, db.begin():
        await marketo_sync.register_connection(db)
    # The admin re-checks and re-enables the event; adoption is not run yet.
    await _sql(
        "UPDATE event SET marketo_enabled = true, marketo_checked_at = now(), "
        "marketo_check_digest = :digest WHERE id = :id",
        id=event_id, digest=marketo_sync.check_digest(new_fp, PROGRAM, STATUS),
    )
    await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("held", "connection_changed")
    row = await _row(lead_id)
    assert row.person_id is not None and row.phase == "complete"  # facts stay until adoption
    # A new lead in the same event is tracked under the new connection.
    fresh = await _lead(event_id, owner, email="fresh@example.com")
    await sweep_marketo_eligibility({})
    assert await _state(fresh) == ("queued", None)
    assert (await _row(fresh)).connection_id != row.connection_id
    # Disabled takes precedence over the connection change.
    await _sql("UPDATE event SET marketo_enabled = false WHERE id = :id", id=event_id)
    await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("held", "disabled")


@pytest.mark.parametrize("reason", sorted(marketo_sync.WORKER_HOLDS))
async def test_worker_holds_stay_until_the_lead_or_its_group_changes(marketo_on, reason):
    owner = await _owner()
    event_id = await _event(owner, marketo_on)
    lead_id = await _lead(event_id, owner)
    await sweep_marketo_eligibility({})

    async def hold():
        await _sql(
            "UPDATE marketo_sync s SET state = 'held', hold_reason = :reason, "
            "snapshot_lead_updated_at = l.updated_at, reevaluate_at = NULL "
            "FROM lead l WHERE l.id = s.lead_id AND s.lead_id = :id",
            reason=reason, id=lead_id,
        )

    await hold()
    await sweep_marketo_eligibility({})
    await sweep_marketo_backstop({})
    assert await _state(lead_id) == ("held", reason)  # only the worker can re-decide it
    async with SessionLocal() as db, db.begin():
        await consent.mark_group_reevaluate(db, event_id, "pat.lane@example.com")
    await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("queued", None)
    await hold()
    await _edit(lead_id, company="Corrected Co")
    await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("queued", None)
    # A local hold replaces a worker hold.
    await hold()
    await _edit(lead_id, needs_review=True)
    await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("held", "review")


async def test_an_event_consent_mode_change_reevaluates_its_rows(marketo_on):
    from app.deps import CurrentUser

    owner = await _owner()
    event_id = await _event(owner, marketo_on)
    lead_id = await _lead(event_id, owner)
    await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("queued", None)
    actor = CurrentUser(id=owner, role="owner")
    async with SessionLocal() as db, db.begin():
        # An attendee consent event needs an active notice; this one's wording is fictional.
        notice = await consent.create_notice(
            db, actor=actor, request_id="t", region_key="eu", version="test-1",
            **FICTIONAL,
        )
    async with SessionLocal() as db, db.begin():
        await consent.set_event_consent(
            db, actor=actor, request_id="t", event_id=event_id,
            mode="attendee_opt_in", notice_ids=[notice.id],
        )
    await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("held", "consent_not_asked")


# --- requeue rules (MKT-4 a-d), attempts, and the backstop ------------------------------------ #


async def test_rule_a_never_synced_and_eligible_queues_a_full_run(marketo_on):
    owner = await _owner()
    event_id = await _event(owner, marketo_on)
    lead_id = await _lead(event_id, owner, needs_review=True)
    await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("held", "review")
    await _edit(lead_id, needs_review=False)
    await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("queued", None)
    assert await _run_kind(lead_id) == "full"


async def test_rule_b_a_payload_change_requeues_a_full_run_and_other_edits_do_not(marketo_on):
    owner = await _owner()
    event_id = await _event(owner, marketo_on)
    lead_id = await _lead(event_id, owner)
    await sweep_marketo_eligibility({})
    await _synced(lead_id)
    assert await _run_kind(lead_id) is None
    await _edit(lead_id, city="Nowhere")  # not part of the payload
    await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("synced", None)
    await _edit(lead_id, company="Renamed Co")
    await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("queued", None)
    assert await _run_kind(lead_id) == "full"


async def test_rule_c_a_generation_change_is_membership_only_when_bound(marketo_on):
    owner = await _owner()
    event_id = await _event(owner, marketo_on)
    bound = await _lead(event_id, owner, email="bound@example.com")
    unbound = await _lead(event_id, owner, email="unbound@example.com")
    await sweep_marketo_eligibility({})
    await _synced(bound)
    await _synced(unbound, person=False)
    await _sql("UPDATE event SET marketo_config_generation = 2 WHERE id = :id", id=event_id)
    await sweep_marketo_eligibility({})
    assert await _state(bound) == ("queued", None)
    assert await _run_kind(bound) == "membership"
    assert await _state(unbound) == ("queued", None)
    assert await _run_kind(unbound) == "full"


async def test_rule_c_dry_run_rows_are_never_synced_once_the_event_goes_live(marketo_on):
    owner = await _owner()
    event_id = await _event(owner, marketo_on, dry_run=True)
    lead_id = await _lead(event_id, owner)
    await sweep_marketo_eligibility({})
    await _synced(lead_id, person=False, mode="dry_run")
    await sweep_marketo_backstop({})
    assert await _state(lead_id) == ("dry_run", None)
    assert await _run_kind(lead_id) is None
    await _sql(
        "UPDATE event SET marketo_dry_run = false, marketo_config_generation = 2 WHERE id = :id",
        id=event_id,
    )
    await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("queued", None)
    assert await _run_kind(lead_id) == "full"


async def test_going_live_to_dry_run_keeps_synced_rows_and_runs_new_or_changed_rows_dry(
    marketo_on,
):
    owner = await _owner()
    event_id = await _event(owner, marketo_on)
    kept = await _lead(event_id, owner, email="kept@example.com")
    changed = await _lead(event_id, owner, email="changed@example.com")
    await sweep_marketo_eligibility({})
    await _synced(kept)
    await _synced(changed)
    await _sql(
        "UPDATE event SET marketo_dry_run = true, marketo_config_generation = 2 WHERE id = :id",
        id=event_id,
    )
    await _edit(changed, job_title="New Title")
    new = await _lead(event_id, owner, email="new@example.com")
    await sweep_marketo_eligibility({})
    await sweep_marketo_backstop({})
    assert await _state(kept) == ("synced", None)  # the facts remain true
    assert await _run_kind(kept) is None
    assert await _state(changed) == ("queued", None)
    assert await _state(new) == ("queued", None)


async def test_rule_d_regained_eligibility_restores_or_resumes_without_repeating_work(
    marketo_on,
):
    owner = await _owner()
    event_id = await _event(owner, marketo_on)
    complete = await _lead(event_id, owner, email="complete@example.com")
    upserted = await _lead(event_id, owner, email="upserted@example.com")
    await sweep_marketo_eligibility({})
    await _synced(complete)
    await _synced(upserted, phase="upserted")
    for lead_id in (complete, upserted):
        await _edit(lead_id, needs_review=True)
    await sweep_marketo_eligibility({})
    assert await _state(complete) == ("held", "review")
    assert await _state(upserted) == ("held", "review")
    for lead_id in (complete, upserted):
        await _edit(lead_id, needs_review=False)
    await sweep_marketo_eligibility({})
    assert await _state(complete) == ("synced", None)  # restored without a call
    assert await _state(upserted) == ("queued", None)
    assert await _run_kind(upserted) == "membership"  # never repeats the upsert


async def test_exhausted_attempts_fail_until_an_admin_resets_them(marketo_on):
    owner = await _owner()
    event_id = await _event(owner, marketo_on)
    lead_id = await _lead(event_id, owner)
    await sweep_marketo_eligibility({})
    await _sql(
        "UPDATE marketo_sync SET attempts = :n, last_error = 'Marketo 606: rate limit reached' "
        "WHERE lead_id = :id", n=settings.marketo_max_tries, id=lead_id,
    )
    await sweep_marketo_eligibility({})
    row = await _row(lead_id)
    assert (row.state, row.hold_reason) == ("failed", None)
    assert row.last_error == "Marketo 606: rate limit reached"  # the worker's, unchanged
    await _edit(lead_id, company="Edited Co")
    await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("failed", None)
    # A held lead says why it is held, whatever its attempts.
    await _edit(lead_id, needs_review=True)
    await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("held", "review")
    await _edit(lead_id, needs_review=False)
    await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("failed", None)


async def test_a_failed_row_with_attempts_left_requeues_only_when_the_lead_changes(marketo_on):
    owner = await _owner()
    event_id = await _event(owner, marketo_on)
    lead_id = await _lead(event_id, owner)
    await sweep_marketo_eligibility({})
    await _sql(
        "UPDATE marketo_sync s SET state = 'failed', attempts = 1, upsert_outcome = 'failed', "
        "upsert_code = 1006, snapshot_lead_updated_at = l.updated_at, claim_at = l.updated_at, "
        "last_error = 'Marketo 1006: field not found' "
        "FROM lead l WHERE l.id = s.lead_id AND s.lead_id = :id", id=lead_id,
    )
    await sweep_marketo_backstop({})
    async with SessionLocal() as db, db.begin():
        await consent.mark_group_reevaluate(db, event_id, "pat.lane@example.com")
    await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("failed", None)
    # Disabling and re-enabling the event is not a Retry: the failure comes back.
    await _sql("UPDATE event SET marketo_enabled = false WHERE id = :id", id=event_id)
    await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("held", "disabled")
    await _sql("UPDATE event SET marketo_enabled = true WHERE id = :id", id=event_id)
    await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("failed", None)
    # A correction made while the event is off still counts once the event is back on: the
    # evidence is the lead's version against the failed claim, not the sweep's last look.
    await _sql("UPDATE event SET marketo_enabled = false WHERE id = :id", id=event_id)
    await sweep_marketo_eligibility({})
    await _edit(lead_id, company="Fixed Co")
    await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("held", "disabled")
    await _sql("UPDATE event SET marketo_enabled = true WHERE id = :id", id=event_id)
    await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("queued", None)


async def test_a_queued_row_keeps_its_backoff(marketo_on):
    owner = await _owner()
    event_id = await _event(owner, marketo_on)
    lead_id = await _lead(event_id, owner)
    await sweep_marketo_eligibility({})
    await _sql(
        "UPDATE marketo_sync SET next_attempt_at = now() + interval '10 minutes' "
        "WHERE lead_id = :id", id=lead_id,
    )
    before = (await _row(lead_id)).next_attempt_at
    await _edit(lead_id, city="Elsewhere")
    await sweep_marketo_eligibility({})
    row = await _row(lead_id)
    assert row.state == "queued" and row.next_attempt_at == before


async def test_the_hourly_backstop_catches_a_missed_reevaluate_call(marketo_on):
    owner = await _owner()
    event_id = await _event(owner, marketo_on)
    lead_id = await _lead(event_id, owner)
    await sweep_marketo_eligibility({})
    await _synced(lead_id)
    # A decline in the group written by a path that forgot mark_group_reevaluate.
    await _lead(
        event_id, owner, email="Pat.Lane@example.com", dedup_state="duplicate",
        consent_decision="declined", consent_method="attendee_screen", consent_basis="none",
    )
    await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("synced", None)  # nothing told the sweep
    await sweep_marketo_backstop({})
    assert await _state(lead_id) == ("held", "consent_declined_group")


async def test_the_backstop_walks_past_the_per_run_batch_cap(marketo_on, monkeypatch):
    import app.worker as worker

    monkeypatch.setattr(marketo_sync, "SWEEP_BATCH", 2)
    monkeypatch.setattr(worker, "MARKETO_SWEEP_MAX_BATCHES", 1)
    owner = await _owner()
    event_id = await _event(owner, marketo_on)
    for n in range(5):
        await _lead(event_id, owner, email=f"held{n}@example.com", needs_review=True)
    assert await sweep_marketo_eligibility({}) == 2  # capped at one batch per run
    while await sweep_marketo_eligibility({}):
        pass
    assert await _count(MarketoSync) == 5
    assert await sweep_marketo_backstop({}) == 5  # every held row, across three batches


async def test_running_rows_belong_to_the_worker(marketo_on):
    owner = await _owner()
    event_id = await _event(owner, marketo_on)
    lead_id = await _lead(event_id, owner)
    await sweep_marketo_eligibility({})
    await _sql(
        "UPDATE marketo_sync SET state = 'running', claim_token = gen_random_uuid(), "
        "claim_at = now(), started_at = now(), attempts = 1 WHERE lead_id = :id", id=lead_id,
    )
    await _edit(lead_id, consent_decision="declined", consent_method="admin_declined")
    async with SessionLocal() as db, db.begin():
        await consent.mark_group_reevaluate(db, event_id, "pat.lane@example.com")
    await sweep_marketo_eligibility({})
    await sweep_marketo_backstop({})
    row = await _row(lead_id)
    assert row.state == "running" and row.reevaluate_at is not None


async def test_an_evaluation_clears_reevaluate_and_bumps_updated_at_only_on_change(marketo_on):
    owner = await _owner()
    event_id = await _event(owner, marketo_on)
    lead_id = await _lead(event_id, owner)
    await sweep_marketo_eligibility({})
    first = await _row(lead_id)
    async with SessionLocal() as db, db.begin():
        await consent.mark_group_reevaluate(db, event_id, "pat.lane@example.com")
    assert (await _row(lead_id)).reevaluate_at is not None
    assert await sweep_marketo_eligibility({}) == 1
    row = await _row(lead_id)
    assert row.reevaluate_at is None and row.updated_at == first.updated_at
    assert await sweep_marketo_eligibility({}) == 0  # converged: nothing left to look at


# --- mark_group_reevaluate (CON-6) ------------------------------------------------------------ #


async def test_mark_group_reevaluate_flags_every_row_of_the_same_event_email_group(marketo_on):
    owner = await _owner()
    event_id = await _event(owner, marketo_on)
    other_event = await _event(owner, marketo_on)
    member = await _lead(event_id, owner, email="sam.group@example.com")
    turned_duplicate = await _lead(event_id, owner, email="sam.second@example.com")
    stranger = await _lead(event_id, owner, email="lee.solo@example.com")
    elsewhere = await _lead(other_event, owner, email="sam.group@example.com")
    await sweep_marketo_eligibility({})
    # A row whose lead later became a duplicate of the group is still in the group.
    await _edit(turned_duplicate, email="Sam.Group@Example.com", dedup_state="duplicate")
    async with SessionLocal() as db, db.begin():
        assert await consent.mark_group_reevaluate(db, event_id, "sam.group@example.com") is None
    flagged = {
        lead_id: (await _row(lead_id)).reevaluate_at is not None
        for lead_id in (member, turned_duplicate, stranger, elsewhere)
    }
    assert flagged == {member: True, turned_duplicate: True, stranger: False, elsewhere: False}


async def test_mark_group_reevaluate_folds_case_in_postgres_on_both_sides(marketo_on):
    owner = await _owner()
    event_id = await _event(owner, marketo_on)
    member = await _lead(event_id, owner, email="Sam.Group@Example.com")
    stranger = await _lead(event_id, owner, email="lee.solo@example.com")
    await sweep_marketo_eligibility({})
    async with SessionLocal() as db, db.begin():
        await consent.mark_group_reevaluate(db, event_id, "SAM.group@EXAMPLE.com")
    assert (await _row(member)).reevaluate_at is not None
    assert (await _row(stranger)).reevaluate_at is None


# --- the payload (MKT-2) ---------------------------------------------------------------------- #


async def test_the_payload_is_raw_while_the_csv_stays_neutralized(marketo_on, monkeypatch):
    owner = await _owner()
    event_id = await _event(owner, marketo_on)
    lead_id = await _lead(
        event_id, owner, email="hostile@example.com", first_name='=HYPERLINK("x")',
        last_name="Doe", job_title="-2+3", company="+SUM(1)", phone_raw="@cmd", country=None,
        notes="=2+2 inside notes", hot_flag=True,
    )
    async with SessionLocal() as db, db.begin():
        db.add(LeadCustomValue(
            lead_id=lead_id, event_custom_field_id=uuid.uuid4(), key="booth_zone", value="B",
        ))
    async with SessionLocal() as db:
        lead = await db.get(Lead, lead_id)
    custom = {"booth_zone": "B"}
    values = marketo_values(lead, custom, "Yes")
    assert values["First Name"] == '=HYPERLINK("x")' and values["Company"] == "+SUM(1)"
    row = csv_row(lead, custom, None)
    assert row["First Name"] == "'=HYPERLINK(\"x\")" and row["Company"] == "'+SUM(1)"
    assert row == {k: ("'" + v if v and v[0] in "=+-@\t\r" else v) for k, v in values.items()}

    payload = marketo_sync.marketo_payload(lead, custom)
    assert payload == {
        "firstName": '=HYPERLINK("x")',
        "lastName": "Doe",
        "email": "hostile@example.com",
        "title": "-2+3",
        "company": "+SUM(1)",
        "phone": "@cmd",
    }  # empty values and unnamed fields are not sent; member status is the membership call
    digest = marketo_sync.payload_digest(payload)
    assert len(digest) == 64 and digest == marketo_sync.payload_digest(dict(payload))

    monkeypatch.setattr(settings, "marketo_field_conference_notes", "conferenceNotes__c")
    monkeypatch.setattr(settings, "marketo_field_list_upload_opt_in", "listUploadOptIn")
    named = marketo_sync.marketo_payload(lead, custom)
    assert named["conferenceNotes__c"] == "Notes: =2+2 inside notes; booth_zone: B; Hot lead: yes"
    # Legitimate interest, never asked: pushed without the opt-in (tests/test_marketo_opt_in.py).
    assert "listUploadOptIn" not in named
    assert marketo_sync.payload_digest(named) != digest


def test_the_check_digest_binds_connection_program_and_status():
    base = marketo_sync.check_digest("a" * 64, PROGRAM, STATUS)
    assert len(base) == 64
    assert base != marketo_sync.check_digest("b" * 64, PROGRAM, STATUS)
    assert base != marketo_sync.check_digest("a" * 64, PROGRAM + 1, STATUS)
    assert base != marketo_sync.check_digest("a" * 64, PROGRAM, STATUS + " ")


def test_hold_reasons_match_the_spec_and_cover_every_consent_hold():
    assert marketo_sync.HOLD_REASONS == (
        "no_email", "consent", "consent_pending", "consent_not_asked", "consent_declined",
        "consent_declined_group", "review", "extraction_pending", "duplicate",
        "marketo_suppressed", "marketo_ambiguous", "marketo_person_collision",
        "marketo_email_conflict", "connection_changed", "marketo_config", "disabled",
    )
    assert set(consent.HOLDS) <= set(marketo_sync.HOLD_REASONS)
    assert marketo_sync.WORKER_HOLDS == {
        "marketo_suppressed", "marketo_ambiguous", "marketo_person_collision",
        "marketo_email_conflict",
    }
