"""Marketo admin controls: the enable gate, settings writes, Check with adoption, the
retired-connection purge, and Retry (spec MKT-3, MKT-4, MKT-5).

No test reaches Marketo. Check calls `StubMarketoClient.check()`; everything else makes no
client call at all. Rows the worker would write are seeded with SQL, as in test_marketo_sync.
"""

import json
import logging
import uuid

import pytest
from sqlalchemy import func, select, text

from app.config import settings
from app.core import marketo_sync
from app.core.marketo import MarketoError, StubMarketoClient, connection_fingerprint
from app.database import SessionLocal, engine
from app.deps import CurrentUser
from app.models import AdminActivity, Event, MarketoConnection, MarketoPerson, MarketoSync
from app.worker import sweep_marketo_backstop, sweep_marketo_eligibility
from tests.test_marketo_sync import (
    PROGRAM,
    STATUS,
    _edit,
    _event,
    _lead,
    _owner,
    _row,
    _run_kind,
    _sql,
    _state,
    _synced,
)


@pytest.fixture
def marketo_on(monkeypatch):
    monkeypatch.setattr(settings, "marketo_provider", "stub")
    monkeypatch.setattr(settings, "marketo_base_url", "https://mkto.example")
    monkeypatch.setattr(settings, "marketo_client_id", "scanme-tests")
    return connection_fingerprint(settings)


async def _actor() -> CurrentUser:
    return CurrentUser(id=await _owner(), role="owner")


async def _get(event_id) -> Event:
    async with SessionLocal() as db:
        return await db.get(Event, event_id)


async def _activity(action) -> list[AdminActivity]:
    async with SessionLocal() as db:
        return list(
            (
                await db.execute(
                    select(AdminActivity)
                    .where(AdminActivity.action == action)
                    .order_by(AdminActivity.occurred_at)
                )
            ).scalars()
        )


async def _settings(actor, event_id, **values):
    current = await _get(event_id)
    body = {
        "program_id": current.marketo_program_id,
        "member_status": current.marketo_member_status,
        "hot_member_status": None,
        "dry_run": current.marketo_dry_run,
        "enabled": current.marketo_enabled,
    } | values
    async with SessionLocal() as db, db.begin():
        return await marketo_sync.set_marketo_settings(
            db, actor=actor, request_id="t", event_id=event_id, **body
        )


async def _check(actor, event_id, client=None):
    return await marketo_sync.check_event(
        client or StubMarketoClient(), actor=actor, request_id="t", event_id=event_id
    )


# --- the enable gate (MKT-5) ----------------------------------------------------------------- #


async def test_enabling_needs_a_check_for_this_connection_program_and_status(
    marketo_on, monkeypatch
):
    actor = await _actor()
    event_id = await _event(actor.id, marketo_on, enabled=False)
    await _settings(actor, event_id, program_id=PROGRAM, member_status=STATUS)
    with pytest.raises(marketo_sync.MarketoCheckRequired):
        await _settings(actor, event_id, enabled=True)
    # A stored Check for another program does not count.
    await _sql(
        "UPDATE event SET marketo_checked_at = now(), marketo_check_digest = :d WHERE id = :id",
        id=event_id, d=marketo_sync.check_digest(marketo_on, PROGRAM + 1, STATUS),
    )
    with pytest.raises(marketo_sync.MarketoCheckRequired):
        await _settings(actor, event_id, enabled=True)
    # Nor does one for another connection.
    other = connection_fingerprint(
        settings.model_copy(update={"marketo_base_url": "https://other-mkto.example"})
    )
    await _sql(
        "UPDATE event SET marketo_check_digest = :d WHERE id = :id",
        id=event_id, d=marketo_sync.check_digest(other, PROGRAM, STATUS),
    )
    with pytest.raises(marketo_sync.MarketoCheckRequired):
        await _settings(actor, event_id, enabled=True)
    assert (await _get(event_id)).marketo_enabled is False

    await _check(actor, event_id)
    event = await _settings(actor, event_id, enabled=True)
    assert event.marketo_enabled is True
    assert marketo_sync.event_live(await _get(event_id), marketo_on)

    # With Marketo disabled there is no connection to have checked against.
    await _settings(actor, event_id, enabled=False)
    monkeypatch.setattr(settings, "marketo_provider", "disabled")
    with pytest.raises(marketo_sync.MarketoCheckRequired):
        await _settings(actor, event_id, enabled=True)


