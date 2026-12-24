"""A duplicate capture's decline under real two-transaction races, on both business-dedup
return paths of ingest (spec CON-4 Duplicates).

The pre-check path finds a committed primary and lands the decline under a refreshed lock on it;
the race there is with a decision on that primary. The concurrent-insert path loses the insert to
an uncommitted primary, waits for it, and then lands the decline on the winner. In every race the
first transaction holds its lock until Postgres shows the second one waiting, so the order is
forced, and a decline always wins. A capture that loses to itself (the same `client_uuid`) is a
replay, not a duplicate, and leaves the winner's decision alone. A primary whose email changes
while the decline waits is no longer this capture's primary, so the capture is stored on its own.
The last section races a notice's retirement with its assignment to an attendee consent event.
"""

import asyncio
import uuid

import pytest
from sqlalchemy import select, text

from app.api import events as events_api
from app.api import leads as leads_api
from app.core import consent
from app.core import leads as lead_ops
from app.database import SessionLocal
from app.deps import CurrentUser
from app.models import Event, Lead
from app.schemas import EventPatch, LeadCreate
from tests.helpers import auth, create_event, otp_login

DECIDED = "2026-05-04T17:05:00Z"
EMAIL = "race.dupe@example.com"


async def _setup(client):
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    owner_id = uuid.UUID((await client.get("/v1/me", headers=auth(tok))).json()["id"])
    member_tok = (await otp_login(client, "member@example.com"))["access_token"]
    member_id = uuid.UUID((await client.get("/v1/me", headers=auth(member_tok))).json()["id"])
    ev = uuid.UUID((await create_event(client, tok))["id"])
    owner = CurrentUser(id=owner_id, role="owner")
    async with SessionLocal() as db, db.begin():
        notice = await consent.create_notice(
            db, actor=owner, request_id="t", region_key="eu", title="Fictional booth notice",
            body="Made-up wording for automated tests. Not legal text.", agree_label="Okay",
            privacy_url="https://privacy.example.test/fictional", version="dupe-1",
            privacy_notice_version="pn-dupe-1",
        )
    return owner, CurrentUser(id=member_id, role="member"), ev, notice.id


def _capture(notice_id, decision, *, client_uuid=None, origin="capture_screen", email=EMAIL):
    return LeadCreate(
        client_uuid=client_uuid or uuid.uuid4(), captured_at="2026-05-04T10:00:00-07:00",
        source_type="manual", email=email, last_name="Dupe", company="Race Co",
        consent={"decision": decision, "notice_id": notice_id, "decided_at": DECIDED,
                 "origin": origin},
    )


async def _ingest(db, ev, actor, body, key=None):
    event = (await db.execute(select(Event).where(Event.id == ev))).scalar_one()
    return await leads_api.ingest_lead(db, event, actor, body, key or uuid.uuid4(), "t")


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


async def _in_own_transaction(work):
    async with SessionLocal() as db, db.begin():
        return await work(db)


async def _race(first, second):
    """Run `first` and keep its transaction open until `second` waits on a lock it holds, then
    commit `first`. Returns (first result, second result or its exception)."""
    db = SessionLocal()
    try:
        await db.begin()
        first_result = await first(db)
        blocked = asyncio.create_task(_in_own_transaction(second))
        for _ in range(200):
            if await _lock_waiters() >= 1 or blocked.done():
                break
            await asyncio.sleep(0.05)
        assert not blocked.done(), "the second transaction did not wait for the first"
        assert await _lock_waiters() >= 1
        await db.commit()
    finally:
        await db.close()
    [second_result] = await asyncio.wait_for(
        asyncio.gather(blocked, return_exceptions=True), timeout=20
    )
    return first_result, second_result


async def _lead(lead_id) -> Lead:
    async with SessionLocal() as db:
        return (await db.execute(select(Lead).where(Lead.id == lead_id))).scalar_one()


async def _primaries(ev) -> list[Lead]:
    async with SessionLocal() as db:
        return list(
            (await db.execute(select(Lead).where(Lead.event_id == ev))).scalars().all()
        )


