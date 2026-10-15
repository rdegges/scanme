"""Acceptance-gate checks for the Marketo sync rows (spec MKT-2–MKT-4), beyond the maker's tests.

They pin invariants rather than transitions: the schema and the Python hold list agree, a
converged sweep writes nothing, the sweep never waits on a lock and still walks past locked
rows, the group a mark flags is the group the hold query uses, and the deploy window leaves
Marketo off. No test reaches Marketo.
"""

import asyncio
import re
import uuid
from datetime import date

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from app.config import settings
from app.core import consent, marketo_sync
from app.core import events as event_ops
from app.core import leads as lead_ops
from app.core.marketo import connection_fingerprint
from app.database import SessionLocal
from app.deps import CurrentUser
from app.models import Event, Lead, MarketoConnection, MarketoPerson, MarketoSync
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
    _synced,
)
from tests.test_marketo_sync_races import _until_waiting
from tests.test_web_auth import browser as browser  # noqa: PLC0414 — reused fixture
from tests.test_web_leads import _ingest, _post
from tests.test_web_leads import _setup as _web_setup


@pytest.fixture
def marketo_on(monkeypatch):
    monkeypatch.setattr(settings, "marketo_provider", "stub")
    monkeypatch.setattr(settings, "marketo_base_url", "https://mkto.example")
    monkeypatch.setattr(settings, "marketo_client_id", "scanme-tests")
    return connection_fingerprint(settings)


async def _snapshot() -> dict:
    """Every column the sweep may write, per row."""
    async with SessionLocal() as db:
        rows = (await db.execute(select(MarketoSync))).scalars().all()
    return {
        r.lead_id: (
            r.state, r.hold_reason, r.updated_at, r.next_attempt_at, r.reevaluate_at,
            r.snapshot_lead_updated_at, r.attempts, r.phase, r.person_id,
        )
        for r in rows
    }


# --- the schema and the Python lists agree ---------------------------------------------------- #


async def _check_values(conn, name: str) -> set[str]:
    definition = (
        await conn.execute(
            text(
                "SELECT pg_get_constraintdef(c.oid) FROM pg_constraint c "
                "JOIN pg_class t ON t.oid = c.conrelid "
                "WHERE t.relname = 'marketo_sync' AND c.contype = 'c' "
                "AND pg_get_constraintdef(c.oid) LIKE :col"
            ),
            {"col": f"CHECK ((({name})::text = ANY ((ARRAY[%"},
        )
    ).scalar_one()
    return set(re.findall(r"'(\w+)'::", definition))


async def test_the_database_checks_allow_exactly_the_python_states_and_hold_reasons():
    """A reason the sweep can write but the CHECK refuses would fail the whole batch; a CHECK
    value Python never writes is dead schema. Either drift breaks this test."""
    async with SessionLocal() as db:
        assert await _check_values(db, "hold_reason") == set(marketo_sync.HOLD_REASONS)
        assert await _check_values(db, "state") == set(marketo_sync.STATES)


async def test_every_hold_reason_round_trips_through_the_schema(marketo_on):
    owner = await _owner()
    event_id = await _event(owner, marketo_on)
    lead_id = await _lead(event_id, owner)
    await sweep_marketo_eligibility({})
    for reason in marketo_sync.HOLD_REASONS:
        await _sql(
            "UPDATE marketo_sync SET state = 'held', hold_reason = :r WHERE lead_id = :id",
            r=reason, id=lead_id,
        )
        assert (await _row(lead_id)).hold_reason == reason
    for state in set(marketo_sync.STATES) - {"held"}:
        await _sql(
            "UPDATE marketo_sync SET state = :s, hold_reason = NULL WHERE lead_id = :id",
            s=state, id=lead_id,
        )
        assert (await _row(lead_id)).state == state