async def test_a_program_or_status_change_clears_the_check_and_disables(marketo_on):
    actor = await _actor()
    event_id = await _event(actor.id, marketo_on)
    before = await _get(event_id)
    event = await _settings(actor, event_id, member_status="Attended")
    assert (event.marketo_enabled, event.marketo_checked_at, event.marketo_check_digest) == (
        False, None, None,
    )
    assert event.marketo_config_generation == before.marketo_config_generation + 1
    [row] = await _activity("event.marketo_settings_changed")
    assert set(row.changed_fields) == {
        "marketo_member_status", "marketo_enabled", "marketo_checked_at", "marketo_check_digest",
    }

    # A save that keeps "enabled" ticked while retargeting still disables: the old Check
    # proved the old target only. Enabling again needs a Check for the new one.
    await _sql(
        "UPDATE event SET marketo_enabled = true, marketo_checked_at = now(), "
        "marketo_check_digest = :d WHERE id = :id",
        id=event_id, d=marketo_sync.check_digest(marketo_on, PROGRAM, "Attended"),
    )
    event = await _settings(actor, event_id, program_id=PROGRAM + 5, enabled=True)
    assert (event.marketo_enabled, event.marketo_checked_at) == (False, None)
    with pytest.raises(marketo_sync.MarketoCheckRequired):
        await _settings(actor, event_id, enabled=True)
    assert len(await _activity("event.marketo_settings_changed")) == 2


async def test_every_settings_write_bumps_the_generation_and_marks_the_event_rows(marketo_on):
    actor = await _actor()
    event_id = await _event(actor.id, marketo_on)
    other_event = await _event(actor.id, marketo_on)
    lead_id = await _lead(event_id, actor.id)
    other_lead = await _lead(other_event, actor.id, email="other@example.com")
    await sweep_marketo_eligibility({})
    generation = (await _get(event_id)).marketo_config_generation

    await _settings(actor, event_id, dry_run=True)
    assert (await _get(event_id)).marketo_config_generation == generation + 1
    assert (await _row(lead_id)).reevaluate_at is not None
    assert (await _row(other_lead)).reevaluate_at is None
    await _settings(actor, event_id, enabled=False)
    assert (await _get(event_id)).marketo_config_generation == generation + 2
    # A save that changes nothing is not a settings change.
    await _settings(actor, event_id)
    assert (await _get(event_id)).marketo_config_generation == generation + 2
    rows = await _activity("event.marketo_settings_changed")
    assert [r.changed_fields for r in rows] == [["marketo_dry_run"], ["marketo_enabled"]]


async def test_settings_values_are_validated_and_never_reach_activity(marketo_on):
    actor = await _actor()
    event_id = await _event(actor.id, marketo_on, enabled=False)
    for bad in ({"program_id": 0}, {"program_id": True}, {"member_status": "x" * 81}):
        with pytest.raises(marketo_sync.MarketoSettingsInvalid):
            await _settings(actor, event_id, **bad)
    with pytest.raises(marketo_sync.MarketoSettingsInvalid):
        await _settings(actor, event_id, member_status=None, enabled=True)
    await _settings(actor, event_id, program_id=4242, member_status="  Sentinel Status QZ  ")
    event = await _get(event_id)
    assert event.marketo_member_status == "Sentinel Status QZ"
    for row in await _activity("event.marketo_settings_changed"):
        dumped = json.dumps([row.changed_fields, row.counts, row.request_id])
        assert "Sentinel" not in dumped and "4242" not in dumped


# --- Check (MKT-1, MKT-5) -------------------------------------------------------------------- #


class _ProbeClient(StubMarketoClient):
    """Counts the sessions of the test database that sit inside a transaction while Marketo
    is answering. The probe's own connection is excluded."""

    seen: int | None = None

    async def check(self, program_id, status_name):
        checked = await super().check(program_id, status_name)
        self.seen = await _open_transactions()
        return checked


async def _open_transactions() -> int:
    async with engine.connect() as conn:
        return (
            await conn.execute(
                text(
                    "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                    "AND pid <> pg_backend_pid() AND state LIKE 'idle in transaction%'"
                )
            )
        ).scalar_one()


