"""Lead deletion, corrections, and the OCR writeback against the Marketo sync rows (MKT-3/MKT-4).

The races open two real transactions. The first holds its locks; the second is confirmed to be
waiting on a lock in Postgres (or to have finished without waiting) before the first commits,
so each order is forced rather than left to the scheduler.
"""

import asyncio
import re
import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import event as sa_event
from sqlalchemy import select, text

from app.config import settings
from app.core import consent, marketo_sync
from app.core import leads as lead_ops
from app.core.marketo import connection_fingerprint
from app.database import SessionLocal, engine
from app.deps import CurrentUser
from app.models import Lead, MarketoConnection, MarketoPerson, MarketoSync
from app.worker import sweep_marketo_eligibility
from tests.helpers import auth, create_event, otp_login
from tests.test_extraction import _ingest_photo, _patch_storage, _run_worker, _use_stub


@pytest.fixture
def marketo_on(monkeypatch):
    monkeypatch.setattr(settings, "marketo_provider", "stub")
    monkeypatch.setattr(settings, "marketo_base_url", "https://mkto.example")
    monkeypatch.setattr(settings, "marketo_client_id", "scanme-tests")
    return connection_fingerprint(settings)


async def _sql(statement: str, **params):
    async with SessionLocal() as db, db.begin():
        return await db.execute(text(statement), params)


async def _setup(client, fp):
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    me = uuid.UUID((await client.get("/v1/me", headers=auth(tok))).json()["id"])
    events = []
    for program, name in ((1001, "Booth One"), (1002, "Booth Two")):  # one program, one event
        event_id = uuid.UUID((await create_event(client, tok, name=name))["id"])
        await _sql(
            "UPDATE event SET marketo_enabled = true, marketo_program_id = :program, "
            "marketo_member_status = 'Visited Booth', marketo_checked_at = now(), "
            "marketo_check_digest = :digest WHERE id = :id",
            id=event_id, program=program,
            digest=marketo_sync.check_digest(fp, program, "Visited Booth"),
        )
        events.append(event_id)
    return tok, CurrentUser(id=me, role="owner"), events


async def _lead(event_id, owner, email, **extra) -> uuid.UUID:
    async with SessionLocal() as db, db.begin():
        lead = Lead(
            event_id=event_id, captured_by=owner.id, client_uuid=uuid.uuid4(), email=email,
            last_name="Racer", company="Race Co", consent_basis="legitimate_interest",
            captured_at=datetime(2026, 5, 4, 17, 0, tzinfo=UTC), **extra,
        )
        db.add(lead)
        await db.flush()
        return lead.id


async def _bind(lead_ids, email) -> uuid.UUID:
    """Bind rows to one Marketo person, as the worker's upsert checkpoint would."""
    async with SessionLocal() as db, db.begin():
        connection = (
            await db.execute(
                select(MarketoConnection.id).where(MarketoConnection.retired_at.is_(None))
            )
        ).scalar_one()
        person = MarketoPerson(connection_id=connection, email_lower=email, marketo_lead_id=42)
        db.add(person)
        await db.flush()
        for lead_id in lead_ids:
            await db.execute(
                text("UPDATE marketo_sync SET person_id = :p WHERE lead_id = :id"),
                {"p": person.id, "id": lead_id},
            )
        return person.id


async def _exists(model, key) -> bool:
    async with SessionLocal() as db:
        return await db.get(model, key) is not None


async def _lock_waiters() -> int:
    async with SessionLocal() as db:
        return (
            await db.execute(
                text(
                    "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                    "AND wait_event_type = 'Lock' AND state = 'active'"
                )
            )
        ).scalar_one()


async def _until_waiting(task) -> None:
    for _ in range(200):
        if await _lock_waiters() >= 1 or task.done():
            break
        await asyncio.sleep(0.05)
    assert not task.done(), "the second transaction did not wait for the first one's lock"


async def _remove(owner, lead_id):
    async with SessionLocal() as db, db.begin():
        lead = await db.get(Lead, lead_id)
        await lead_ops.remove(db, actor=owner, request_id="t", lead=lead)


# --- deletion (MKT-3 binding retention, MKT-4 lock order) ------------------------------------- #


async def test_deleting_a_lead_deletes_its_row_and_an_orphaned_person_only(client, marketo_on):
    tok, owner, (one, two) = await _setup(client, marketo_on)
    first = await _lead(one, owner, "shared.person@example.com")
    second = await _lead(two, owner, "shared.person@example.com")
    lonely = await _lead(one, owner, "lonely@example.com")
    await sweep_marketo_eligibility({})
    shared = await _bind([first, second], "shared.person@example.com")
    r = await client.delete(f"/v1/leads/{first}", headers=auth(tok))
    assert r.status_code == 204, r.text
    assert not await _exists(MarketoSync, first)
    assert await _exists(MarketoPerson, shared)  # still bound to the other event's lead
    r = await client.delete(f"/v1/leads/{second}", headers=auth(tok))
    assert r.status_code == 204, r.text
    assert not await _exists(MarketoSync, second)
    assert not await _exists(MarketoPerson, shared)  # the last lead took the binding with it
    r = await client.delete(f"/v1/leads/{lonely}", headers=auth(tok))
    assert r.status_code == 204, r.text
    assert not await _exists(MarketoSync, lonely)