async def test_a_bound_person_cannot_be_deleted_and_a_deleted_lead_cascades_its_row(marketo_on):
    """MKT-3 schema claims: `person_id` refuses a deleted person, and the row goes with its
    lead even on a path that skips `remove()`."""
    owner = await _owner()
    event_id = await _event(owner, marketo_on)
    lead_id = await _lead(event_id, owner)
    await sweep_marketo_eligibility({})
    await _synced(lead_id)
    person_id = (await _row(lead_id)).person_id
    with pytest.raises(IntegrityError):
        await _sql("DELETE FROM marketo_person WHERE id = :p", p=person_id)
    await _sql("DELETE FROM lead WHERE id = :id", id=lead_id)
    assert await _row(lead_id) is None
    assert await _count(MarketoPerson) == 1  # only remove() takes the binding with it


# --- convergence ------------------------------------------------------------------------------ #


async def test_a_converged_sweep_writes_nothing_and_the_backstop_changes_nothing(marketo_on):
    """Every state the sweep can reach, then: the per-minute sweep finds no candidate, and the
    backstop re-reads synced and held rows without moving a single column."""
    owner = await _owner()
    live = await _event(owner, marketo_on)
    dry = await _event(owner, marketo_on, dry_run=True)
    attendee = await _event(owner, marketo_on, mode="attendee_opt_in")
    await _lead(live, owner, email="eligible@example.com")
    await _lead(live, owner, email=None)
    await _lead(live, owner, email="review@example.com", needs_review=True)
    await _lead(live, owner, email="ocr@example.com", extraction_state="failed")
    await _lead(
        live, owner, email="declined@example.com", consent_decision="declined",
        consent_method="admin_declined", consent_basis="none",
    )
    await _lead(attendee, owner, email="notasked@example.com")
    synced = await _lead(live, owner, email="synced@example.com")
    dry_synced = await _lead(dry, owner, email="dry@example.com")
    failed = await _lead(live, owner, email="failed@example.com")
    worker_held = await _lead(live, owner, email="suppressed@example.com")
    disabled_event = await _event(owner, marketo_on)
    disabled = await _lead(disabled_event, owner, email="off@example.com")
    await sweep_marketo_eligibility({})
    await _synced(synced)
    await _synced(dry_synced, person=False, mode="dry_run")
    await _sql(
        "UPDATE marketo_sync s SET state = 'failed', attempts = :n, claim_at = l.updated_at "
        "FROM lead l WHERE l.id = s.lead_id AND s.lead_id = :id",
        n=settings.marketo_max_tries, id=failed,
    )
    await _sql(
        "UPDATE marketo_sync s SET state = 'held', hold_reason = 'marketo_suppressed', "
        "snapshot_lead_updated_at = l.updated_at FROM lead l "
        "WHERE l.id = s.lead_id AND s.lead_id = :id", id=worker_held,
    )
    await _sql("UPDATE event SET marketo_enabled = false WHERE id = :id", id=disabled_event)
    await sweep_marketo_eligibility({})  # settles the disabled event
    assert (await _row(disabled)).hold_reason == "disabled"

    before = await _snapshot()
    assert len(before) == 11
    assert await sweep_marketo_eligibility({}) == 0
    await sweep_marketo_backstop({})
    assert await _snapshot() == before
    assert await sweep_marketo_eligibility({}) == 0


# --- the sweep never waits on a lock -------------------------------------------------------- #


async def _sweep_alone(connection):
    async with SessionLocal() as db, db.begin():
        return await marketo_sync.sweep_marketo_eligibility(db, connection)


async def _connection():
    async with SessionLocal() as db, db.begin():
        return await marketo_sync.register_connection(db)


async def test_a_sync_row_locked_by_a_mark_is_skipped_then_evaluated_next_run(marketo_on):
    owner = await _owner()
    event_id = await _event(owner, marketo_on)
    lead_id = await _lead(event_id, owner)
    await sweep_marketo_eligibility({})
    await _sql("UPDATE marketo_sync SET reevaluate_at = now() WHERE lead_id = :id", id=lead_id)
    connection = await _connection()
    holder = SessionLocal()
    try:
        await holder.begin()
        await consent.mark_group_reevaluate(holder, event_id, "pat.lane@example.com")
        batch = await asyncio.wait_for(_sweep_alone(connection), timeout=10)
        assert (batch.candidates, batch.evaluated) == (1, 0)  # seen, not waited for
        await holder.commit()
    finally:
        await holder.close()
    batch = await asyncio.wait_for(_sweep_alone(connection), timeout=10)
    assert batch.evaluated == 1
    assert (await _row(lead_id)).reevaluate_at is None