async def test_check_holds_no_transaction_open_while_marketo_answers(marketo_on):
    actor = await _actor()
    event_id = await _event(actor.id, marketo_on, enabled=False)
    await _settings(actor, event_id, program_id=PROGRAM, member_status=STATUS)
    # Positive control: the probe sees a session that is waiting inside a transaction.
    async with SessionLocal() as db, db.begin():
        await db.execute(text("SELECT 1"))
        assert await _open_transactions() >= 1
    probe = _ProbeClient()
    result = await _check(actor, event_id, probe)
    assert probe.calls == ["check", "describe_lead_fields"] and probe.seen == 0
    event = await _get(event_id)
    assert event.marketo_checked_at == result.checked_at
    assert event.marketo_check_digest == marketo_sync.check_digest(marketo_on, PROGRAM, STATUS)
    [row] = await _activity("event.marketo_checked")
    assert row.changed_fields == ["marketo_check_digest", "marketo_checked_at"]
    assert row.counts == {"adopted": 0}


async def test_a_failed_check_writes_nothing(marketo_on):
    actor = await _actor()
    event_id = await _event(actor.id, marketo_on, enabled=False)
    await _settings(actor, event_id, program_id=PROGRAM, member_status=STATUS)
    client = StubMarketoClient()
    client.fail_next("check", MarketoError("601"))
    with pytest.raises(MarketoError):
        await _check(actor, event_id, client)
    event = await _get(event_id)
    assert event.marketo_checked_at is None and event.marketo_check_digest is None
    assert await _activity("event.marketo_checked") == []


async def test_check_refuses_when_the_settings_change_while_marketo_answers(marketo_on):
    actor = await _actor()
    event_id = await _event(actor.id, marketo_on, enabled=False)
    await _settings(actor, event_id, program_id=PROGRAM, member_status=STATUS)

    class Racing(StubMarketoClient):
        async def check(self, program_id, status_name):
            checked = await super().check(program_id, status_name)
            # A colleague retargets the event while the Check is in flight. This would wait
            # forever if check_event held the event lock across the call.
            await _settings(actor, event_id, member_status="Attended")
            return checked

    with pytest.raises(marketo_sync.MarketoCheckStale):
        await _check(actor, event_id, Racing())
    event = await _get(event_id)
    assert event.marketo_member_status == "Attended" and event.marketo_checked_at is None


async def test_check_needs_marketo_and_a_program_and_status(marketo_on, monkeypatch):
    actor = await _actor()
    event_id = await _event(actor.id, marketo_on, enabled=False)
    client = StubMarketoClient()
    with pytest.raises(marketo_sync.MarketoSettingsInvalid):
        await _check(actor, event_id, client)
    monkeypatch.setattr(settings, "marketo_provider", "disabled")
    with pytest.raises(marketo_sync.MarketoUnavailable):
        await _check(actor, event_id, client)
    assert client.calls == []


# --- a connection change and adoption (MKT-3, MKT-5) ---------------------------------------- #


async def _register():
    async with SessionLocal() as db, db.begin():
        return await marketo_sync.register_connection(db)


async def _queued_rows() -> int:
    async with SessionLocal() as db:
        return (
            await db.execute(
                select(func.count()).select_from(MarketoSync).where(MarketoSync.state == "queued")
            )
        ).scalar_one()