async def test_remove_locks_lead_image_sync_person_in_order_and_marks_the_group(
    client, marketo_on, monkeypatch
):
    tok, owner, (one, _) = await _setup(client, marketo_on)
    me = (await client.get("/v1/me", headers=auth(tok))).json()["id"]
    lead_id = await _lead(
        one, owner, "Locked.Order@example.com", image_object_key=f"{me}/{uuid.uuid4()}.jpg",
    )
    await sweep_marketo_eligibility({})
    await _bind([lead_id], "locked.order@example.com")
    marks: list[tuple] = []
    real_mark = consent.mark_group_reevaluate

    async def spy(db, event_id, *emails):
        marks.append((event_id, *emails))
        await real_mark(db, event_id, *emails)

    monkeypatch.setattr(consent, "mark_group_reevaluate", spy)
    locks: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany):
        if re.search(r"\bFOR (UPDATE|SHARE)\b", statement):
            locks.append(re.search(r"\bFROM (\w+)", statement).group(1))

    sa_event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        r = await client.delete(f"/v1/leads/{lead_id}", headers=auth(tok))
    finally:
        sa_event.remove(engine.sync_engine, "before_cursor_execute", record)
    assert r.status_code == 204, r.text
    assert marks == [(one, "Locked.Order@example.com")]  # Postgres folds the case
    order = [t for i, t in enumerate(locks) if t not in locks[:i]]
    assert order == ["lead", "capture_image", "marketo_sync", "marketo_person"]


@pytest.mark.parametrize("remove_first", [True, False], ids=["remove_first", "sweep_first"])
async def test_delete_racing_the_sweep_ends_with_no_row_and_no_orphan(
    client, marketo_on, remove_first
):
    tok, owner, (one, _) = await _setup(client, marketo_on)
    lead_id = await _lead(one, owner, "race.delete@example.com")
    await sweep_marketo_eligibility({})
    person = await _bind([lead_id], "race.delete@example.com")
    await _sql("UPDATE marketo_sync SET reevaluate_at = now() WHERE lead_id = :id", id=lead_id)
    async with SessionLocal() as db, db.begin():
        connection = await marketo_sync.register_connection(db)

    async def sweep_in_own_transaction():
        async with SessionLocal() as db, db.begin():
            return await marketo_sync.sweep_marketo_eligibility(db, connection)

    first = SessionLocal()
    try:
        await first.begin()
        if remove_first:
            lead = await first.get(Lead, lead_id)
            await lead_ops.remove(first, actor=owner, request_id="t", lead=lead)
            # The sweep skips the locked lead instead of waiting behind the delete.
            batch = await asyncio.wait_for(sweep_in_own_transaction(), timeout=10)
            assert batch.evaluated == 0
        else:
            batch = await marketo_sync.sweep_marketo_eligibility(first, connection)
            assert batch.evaluated == 1
            blocked = asyncio.create_task(
                client.delete(f"/v1/leads/{lead_id}", headers=auth(tok))
            )
            await _until_waiting(blocked)
        await first.commit()
    finally:
        await first.close()
    if not remove_first:
        r = await asyncio.wait_for(blocked, timeout=20)
        assert r.status_code == 204, r.text
    await sweep_marketo_eligibility({})
    assert not await _exists(Lead, lead_id)
    assert not await _exists(MarketoSync, lead_id)
    assert not await _exists(MarketoPerson, person)


async def test_a_delete_that_loses_the_race_to_another_delete_is_404_not_500(
    client, marketo_on
):
    tok, owner, (one, _) = await _setup(client, marketo_on)
    lead_id = await _lead(one, owner, "twice@example.com")
    await sweep_marketo_eligibility({})
    first = SessionLocal()
    try:
        await first.begin()
        lead = await first.get(Lead, lead_id)
        await lead_ops.remove(first, actor=owner, request_id="t", lead=lead)
        await first.flush()
        blocked = asyncio.create_task(client.delete(f"/v1/leads/{lead_id}", headers=auth(tok)))
        await _until_waiting(blocked)
        await first.commit()
    finally:
        await first.close()
    r = await asyncio.wait_for(blocked, timeout=20)
    assert r.status_code == 404, r.text


# --- corrections (CON-6 invalidation with real rows) ------------------------------------------ #