async def test_an_event_locked_for_a_config_change_does_not_block_the_sweep(marketo_on):
    owner = await _owner()
    event_id = await _event(owner, marketo_on)
    await _lead(event_id, owner)
    connection = await _connection()
    holder = SessionLocal()
    try:
        await holder.begin()
        await event_ops.lock_event(holder, event_id)
        batch = await asyncio.wait_for(_sweep_alone(connection), timeout=10)
        assert batch.created == 0  # its leads wait for the next run
        await holder.commit()
    finally:
        await holder.close()
    assert (await asyncio.wait_for(_sweep_alone(connection), timeout=10)).created == 1


async def test_a_full_batch_of_locked_leads_does_not_end_the_per_minute_walk(
    marketo_on, monkeypatch
):
    """`candidates`, not `evaluated`, decides whether another batch follows: a first batch
    whose leads are all locked must not hide the rows behind it until the next minute."""
    monkeypatch.setattr(marketo_sync, "SWEEP_BATCH", 2)
    owner = await _owner()
    event_id = await _event(owner, marketo_on)
    ids = sorted([await _lead(event_id, owner, email=f"p{n}@example.com") for n in range(4)])
    holder = SessionLocal()
    try:
        await holder.begin()
        for lead_id in ids[:2]:
            await lead_ops.lock_lead(holder, lead_id)
        evaluated = await asyncio.wait_for(sweep_marketo_eligibility({}), timeout=20)
        await holder.commit()
    finally:
        await holder.close()
    assert evaluated == 2
    assert [await _row(i) is not None for i in ids] == [False, False, True, True]
    assert await sweep_marketo_eligibility({}) == 2  # the locked two, on the next run


async def test_two_registrations_on_an_empty_registry_agree_on_one_row(marketo_on):
    first = SessionLocal()
    try:
        await first.begin()
        mine = await marketo_sync.register_connection(first)
        other = asyncio.create_task(_connection())
        await _until_waiting(other)  # the second insert waits on the uncommitted unique key
        await first.commit()
    finally:
        await first.close()
    theirs = await asyncio.wait_for(other, timeout=10)
    assert theirs == mine
    assert await _count(MarketoConnection) == 1


# --- the group a mark flags is the group the hold uses (CON-6) ------------------------------ #


@pytest.mark.parametrize(
    ("stored", "declined_as"),
    [
        ("sam.group@example.com", "SAM.Group@Example.COM"),
        ("émile.ñandú@example.com", "ÉMILE.ÑANDÚ@EXAMPLE.COM"),
        ("straße@example.com", "STRASSE@example.com"),
        ("ǆ.title@example.com", "ǅ.title@example.com"),
    ],
    ids=["ascii", "latin1", "sharp_s", "titlecase_digraph"],
)
async def test_mark_group_reevaluate_flags_exactly_the_leads_the_hold_query_groups(
    marketo_on, stored, declined_as
):
    """Whatever Postgres `lower()` does under this database's collation, the mark and the
    hold must agree: a primary held by a decline must be flagged when that decline's email
    group is marked, and a primary not held by it must not be."""
    owner = await _owner()
    event_id = await _event(owner, marketo_on)
    primary = await _lead(event_id, owner, email=stored)
    await _lead(
        event_id, owner, email=declined_as, dedup_state="duplicate",
        consent_decision="declined", consent_method="attendee_screen", consent_basis="none",
    )
    await sweep_marketo_eligibility({})
    await _sql("UPDATE marketo_sync SET reevaluate_at = NULL")
    async with SessionLocal() as db, db.begin():
        lead = await db.get(Lead, primary)
        held = (await consent.processing_hold(db, lead)) == "consent_declined_group"
        await consent.mark_group_reevaluate(db, event_id, declined_as)
    flagged = (await _row(primary)).reevaluate_at is not None
    assert flagged == held


# --- deletion edges ---------------------------------------------------------------------------- #