async def test_a_connection_change_holds_until_check_adopts_the_rows_unbound(
    marketo_on, monkeypatch
):
    """MKT-5: a new connection disables the event and clears its Check. Check adopts the rows
    but leaves them held; only an explicit Enable sends to the new instance."""
    actor = await _actor()
    await _register()
    event_id = await _event(actor.id, marketo_on)
    synced = await _lead(event_id, actor.id, email="synced@example.com")
    review = await _lead(event_id, actor.id, email="review@example.com")
    failed = await _lead(event_id, actor.id, email="failed@example.com")
    await sweep_marketo_eligibility({})
    await _synced(synced)
    await _synced(review)
    await _sql(
        "UPDATE marketo_sync SET state = 'failed', attempts = :n, upsert_outcome = 'failed', "
        "upsert_code = 1006, last_error = 'Marketo 1006: field not found', claim_at = now() "
        "WHERE lead_id = :id", n=settings.marketo_max_tries, id=failed,
    )
    old = await _row(synced)
    old_person = old.person_id
    before = await _get(event_id)

    # The instance changes: the registry disables the event and clears its Check.
    monkeypatch.setattr(settings, "marketo_base_url", "https://new-mkto.example")
    new_fp = connection_fingerprint(settings)
    await _register()
    event = await _get(event_id)
    assert (event.marketo_enabled, event.marketo_checked_at, event.marketo_check_digest) == (
        False, None, None,
    )
    assert event.marketo_config_generation == before.marketo_config_generation + 1
    assert event.configuration_revision == before.configuration_revision + 1
    [row] = await _activity("event.marketo_settings_changed")
    assert (row.actor_id, row.request_id, row.target_id) == (None, None, event_id)
    assert set(row.changed_fields) == {
        "marketo_enabled", "marketo_checked_at", "marketo_check_digest",
    }
    with pytest.raises(marketo_sync.MarketoCheckRequired):
        await _settings(actor, event_id, enabled=True)
    await sweep_marketo_eligibility({})
    assert await _state(synced) == ("held", "disabled")
    assert (await _row(synced)).person_id == old_person  # facts stay until adoption
    await _edit(review, needs_review=True)

    # Check adopts the rows: unbound, facts cleared, and still held.
    result = await _check(actor, event_id)
    assert result.adopted == 3
    assert not marketo_sync.event_live(await _get(event_id), new_fp)
    for lead_id in (synced, failed):
        row = await _row(lead_id)
        assert (row.state, row.hold_reason) == ("held", "disabled")
        assert row.connection_id != old.connection_id
        assert row.person_id is None and row.phase is None and row.target_generation is None
        assert row.attempts == 0 and row.claim_token is None and row.claim_at is None
        assert (row.sent_payload_digest, row.sent_lead_updated_at, row.sent_mode) == (
            None, None, None,
        )
        assert (row.upsert_outcome, row.upsert_code, row.membership_outcome) == (None, None, None)
        assert (row.last_error, row.synced_at) == (None, None)
    assert await _state(review) == ("held", "disabled")  # the event gate comes first
    assert await _queued_rows() == 0
    [row] = await _activity("event.marketo_checked")
    assert row.counts == {"adopted": 3}
    # The old person stays until the purge; nothing new points at it.
    async with SessionLocal() as db:
        assert await db.get(MarketoPerson, old_person) is not None

    # An explicit Enable sends to the new instance: a fresh lookup and a full run.
    await _settings(actor, event_id, enabled=True)
    assert marketo_sync.event_live(await _get(event_id), new_fp)
    await sweep_marketo_eligibility({})
    for lead_id in (synced, failed):
        row = await _row(lead_id)
        assert (row.state, row.hold_reason, row.person_id) == ("queued", None, None)
        assert await _run_kind(lead_id) == "full"
    assert await _state(review) == ("held", "review")


async def test_a_check_under_a_new_connection_does_not_make_the_event_live(
    marketo_on, monkeypatch
):
    """The red-team probe: enabled under A, switched to B, checked under B."""
    actor = await _actor()
    await _register()
    event_id = await _event(actor.id, marketo_on)
    lead_id = await _lead(event_id, actor.id)
    await sweep_marketo_eligibility({})
    await _synced(lead_id)
    monkeypatch.setattr(settings, "marketo_base_url", "https://new-mkto.example")
    await _check(actor, event_id)
    await sweep_marketo_eligibility({})
    assert not marketo_sync.event_live(await _get(event_id), connection_fingerprint(settings))
    assert await _queued_rows() == 0
    assert await _state(lead_id) == ("held", "disabled")


async def test_registering_the_same_connection_again_changes_nothing(marketo_on):
    actor = await _actor()
    await _register()
    event_id = await _event(actor.id, marketo_on)
    before = await _get(event_id)
    await _register()
    event = await _get(event_id)
    assert event.marketo_enabled is True
    assert event.marketo_config_generation == before.marketo_config_generation
    assert event.configuration_revision == before.configuration_revision
    assert await _activity("event.marketo_settings_changed") == []