# --- the pre-check path: a committed primary ------------------------------------------------ #


@pytest.mark.parametrize("decline_first", [False, True], ids=["grant_first", "decline_first"])
async def test_precheck_duplicate_decline_races_a_grant_on_a_granted_primary(
    client, decline_first
):
    owner, member, ev, notice_id = await _setup(client)
    created = await _in_own_transaction(
        lambda db: _ingest(db, ev, owner, _capture(notice_id, "granted"))
    )
    assert created[0] == 201
    primary_id = uuid.UUID(created[1]["id"])

    async def duplicate_decline(db):
        return await _ingest(db, ev, member, _capture(notice_id, "declined"))

    async def later_grant(db):
        return await consent.record_decision(
            db, actor=owner, request_id="t", lead_id=primary_id, decision="granted",
            method="attendee_screen_later", notice_id=notice_id, decided_at=None,
        )

    first, second = (duplicate_decline, later_grant) if decline_first else (
        later_grant, duplicate_decline
    )
    first_result, second_result = await _race(first, second)
    if decline_first:
        assert first_result[0] == 200 and first_result[1]["id"] == str(primary_id)
        assert isinstance(second_result, consent.ConsentDeclined), second_result
    else:
        assert not first_result.changed  # granted -> granted keeps the first evidence
        assert not isinstance(second_result, BaseException), second_result
        status_code, out, _ = second_result
        assert (status_code, out["id"], out["consent_decision"]) == (
            200, str(primary_id), "declined",
        )
    lead = await _lead(primary_id)
    assert (lead.consent_decision, lead.consent_method, lead.consent_decided_by) == (
        "declined", "duplicate_capture_declined", member.id,
    )
    assert [p.id for p in await _primaries(ev)] == [primary_id]  # no second row


# --- the concurrent-insert path: the primary is still uncommitted --------------------------- #


@pytest.mark.parametrize(
    ("primary_decision", "duplicate_decision"),
    [("granted", "declined"), ("declined", "granted")],
    ids=["duplicate_declines", "primary_declined"],
)
async def test_concurrent_insert_winner_gets_the_duplicate_decline(
    client, primary_decision, duplicate_decision
):
    owner, member, ev, notice_id = await _setup(client)

    async def primary(db):
        return await _ingest(db, ev, owner, _capture(notice_id, primary_decision))

    async def duplicate(db):
        return await _ingest(db, ev, member, _capture(notice_id, duplicate_decision))

    (first_status, first_out, _), second_result = await _race(primary, duplicate)
    assert first_status == 201
    assert not isinstance(second_result, BaseException), second_result
    status_code, out, _ = second_result
    assert (status_code, out["id"]) == (200, first_out["id"])  # the winner, not a second row
    assert out["consent_decision"] == "declined"
    lead = await _lead(uuid.UUID(first_out["id"]))
    expected = (
        ("duplicate_capture_declined", member.id) if duplicate_decision == "declined"
        else ("attendee_screen", owner.id)  # a grant on a duplicate never upgrades
    )
    assert (lead.consent_decision, lead.consent_method, lead.consent_decided_by) == (
        "declined", *expected,
    )
    assert len(await _primaries(ev)) == 1


async def test_a_capture_that_loses_the_insert_to_itself_is_not_a_duplicate(client):
    """Two sends of one capture (same `client_uuid`, different keys) race: the loser finds the
    winner by `client_uuid`. It must not fold its own body into the winner as a duplicate."""
    owner, _, ev, notice_id = await _setup(client)
    cu = uuid.uuid4()

    async def first(db):
        return await _ingest(db, ev, owner, _capture(notice_id, "granted", client_uuid=cu))

    async def second(db):
        return await _ingest(db, ev, owner, _capture(notice_id, "declined", client_uuid=cu))

    (first_status, first_out, _), second_result = await _race(first, second)
    assert first_status == 201
    assert not isinstance(second_result, BaseException), second_result
    status_code, out, _ = second_result
    assert (status_code, out["id"], out["consent_decision"]) == (200, first_out["id"], "granted")
    lead = await _lead(uuid.UUID(first_out["id"]))
    assert (lead.consent_decision, lead.consent_method) == ("granted", "attendee_screen")