async def test_deleting_a_lead_with_no_email_deletes_its_held_row(marketo_on):
    owner = await _owner()
    event_id = await _event(owner, marketo_on)
    lead_id = await _lead(event_id, owner, email=None)
    await sweep_marketo_eligibility({})
    assert (await _row(lead_id)).hold_reason == "no_email"
    async with SessionLocal() as db, db.begin():
        lead = await db.get(Lead, lead_id)
        await lead_ops.remove(db, actor=CurrentUser(id=owner, role="owner"), request_id="t",
                              lead=lead)
    assert await _row(lead_id) is None
    assert await _count(MarketoSync) == 0


async def test_an_edit_while_running_is_picked_up_after_the_worker_releases_the_row(marketo_on):
    """The sweep leaves running rows alone; once the worker hands the row back, the edit made
    during the run is still seen (its snapshot is older than the lead)."""
    owner = await _owner()
    event_id = await _event(owner, marketo_on)
    lead_id = await _lead(event_id, owner)
    await sweep_marketo_eligibility({})
    await _sql(
        "UPDATE marketo_sync s SET state = 'running', claim_at = now(), "
        "snapshot_lead_updated_at = l.updated_at FROM lead l "
        "WHERE l.id = s.lead_id AND s.lead_id = :id", id=lead_id,
    )
    await _edit(lead_id, needs_review=True)
    await sweep_marketo_eligibility({})
    assert (await _row(lead_id)).state == "running"
    await _sql("UPDATE marketo_sync SET state = 'queued' WHERE lead_id = :id", id=lead_id)
    await sweep_marketo_eligibility({})
    row = await _row(lead_id)
    assert (row.state, row.hold_reason) == ("held", "review")


async def _lead_lock_waiters() -> int:
    async with SessionLocal() as db:
        return (
            await db.execute(
                text(
                    "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                    "AND wait_event_type = 'Lock' AND query LIKE '%FROM lead %FOR UPDATE%'"
                )
            )
        ).scalar_one()


async def test_a_portal_delete_that_loses_the_race_to_another_delete_is_404(browser, client):
    """The portal twin of the API's 404: the handler has read the lead and is waiting in
    `remove()` for the lead lock when another delete commits. That must be a 404, not a 500.
    The competing delete takes only the lead lock (as `remove()` does first) so the portal
    request is not parked earlier on the actor's user row by the activity record."""
    o, ev = await _web_setup(browser, client)
    lead = await _ingest(client, o, ev, email="twice.portal@example.com", last_name="Racer")
    lead_id = uuid.UUID(lead["id"])
    page = await browser.get(f"/admin/leads/{lead_id}")
    first = SessionLocal()
    try:
        await first.begin()
        await lead_ops.lock_lead(first, lead_id)
        await first.execute(text("DELETE FROM lead WHERE id = :id"), {"id": lead_id})
        blocked = asyncio.create_task(
            _post(browser, f"/admin/leads/{lead_id}/delete", page, confirm="1")
        )
        for _ in range(200):
            if await _lead_lock_waiters() or blocked.done():
                break
            await asyncio.sleep(0.05)
        assert not blocked.done(), "the portal delete did not wait for the lead lock"
        assert await _lead_lock_waiters() == 1  # parked in remove(), past the 404 lookup
        await first.commit()
    finally:
        await first.close()
    r = await asyncio.wait_for(blocked, timeout=20)
    assert r.status_code == 404, r.text


async def test_a_check_gone_stale_while_enabled_holds_a_synced_row_and_restores_it(marketo_on):
    """The program changes without a new Check (enabled stays true): the synced row holds
    `disabled`, and the matching Check brings it back to synced without a call (rule d)."""
    owner = await _owner()
    event_id = await _event(owner, marketo_on)
    lead_id = await _lead(event_id, owner)
    await sweep_marketo_eligibility({})
    await _synced(lead_id)
    await _sql(
        "UPDATE event SET marketo_check_digest = :d WHERE id = :id",
        id=event_id, d=marketo_sync.check_digest(marketo_on, PROGRAM + 1, STATUS),
    )
    await sweep_marketo_eligibility({})
    row = await _row(lead_id)
    assert (row.state, row.hold_reason) == ("held", "disabled")
    await _sql(
        "UPDATE event SET marketo_check_digest = :d WHERE id = :id",
        id=event_id, d=marketo_sync.check_digest(marketo_on, PROGRAM, STATUS),
    )
    await sweep_marketo_eligibility({})
    row = await _row(lead_id)
    assert (row.state, row.hold_reason, row.phase) == ("synced", None, "complete")