async def test_an_email_change_race_in_correct_returns_409_not_500(client, marketo_on):
    tok, owner, (one, _) = await _setup(client, marketo_on)
    winner = await _lead(one, owner, "winner.old@example.com")
    loser = await _lead(one, owner, "loser.old@example.com")
    await sweep_marketo_eligibility({})
    first = SessionLocal()
    try:
        await first.begin()
        await lead_ops.correct(
            first, actor=owner, request_id="t", lead_id=winner, expected_updated_at=None,
            changes={"email": "taken.new@example.com"}, custom_values=None,
        )
        blocked = asyncio.create_task(
            client.patch(
                f"/v1/leads/{loser}", json={"email": "taken.new@example.com"}, headers=auth(tok)
            )
        )
        await _until_waiting(blocked)
        await first.commit()
    finally:
        await first.close()
    r = await asyncio.wait_for(blocked, timeout=20)
    assert r.status_code == 409, r.text
    async with SessionLocal() as db:
        flagged = dict(
            (await db.execute(select(MarketoSync.lead_id, MarketoSync.reevaluate_at))).all()
        )
    assert flagged[winner] is not None  # its new group was marked
    assert flagged[loser] is None  # the refused change marked nothing


async def test_an_email_correction_locks_both_groups_in_one_ordered_statement(
    client, marketo_on
):
    """Two group marks would each be ordered but not ordered together, so a correction could
    deadlock with another multi-row mark (a consent-mode change) that locks the same rows."""
    tok, owner, (one, _) = await _setup(client, marketo_on)
    corrected = await _lead(one, owner, "before@example.com")
    old_group = await _lead(one, owner, "before@example.com", dedup_state="duplicate")
    new_group = await _lead(one, owner, "after@example.com", dedup_state="duplicate")
    await sweep_marketo_eligibility({})
    for lead_id in (old_group, new_group):  # rows of leads that later became duplicates
        await _sql(
            "INSERT INTO marketo_sync (lead_id, event_id, connection_id, state) "
            "SELECT :id, event_id, connection_id, 'queued' FROM marketo_sync WHERE lead_id = :c",
            id=lead_id, c=corrected,
        )
    locks: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany):
        if re.search(r"\bFOR UPDATE\b", statement) and "marketo_sync" in statement:
            locks.append(statement)

    sa_event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        r = await client.patch(
            f"/v1/leads/{corrected}", json={"email": "after@example.com"}, headers=auth(tok)
        )
    finally:
        sa_event.remove(engine.sync_engine, "before_cursor_execute", record)
    assert r.status_code == 200, r.text
    assert len(locks) == 1 and "ORDER BY marketo_sync.lead_id" in locks[0]
    async with SessionLocal() as db:
        flagged = dict(
            (await db.execute(select(MarketoSync.lead_id, MarketoSync.reevaluate_at))).all()
        )
    assert all(flagged[i] is not None for i in (corrected, old_group, new_group))


# --- the OCR writeback (CON-6 call site) ------------------------------------------------------ #


@pytest.fixture
def reevaluations(monkeypatch):
    calls: list[tuple] = []
    real_mark = consent.mark_group_reevaluate

    async def spy(db, event_id, *emails):
        calls.append((str(event_id), *emails))
        await real_mark(db, event_id, *emails)

    monkeypatch.setattr(consent, "mark_group_reevaluate", spy)
    return calls


async def test_ocr_writeback_marks_the_group_when_it_writes_an_email(
    client, monkeypatch, reevaluations
):
    _use_stub(monkeypatch)
    _patch_storage(monkeypatch, b"\xff\xd8not-json-canned-card")
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    ev = (await create_event(client, tok))["id"]
    lead_id, key = await _ingest_photo(client, tok, ev)
    await _run_worker(client, tok, lead_id, key)
    assert reevaluations == [(ev, "ada@analyticalengines.example")]


async def test_ocr_writeback_leaves_the_groups_alone_when_email_and_dedup_stay(
    client, monkeypatch, reevaluations
):
    _use_stub(monkeypatch)
    _patch_storage(monkeypatch, b"\xff\xd8not-json-canned-card")
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    ev = (await create_event(client, tok))["id"]
    lead_id, key = await _ingest_photo(client, tok, ev, email="rep.typed@example.com")
    await _run_worker(client, tok, lead_id, key)
    assert reevaluations == []


async def test_ocr_writeback_marks_the_group_when_a_capture_becomes_a_duplicate(
    client, monkeypatch, reevaluations
):
    _use_stub(monkeypatch)
    _patch_storage(monkeypatch, b"\xff\xd8not-json-canned-card")
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    ev = (await create_event(client, tok))["id"]
    cu = str(uuid.uuid4())
    r = await client.post(
        f"/v1/events/{ev}/leads",
        json={"client_uuid": cu, "captured_at": "2026-05-04T10:00:00-07:00",
              "source_type": "manual", "email": "ada@analyticalengines.example",
              "last_name": "Lovelace", "company": "Analytical Engines"},
        headers={**auth(tok), "Idempotency-Key": cu},
    )
    assert r.status_code == 201, r.text
    lead_id, key = await _ingest_photo(client, tok, ev)
    await _run_worker(client, tok, lead_id, key)
    async with SessionLocal() as db:
        assert (await db.get(Lead, uuid.UUID(lead_id))).dedup_state == "duplicate"
    assert reevaluations == [(ev, "ada@analyticalengines.example")]
