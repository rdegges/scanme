"""Acceptance-gate tester checks for PR 8 part b (spec MKT-3, MKT-4, MKT-5): the edges the
maker's tests leave open. Settings bounds and the revision precondition, a connection change
while Check waits, the purge across several batches and past a locked row, two claims at once,
the claim's limit and order, a dry run that re-validates after the event or the lead moved,
and Retry's scope.

No test reaches Marketo. Check calls only `StubMarketoClient.check()`.
"""

import asyncio
import uuid
from datetime import timedelta

import pytest
from sqlalchemy import func, select, text

from app.config import settings
from app.core import events as event_ops
from app.core import marketo_sync
from app.core.marketo import StubMarketoClient, connection_fingerprint
from app.database import SessionLocal
from app.deps import CurrentUser
from app.models import AdminActivity, Event, Lead, MarketoPerson, MarketoSync
from app.worker import sweep_marketo_backstop, sweep_marketo_eligibility
from tests.test_marketo_controls import _bound_row, _retired
from tests.test_marketo_sync import (
    PROGRAM,
    STATUS,
    _digest,
    _edit,
    _event,
    _lead,
    _owner,
    _row,
    _sql,
    _state,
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
            (await db.execute(select(AdminActivity).where(AdminActivity.action == action)))
            .scalars()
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


# --- the settings write (MKT-5) -------------------------------------------------------------- #


async def test_the_program_id_must_be_a_positive_32_bit_integer(marketo_on):
    actor = await _actor()
    event_id = await _event(actor.id, marketo_on, enabled=False)
    for bad in (-1, 2**31, 5.0, "5"):
        with pytest.raises(marketo_sync.MarketoSettingsInvalid):
            await _settings(actor, event_id, program_id=bad, member_status=STATUS)
    assert (await _get(event_id)).marketo_program_id is None  # nothing was written
    await _settings(actor, event_id, program_id=2**31 - 1, member_status=STATUS)
    assert (await _get(event_id)).marketo_program_id == 2**31 - 1


async def test_the_member_status_limit_counts_characters_and_blank_means_unset(marketo_on):
    actor = await _actor()
    event_id = await _event(actor.id, marketo_on, enabled=False)
    wide = "É" * 79 + "😀"  # 80 characters, 162 UTF-8 bytes: the column is VARCHAR(80)
    await _settings(actor, event_id, program_id=PROGRAM, member_status=wide)
    assert (await _get(event_id)).marketo_member_status == wide
    with pytest.raises(marketo_sync.MarketoSettingsInvalid):
        await _settings(actor, event_id, member_status=wide + "É")
    await _settings(actor, event_id, member_status="   ")
    assert (await _get(event_id)).marketo_member_status is None
    with pytest.raises(marketo_sync.MarketoSettingsInvalid):
        await _settings(actor, event_id, member_status="  \t ", enabled=True)


async def test_a_padded_copy_of_the_same_status_is_not_a_retarget(marketo_on):
    actor = await _actor()
    event_id = await _event(actor.id, marketo_on)
    before = await _get(event_id)
    event = await _settings(actor, event_id, member_status=f"  {STATUS}  ", enabled=True)
    assert event.marketo_enabled is True and event.marketo_checked_at is not None
    after = await _get(event_id)
    assert after.marketo_config_generation == before.marketo_config_generation
    assert after.configuration_revision == before.configuration_revision
    assert await _activity("event.marketo_settings_changed") == []


async def test_a_settings_write_moves_the_revision_and_honours_the_precondition(marketo_on):
    actor = await _actor()
    event_id = await _event(actor.id, marketo_on)
    revision = (await _get(event_id)).configuration_revision
    with pytest.raises(event_ops.EventChanged):
        async with SessionLocal() as db, db.begin():
            await marketo_sync.set_marketo_settings(
                db, actor=actor, request_id="t", event_id=event_id, program_id=PROGRAM,
                member_status=STATUS, hot_member_status=None, dry_run=True, enabled=True,
                expected_revision=revision + 7,
            )
    assert (await _get(event_id)).marketo_dry_run is False
    async with SessionLocal() as db, db.begin():
        await marketo_sync.set_marketo_settings(
            db, actor=actor, request_id="t", event_id=event_id, program_id=PROGRAM,
            member_status=STATUS, hot_member_status=None, dry_run=True, enabled=True,
            expected_revision=revision,
        )
    event = await _get(event_id)
    assert (event.marketo_dry_run, event.configuration_revision) == (True, revision + 1)


async def test_settings_and_retry_for_a_missing_event_raise_not_found(marketo_on):
    actor = await _actor()
    missing = uuid.uuid4()
    with pytest.raises(event_ops.EventNotFound):
        async with SessionLocal() as db, db.begin():
            await marketo_sync.set_marketo_settings(
                db, actor=actor, request_id="t", event_id=missing, program_id=PROGRAM,
                member_status=STATUS, hot_member_status=None, dry_run=False, enabled=False,
            )
    with pytest.raises(event_ops.EventNotFound):
        async with SessionLocal() as db, db.begin():
            await marketo_sync.retry_failed(db, actor=actor, request_id="t", event_id=missing)
    client = StubMarketoClient()
    with pytest.raises(event_ops.EventNotFound):
        await marketo_sync.check_event(client, actor=actor, request_id="t", event_id=missing)
    assert client.calls == []


# --- Check (MKT-1, MKT-3) -------------------------------------------------------------------- #


async def test_check_refuses_when_the_connection_changes_while_marketo_answers(
    marketo_on, monkeypatch
):
    actor = await _actor()
    event_id = await _event(actor.id, marketo_on, enabled=False)
    await _settings(actor, event_id, program_id=PROGRAM, member_status=STATUS)

    class Switching(StubMarketoClient):
        async def check(self, program_id, status_name):
            checked = await super().check(program_id, status_name)
            # The deployment's Marketo instance changes while the old one is answering.
            monkeypatch.setattr(settings, "marketo_base_url", "https://new-mkto.example")
            return checked

    with pytest.raises(marketo_sync.MarketoCheckStale):
        await marketo_sync.check_event(
            Switching(), actor=actor, request_id="t", event_id=event_id
        )
    event = await _get(event_id)
    assert event.marketo_checked_at is None and event.marketo_check_digest is None
    assert await _activity("event.marketo_checked") == []


async def test_check_adopts_the_rows_of_a_disabled_event_and_keeps_them_held(
    marketo_on, monkeypatch
):
    actor = await _actor()
    event_id = await _event(actor.id, marketo_on)
    lead_id = await _lead(event_id, actor.id)
    await sweep_marketo_eligibility({})
    old_connection = (await _row(lead_id)).connection_id
    await _settings(actor, event_id, enabled=False)
    monkeypatch.setattr(settings, "marketo_base_url", "https://new-mkto.example")
    result = await marketo_sync.check_event(
        StubMarketoClient(), actor=actor, request_id="t", event_id=event_id
    )
    assert result.adopted == 1
    row = await _row(lead_id)
    assert row.connection_id != old_connection
    assert (row.state, row.hold_reason) == ("held", "disabled")  # adopted is not enabled


# --- the purge (MKT-3) ----------------------------------------------------------------------- #


async def test_the_backstop_purge_runs_batch_after_batch_until_none_is_left(marketo_on):
    actor = await _actor()
    event_id = await _event(actor.id, marketo_on)
    await _connection()
    expired = await _retired("31 days")
    total = 2 * marketo_sync.PURGE_BATCH + 101
    await _sql(
        "INSERT INTO marketo_person (id, connection_id, email_lower) "
        "SELECT gen_random_uuid(), :c, 'p' || g || '@example.com' FROM generate_series(1, :n) g",
        c=expired, n=total,
    )
    lead_id, _ = await _bound_row(event_id, actor.id, expired, "bound@example.com")
    await sweep_marketo_backstop({})
    async with SessionLocal() as db:
        left = (
            await db.execute(
                select(func.count()).select_from(MarketoPerson)
                .where(MarketoPerson.connection_id == expired)
            )
        ).scalar_one()
    assert left == 0
    assert (await _row(lead_id)).person_id is None


async def test_the_purge_skips_a_locked_row_and_its_person_without_waiting(marketo_on):
    actor = await _actor()
    event_id = await _event(actor.id, marketo_on)
    await _connection()
    expired = await _retired("31 days")
    lead_id, person_id = await _bound_row(event_id, actor.id, expired, "locked@example.com")
    async with SessionLocal() as holder, holder.begin():
        await holder.execute(
            text("SELECT 1 FROM marketo_sync WHERE lead_id = :id FOR UPDATE"), {"id": lead_id}
        )

        async def purge():
            async with SessionLocal() as db, db.begin():
                return await marketo_sync.purge_retired_persons(db)

        result = await asyncio.wait_for(purge(), timeout=10)
        assert (result.unbound, result.deleted) == (0, 0)
    assert (await _row(lead_id)).person_id == person_id
    async with SessionLocal() as db, db.begin():
        result = await marketo_sync.purge_retired_persons(db)
    assert (result.unbound, result.deleted) == (1, 1)


# --- the claim (MKT-4) ----------------------------------------------------------------------- #


async def test_two_claims_at_once_never_hand_out_the_same_row(marketo_on):
    owner = await _owner()
    event_id, first = await _queued(owner, marketo_on)
    second = await _lead(event_id, owner, email="second@example.com")
    await sweep_marketo_eligibility({})
    async with SessionLocal() as a, a.begin():
        mine = await marketo_sync.claim_rows(a, limit=1)
        assert len(mine) == 1
        theirs = await asyncio.wait_for(_claim(), timeout=10)
        assert {c.lead_id for c in mine} | {c.lead_id for c in theirs} == {first, second}
        assert not {c.lead_id for c in mine} & {c.lead_id for c in theirs}
    for claim in (*mine, *theirs):
        row = await _row(claim.lead_id)
        assert (row.state, row.claim_token, row.attempts) == ("running", claim.token, 1)


async def test_the_claim_takes_the_earliest_due_rows_up_to_its_limit(marketo_on):
    owner = await _owner()
    event_id = await _event(owner, marketo_on)
    ids = [await _lead(event_id, owner, email=f"due{n}@example.com") for n in range(3)]
    await sweep_marketo_eligibility({})
    for minutes, lead_id in zip((1, 3, 2), ids, strict=True):
        await _sql(
            "UPDATE marketo_sync SET next_attempt_at = now() - CAST(:age AS interval) "
            "WHERE lead_id = :id", age=timedelta(minutes=minutes), id=lead_id,
        )
    claims = await _claim(limit=2)
    assert {c.lead_id for c in claims} == {ids[1], ids[2]}  # the two waiting longest
    assert [c.lead_id for c in claims] == sorted(c.lead_id for c in claims)
    assert (await _row(ids[0])).state == "queued"


async def test_a_stale_failure_can_be_retried_and_claimed_again(marketo_on):
    owner = await _owner()
    event_id, lead_id = await _queued(owner, marketo_on)
    await _claim()
    await _sql(
        "UPDATE marketo_sync SET attempts = :n, started_at = now() - interval '1 day' "
        "WHERE lead_id = :id", n=settings.marketo_max_tries, id=lead_id,
    )
    assert await _claim() == []
    assert await _state(lead_id) == ("failed", None)
    async with SessionLocal() as db, db.begin():
        assert await marketo_sync.retry_failed(
            db, actor=CurrentUser(id=owner, role="owner"), request_id="t", event_id=event_id
        ) == 1
    await sweep_marketo_eligibility({})
    [claim] = await _claim()
    assert claim.lead_id == lead_id and claim.attempts == 1


async def test_a_release_with_an_unknown_reason_writes_nothing(marketo_on):
    owner = await _owner()
    _, lead_id = await _queued(owner, marketo_on)
    [claim] = await _claim()
    async with SessionLocal() as db, db.begin():
        with pytest.raises(ValueError):
            await marketo_sync.release_claim(db, claim, hold_reason="not_a_reason")
    row = await _row(lead_id)
    assert (row.state, row.claim_token, row.attempts) == ("running", claim.token, 1)


# --- the dry run (MKT-4) --------------------------------------------------------------------- #


async def test_a_dry_run_releases_a_row_whose_event_was_switched_off(marketo_on):
    owner = await _owner()
    actor = CurrentUser(id=owner, role="owner")
    event_id, lead_id = await _queued(owner, marketo_on, dry_run=True)
    [claim] = await _claim()
    await _settings(actor, event_id, enabled=False)
    outcome = await _dry(claim)
    assert not outcome.recorded and (outcome.state, outcome.hold_reason) == ("held", "disabled")
    row = await _row(lead_id)
    assert (row.state, row.claim_token, row.attempts, row.sent_mode) == (
        "held", None, 0, None,
    )


async def test_a_dry_run_releases_a_row_whose_connection_changed(marketo_on, monkeypatch):
    owner = await _owner()
    _, lead_id = await _queued(owner, marketo_on, dry_run=True)
    [claim] = await _claim()
    monkeypatch.setattr(settings, "marketo_base_url", "https://new-mkto.example")
    outcome = await _dry(claim)
    assert not outcome.recorded
    # MKT-5 ruling: registering the new connection disables the event, and the event gate
    # comes first. test_marketo_claim covers the connection_changed release.
    assert (outcome.state, outcome.hold_reason) == ("held", "disabled")
    assert (await _row(lead_id)).sent_payload_digest is None


async def test_a_dry_run_records_the_lead_version_it_ran_on(marketo_on):
    """An edit between the claim and the run that keeps the lead eligible: the record must
    describe the payload the run built, so the sweep neither repeats nor misses it."""
    owner = await _owner()
    _, lead_id = await _queued(owner, marketo_on, dry_run=True)
    [claim] = await _claim()
    await _edit(lead_id, company="Renamed Fictional Co")
    outcome = await _dry(claim)
    assert outcome.recorded
    row = await _row(lead_id)
    current = await _digest(lead_id)
    assert current != claim.payload_digest
    assert row.sent_payload_digest == current
    async with SessionLocal() as db:
        assert row.sent_lead_updated_at == (await db.get(Lead, lead_id)).updated_at
    await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("dry_run", None)
    assert await _claim() == []


def test_the_preview_counts_utf8_bytes_and_handles_an_empty_payload():
    preview = marketo_sync.dry_run_preview({"firstName": "Zoë😀"}, marketo_lead_id=None)
    assert [(f.name, f.size) for f in preview.fields] == [("firstName", 8)]  # Z, o, ë (2), 😀 (4)
    assert preview.record_bytes == len('{"firstName":"Zoë😀"}'.encode())
    empty = marketo_sync.dry_run_preview({}, marketo_lead_id=None)
    assert (empty.fields, empty.record_bytes, empty.partition) == ((), 2, "createOrUpdate")


# --- Retry (MKT-4) --------------------------------------------------------------------------- #


async def test_retry_touches_only_failed_rows_of_its_event(marketo_on):
    actor = await _actor()
    event_id = await _event(actor.id, marketo_on)
    other_event = await _event(actor.id, marketo_on)
    running = await _lead(event_id, actor.id, email="running@example.com")
    elsewhere = await _lead(other_event, actor.id, email="elsewhere@example.com")
    await sweep_marketo_eligibility({})
    claims = {c.lead_id: c for c in await _claim()}
    claim = claims[running]
    await _sql(
        "UPDATE marketo_sync SET state = 'failed', claim_token = NULL, "
        "attempts = :n WHERE lead_id = :id",
        n=settings.marketo_max_tries, id=elsewhere,
    )
    assert await _state(elsewhere) == ("failed", None)
    async with SessionLocal() as db, db.begin():
        assert await marketo_sync.retry_failed(
            db, actor=actor, request_id="t", event_id=event_id, lead_ids=[elsewhere]
        ) == 0
        assert await marketo_sync.retry_failed(
            db, actor=actor, request_id="t", event_id=event_id, lead_ids=[]
        ) == 0
        assert await marketo_sync.retry_failed(
            db, actor=actor, request_id="t", event_id=event_id
        ) == 0
    assert await _state(elsewhere) == ("failed", None)
    row = await _row(running)
    assert (row.state, row.claim_token) == ("running", claim.token)
    assert await _activity("marketo.retry_requested") == []
    async with SessionLocal() as db:
        assert (await db.get(MarketoSync, running)).attempts == 1