# --- the deploy window (old build writes at 0020) ------------------------------------------- #


async def test_an_event_and_lead_written_without_marketo_columns_stay_marketo_off(marketo_on):
    """A pre-0020 build keeps serving while 0020 is applied: its INSERTs name no Marketo
    column. Such an event must be off and its leads must get no sync row."""
    owner = await _owner()
    event_id = uuid.uuid4()
    await _sql(
        "INSERT INTO event (id, name, timezone, starts_at, created_by) "
        "VALUES (:id, 'Old Build Booth', 'UTC', :d, :u)",
        id=event_id, d=date(2026, 5, 4), u=owner,
    )
    await _lead(event_id, owner, email="old.build@example.com")
    async with SessionLocal() as db:
        event = await db.get(Event, event_id)
    assert (event.marketo_enabled, event.marketo_dry_run, event.marketo_config_generation) == (
        False, False, 0,
    )
    assert await sweep_marketo_eligibility({}) == 0
    assert await sweep_marketo_backstop({}) == 0
    assert await _count(MarketoSync) == 0


# --- run_kind, the pure rules (MKT-4 a-d) --------------------------------------------------- #


class _Row:
    def __init__(self, **kw):
        defaults = {
            "phase": "complete", "sent_mode": "live", "sent_payload_digest": "d",
            "person_id": uuid.uuid4(), "target_generation": 1,
        }
        self.__dict__.update(defaults | kw)


class _Ev:
    def __init__(self, dry=False, generation=1):
        self.marketo_dry_run, self.marketo_config_generation = dry, generation


@pytest.mark.parametrize(
    ("row", "event", "digest", "expected"),
    [
        ({"phase": None}, {}, "d", "full"),
        ({"phase": None}, {"dry": True}, "d", "full"),
        ({}, {}, "d", None),
        ({}, {}, "changed", "full"),
        ({"phase": "upserted"}, {}, "d", "membership"),
        ({"phase": "upserted", "person_id": None}, {}, "d", "full"),
        ({"phase": "upserted"}, {}, "changed", "full"),
        ({}, {"generation": 2}, "d", "membership"),
        ({"person_id": None}, {"generation": 2}, "d", "full"),
        ({"sent_mode": "dry_run"}, {}, "d", "full"),
        ({"sent_mode": "dry_run"}, {"dry": True}, "d", None),
        ({"sent_mode": "dry_run"}, {"dry": True, "generation": 2}, "d", "full"),
        ({}, {"dry": True, "generation": 2}, "d", None),
        ({}, {"dry": True}, "changed", "full"),
    ],
    ids=[
        "a_never_synced", "a_never_synced_dry", "nothing_to_send", "b_payload_changed",
        "d_upserted_resumes_membership", "d_upserted_unbound_is_full", "b_beats_d",
        "c_generation_bound", "c_generation_unbound", "c_dry_to_live", "dry_stays_dry",
        "dry_generation_redone", "live_to_dry_keeps_synced", "live_to_dry_changed_runs_dry",
    ],
)
def test_run_kind_table(row, event, digest, expected):
    assert marketo_sync.run_kind(_Row(**row), _Ev(**event), digest) == expected


def test_the_payload_digest_ignores_key_order_and_keeps_unicode():
    a = {"firstName": "Zoë", "company": "Fictional Co"}
    b = {"company": "Fictional Co", "firstName": "Zoë"}
    assert marketo_sync.payload_digest(a) == marketo_sync.payload_digest(b)
    assert marketo_sync.payload_digest(a) != marketo_sync.payload_digest(
        {"firstName": "Zoe", "company": "Fictional Co"}
    )