async def test_the_first_registration_ever_disables_nothing(marketo_on):
    actor = await _actor()
    event_id = await _event(actor.id, marketo_on)  # checked before any registry row exists
    before = await _get(event_id)
    await _register()
    event = await _get(event_id)
    assert event.marketo_enabled is True and event.marketo_check_digest is not None
    assert event.marketo_config_generation == before.marketo_config_generation
    assert await _activity("event.marketo_settings_changed") == []


async def test_switching_back_to_an_earlier_connection_disables_again(marketo_on, monkeypatch):
    actor = await _actor()
    await _register()
    event_id = await _event(actor.id, marketo_on)
    monkeypatch.setattr(settings, "marketo_base_url", "https://new-mkto.example")
    await _register()
    assert (await _get(event_id)).marketo_enabled is False
    await _check(actor, event_id)
    await _settings(actor, event_id, enabled=True)
    assert (await _get(event_id)).marketo_enabled is True
    monkeypatch.setattr(settings, "marketo_base_url", "https://mkto.example")
    await _register()
    event = await _get(event_id)
    assert (event.marketo_enabled, event.marketo_checked_at, event.marketo_check_digest) == (
        False, None, None,
    )
    assert len(await _activity("event.marketo_settings_changed")) == 3  # off, on, off


async def test_adoption_fences_out_a_worker_still_running_under_the_old_connection(
    marketo_on, monkeypatch
):
    actor = await _actor()
    event_id = await _event(actor.id, marketo_on)
    lead_id = await _lead(event_id, actor.id)
    await sweep_marketo_eligibility({})
    async with SessionLocal() as db, db.begin():
        [claim] = await marketo_sync.claim_rows(db)
    monkeypatch.setattr(settings, "marketo_base_url", "https://new-mkto.example")
    assert (await _check(actor, event_id)).adopted == 1
    async with SessionLocal() as db, db.begin():
        assert await marketo_sync.release_claim(db, claim) is False
    row = await _row(lead_id)
    assert (row.state, row.hold_reason, row.claim_token, row.attempts) == (
        "held", "disabled", None, 0,
    )


async def test_adoption_touches_only_this_event_and_only_old_connection_rows(
    marketo_on, monkeypatch
):
    actor = await _actor()
    await _register()
    event_id = await _event(actor.id, marketo_on)
    other_event = await _event(actor.id, marketo_on)
    old = await _lead(event_id, actor.id, email="old@example.com")
    elsewhere = await _lead(other_event, actor.id, email="elsewhere@example.com")
    await sweep_marketo_eligibility({})
    await _synced(old)
    await _synced(elsewhere)
    old_connection = (await _row(elsewhere)).connection_id
    monkeypatch.setattr(settings, "marketo_base_url", "https://new-mkto.example")
    first = await _check(actor, event_id)
    assert first.adopted == 1
    await sweep_marketo_eligibility({})
    assert (await _row(elsewhere)).connection_id == old_connection
    assert (await _row(elsewhere)).person_id is not None
    assert await _state(elsewhere) == ("held", "disabled")
    # A second Check finds nothing left to adopt.
    assert (await _check(actor, event_id)).adopted == 0


# --- the retired-connection purge (MKT-3) ---------------------------------------------------- #


async def _retired(age: str) -> uuid.UUID:
    connection_id = uuid.uuid4()
    await _sql(
        "INSERT INTO marketo_connection (id, connection_fp, first_seen_at, retired_at) "
        f"VALUES (:id, :fp, now() - interval '90 days', now() - interval '{age}')",
        id=connection_id, fp=uuid.uuid4().hex * 2,
    )
    return connection_id


async def _bound_row(event_id, owner, connection_id, email) -> tuple[uuid.UUID, uuid.UUID]:
    lead_id = await _lead(event_id, owner, email=email)
    person_id = uuid.uuid4()
    await _sql(
        "INSERT INTO marketo_person (id, connection_id, email_lower, marketo_lead_id) "
        "VALUES (:p, :c, lower(:e), 99)",
        p=person_id, c=connection_id, e=email,
    )
    await _sql(
        "INSERT INTO marketo_sync (lead_id, event_id, connection_id, person_id, state, "
        "hold_reason, phase) VALUES (:l, :ev, :c, :p, 'held', 'connection_changed', 'complete')",
        l=lead_id, ev=event_id, c=connection_id, p=person_id,
    )
    return lead_id, person_id