async def test_a_duplicate_decline_skips_a_primary_whose_email_changed_while_it_waited(client):
    owner, member, ev, notice_id = await _setup(client)
    created = await _in_own_transaction(
        lambda db: _ingest(db, ev, owner, _capture(notice_id, "granted"))
    )
    primary_id = uuid.UUID(created[1]["id"])

    async def rename(db):
        return await lead_ops.correct(
            db, actor=owner, request_id="t", lead_id=primary_id, expected_updated_at=None,
            changes={"email": "someone.else@example.com"}, custom_values=None,
        )

    async def duplicate_decline(db):
        return await _ingest(db, ev, member, _capture(notice_id, "declined"))

    _, second = await _race(rename, duplicate_decline)
    assert not isinstance(second, BaseException), second
    status_code, out, _ = second
    assert status_code == 201 and out["id"] != str(primary_id)
    assert (out["email"], out["consent_decision"]) == (EMAIL, "declined")
    renamed = await _lead(primary_id)
    assert (renamed.email, renamed.consent_decision) == ("someone.else@example.com", "granted")


# --- a notice retired while it is being assigned (CON-2) ------------------------------------ #


@pytest.mark.parametrize("retire_first", [False, True], ids=["assign_first", "retire_first"])
async def test_retiring_a_notice_and_assigning_it_never_leave_an_attendee_event_empty(
    client, retire_first
):
    owner, _, ev, notice_id = await _setup(client)

    async def assign(db):
        return await consent.set_event_consent(
            db, actor=owner, request_id="t", event_id=ev, mode="attendee_opt_in",
            notice_ids=[notice_id],
        )

    async def retire(db):
        return await consent.retire_notice(db, actor=owner, request_id="t", notice_id=notice_id)

    first, second = (retire, assign) if retire_first else (assign, retire)
    _, second_result = await _race(first, second)
    assert isinstance(second_result, consent.ConsentInvalid), second_result
    async with SessionLocal() as db:
        mode = (await db.execute(select(Event.consent_mode).where(Event.id == ev))).scalar_one()
        active = [n for n in await consent.event_notices(db, ev) if n.retired_at is None]
    assert (mode, len(active)) == (("event_default", 0) if retire_first else ("attendee_opt_in", 1))


async def test_an_event_patch_takes_the_notice_lock_before_the_event_lock(client):
    """Notice retirement locks the notice, then the event. The event PATCH must take them in
    the same order, or the two deadlock and Postgres aborts one with a 500. While a notice is
    held, a PATCH that assigns it must wait without holding the event."""
    owner, _, ev, notice_id = await _setup(client)
    holder = SessionLocal()
    try:
        await holder.begin()
        await holder.execute(
            select(consent.ConsentNotice.id)
            .where(consent.ConsentNotice.id == notice_id)
            .with_for_update()
        )

        async def patch(db):
            body = EventPatch(consent_mode="attendee_opt_in", consent_notice_ids=[notice_id],
                              name="Renamed Booth")
            return await events_api.patch_event(ev, body, user=owner, db=db, request_id="t")

        blocked = asyncio.create_task(_in_own_transaction(patch))
        for _ in range(200):
            if await _lock_waiters() >= 1 or blocked.done():
                break
            await asyncio.sleep(0.05)
        assert not blocked.done(), "the PATCH did not wait for the notice"
        async with SessionLocal() as probe, probe.begin():
            free = (
                await probe.execute(
                    text("SELECT id FROM event WHERE id = :id FOR UPDATE NOWAIT"), {"id": ev}
                )
            ).scalar_one()
        assert free == ev  # the waiting PATCH holds no event lock
        await holder.commit()
    finally:
        await holder.close()
    out = await asyncio.wait_for(blocked, timeout=20)
    assert (out.consent_mode, out.name) == ("attendee_opt_in", "Renamed Booth")