async def test_the_purge_removes_persons_retired_more_than_30_days_ago_only(marketo_on):
    actor = await _actor()
    event_id = await _event(actor.id, marketo_on)
    async with SessionLocal() as db, db.begin():
        await marketo_sync.register_connection(db)
    expired = await _retired("30 days 1 minute")
    recent = await _retired("29 days 23 hours 59 minutes")
    gone_lead, gone_person = await _bound_row(event_id, actor.id, expired, "gone@example.com")
    kept_lead, kept_person = await _bound_row(event_id, actor.id, recent, "kept@example.com")
    unbound_person = uuid.uuid4()
    await _sql(
        "INSERT INTO marketo_person (id, connection_id, email_lower) "
        "VALUES (:p, :c, 'x@example.com')",
        p=unbound_person, c=expired,
    )
    current_lead = await _lead(event_id, actor.id, email="current@example.com")
    await sweep_marketo_eligibility({})
    await _synced(current_lead)
    current_person = (await _row(current_lead)).person_id

    async with SessionLocal() as db, db.begin():
        result = await marketo_sync.purge_retired_persons(db)
    assert (result.unbound, result.deleted) == (1, 2)
    async with SessionLocal() as db:
        persons = set((await db.execute(select(MarketoPerson.id))).scalars())
    assert persons == {kept_person, current_person}
    gone = await _row(gone_lead)
    assert gone is not None and gone.person_id is None  # the row stays; its binding does not
    assert (await _row(kept_lead)).person_id == kept_person
    async with SessionLocal() as db:
        assert await db.get(MarketoConnection, expired) is not None  # the registry keeps it
    async with SessionLocal() as db, db.begin():
        again = await marketo_sync.purge_retired_persons(db)
    assert (again.unbound, again.deleted) == (0, 0)


@pytest.mark.parametrize("provider", ["stub", "disabled"])
async def test_the_hourly_backstop_runs_the_purge_also_with_marketo_off(
    marketo_on, monkeypatch, provider
):
    actor = await _actor()
    event_id = await _event(actor.id, marketo_on)
    async with SessionLocal() as db, db.begin():
        await marketo_sync.register_connection(db)
    expired = await _retired("31 days")
    lead_id, person_id = await _bound_row(event_id, actor.id, expired, "gone@example.com")
    # Turning Marketo off must not keep a retired instance's bindings past their 30 days.
    monkeypatch.setattr(settings, "marketo_provider", provider)
    await sweep_marketo_backstop({})
    async with SessionLocal() as db:
        assert await db.get(MarketoPerson, person_id) is None
    assert (await _row(lead_id)).person_id is None


async def test_the_purge_never_touches_the_configured_connection(marketo_on, monkeypatch):
    """Switching back to a connection retired long ago makes it current again with its
    bindings (MKT-3). A purge that runs before the registry notices must keep them."""
    actor = await _actor()
    event_id = await _event(actor.id, marketo_on)
    returning = await _retired("45 days")
    await _sql(
        "UPDATE marketo_connection SET connection_fp = :fp WHERE id = :id",
        fp=marketo_on, id=returning,
    )
    lead_id, person_id = await _bound_row(event_id, actor.id, returning, "back@example.com")
    async with SessionLocal() as db, db.begin():
        result = await marketo_sync.purge_retired_persons(db)
    assert (result.unbound, result.deleted) == (0, 0)
    await sweep_marketo_backstop({})
    async with SessionLocal() as db:
        assert await db.get(MarketoPerson, person_id) is not None
        assert (await db.get(MarketoConnection, returning)).retired_at is None
    assert (await _row(lead_id)).person_id == person_id
    # Once Marketo is off, no connection is configured, and a retired one is purged.
    await _sql("UPDATE marketo_connection SET retired_at = now() - interval '31 days'")
    monkeypatch.setattr(settings, "marketo_provider", "disabled")
    await sweep_marketo_backstop({})
    async with SessionLocal() as db:
        assert await db.get(MarketoPerson, person_id) is None


async def test_a_purge_failure_never_skips_the_backstop_reevaluation(
    marketo_on, monkeypatch, caplog
):
    actor = await _actor()
    event_id = await _event(actor.id, marketo_on)
    lead_id = await _lead(event_id, actor.id)
    await sweep_marketo_eligibility({})
    await _synced(lead_id)
    # A change written without moving updated_at or marking the row: only the backstop sees it.
    await _sql("UPDATE lead SET needs_review = true WHERE id = :id", id=lead_id)

    async def broken(db, **kwargs):
        raise RuntimeError("the purge broke")

    monkeypatch.setattr(marketo_sync, "purge_retired_persons", broken)
    # Alembic's fileConfig (conftest migrations) disables loggers that already exist.
    monkeypatch.setattr(logging.getLogger("app.worker"), "disabled", False)
    await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("synced", None)
    await sweep_marketo_backstop({})
    assert await _state(lead_id) == ("held", "review")
    assert "marketo purge failed" in caplog.text


# --- Retry (MKT-4) --------------------------------------------------------------------------- #


async def test_retry_resets_attempts_and_requeues_failed_rows_only(marketo_on):
    actor = await _actor()
    event_id = await _event(actor.id, marketo_on)
    exhausted = await _lead(event_id, actor.id, email="exhausted@example.com")
    membership = await _lead(event_id, actor.id, email="membership@example.com")
    fine = await _lead(event_id, actor.id, email="fine@example.com")
    await sweep_marketo_eligibility({})
    await _sql(
        "UPDATE marketo_sync SET attempts = :n, last_error = 'Marketo 606: rate limit reached' "
        "WHERE lead_id = :id",
        n=settings.marketo_max_tries, id=exhausted,
    )
    await _synced(membership, phase="upserted")
    await _sql(
        "UPDATE marketo_sync SET membership_outcome = 'failed', membership_code = 1013, "
        "claim_at = now() WHERE lead_id = :id", id=membership,
    )
    await _synced(fine)
    await sweep_marketo_eligibility({})
    assert await _state(exhausted) == ("failed", None)
    assert await _state(membership) == ("failed", None)

    async with SessionLocal() as db, db.begin():
        n = await marketo_sync.retry_failed(db, actor=actor, request_id="t", event_id=event_id)
    assert n == 2
    for lead_id in (exhausted, membership):
        row = await _row(lead_id)
        assert (row.state, row.attempts, row.next_attempt_at is not None) == ("queued", 0, True)
        assert row.last_error is None  # the failure no longer describes the row
    assert await _run_kind(membership) == "membership"  # resumes; never repeats the upsert
    assert await _state(fine) == ("synced", None)
    [row] = await _activity("marketo.retry_requested")
    assert (row.target_type, row.target_id, row.counts) == ("event", event_id, {"rows": 2})

    # The sweep keeps the retried rows queued, also through a hold that comes and goes.
    await sweep_marketo_eligibility({})
    assert await _state(membership) == ("queued", None)
    await _sql("UPDATE event SET marketo_enabled = false WHERE id = :id", id=event_id)
    await sweep_marketo_eligibility({})
    await _sql("UPDATE event SET marketo_enabled = true WHERE id = :id", id=event_id)
    await sweep_marketo_eligibility({})
    assert await _state(membership) == ("queued", None)

    # Nothing failed: nothing to do and nothing recorded.
    async with SessionLocal() as db, db.begin():
        assert await marketo_sync.retry_failed(
            db, actor=actor, request_id="t", event_id=event_id
        ) == 0
    assert len(await _activity("marketo.retry_requested")) == 1


async def test_retry_of_one_lead_leaves_the_other_failures(marketo_on):
    actor = await _actor()
    event_id = await _event(actor.id, marketo_on)
    one = await _lead(event_id, actor.id, email="one@example.com")
    two = await _lead(event_id, actor.id, email="two@example.com")
    await sweep_marketo_eligibility({})
    await _sql("UPDATE marketo_sync SET attempts = :n", n=settings.marketo_max_tries)
    await sweep_marketo_eligibility({})
    async with SessionLocal() as db, db.begin():
        n = await marketo_sync.retry_failed(
            db, actor=actor, request_id="t", event_id=event_id, lead_ids=[one]
        )
    assert n == 1
    assert await _state(one) == ("queued", None)
    assert await _state(two) == ("failed", None)


async def test_the_admin_actions_are_registered():
    from app.core import activity

    for action in (
        "event.marketo_settings_changed", "event.marketo_checked", "marketo.retry_requested",
    ):
        assert action in activity.ACTIONS
