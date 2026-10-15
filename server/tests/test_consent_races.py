"""Decline precedence under real two-transaction races (spec CON-4, acceptance scenario 4).

Each race opens two database transactions on the same lead. The first records its decision and
holds the row lock; the second is started and confirmed to be blocked on that lock in Postgres
before the first commits. The order is therefore forced, not left to the scheduler, and both
orders are run. Whatever the order, a decline (even one with incomplete evidence) wins.
"""

import asyncio
import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import select, text

from app.core import consent
from app.database import SessionLocal
from app.deps import CurrentUser
from app.models import Lead
from tests.helpers import auth, create_event, otp_login

DECIDED_AT = datetime(2026, 5, 4, 17, 5, tzinfo=UTC)


async def _setup(client):
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    me = uuid.UUID((await client.get("/v1/me", headers=auth(tok))).json()["id"])
    ev = (await create_event(client, tok))["id"]
    owner = CurrentUser(id=me, role="owner")
    async with SessionLocal() as db, db.begin():
        notice = await consent.create_notice(
            db, actor=owner, request_id="t", region_key="eu", title="Fictional booth notice",
            body="Made-up wording for automated tests. Not legal text.", agree_label="Okay",
            privacy_url="https://privacy.example.test/fictional", version="race-1",
            privacy_notice_version="pn-race-1",
        )
    cu = str(uuid.uuid4())
    r = await client.post(
        f"/v1/events/{ev}/leads",
        json={"client_uuid": cu, "captured_at": "2026-05-04T10:00:00-07:00",
              "source_type": "manual", "email": "race.subject@example.com",
              "last_name": "Subject", "company": "Race Co"},
        headers={**auth(tok), "Idempotency-Key": cu},
    )
    assert r.status_code == 201, r.text
    return owner, notice.id, uuid.UUID(r.json()["id"])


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


async def _decide_in_own_transaction(**kwargs):
    async with SessionLocal() as db, db.begin():
        return await consent.record_decision(db, request_id="t", **kwargs)


async def _race(first: dict, second: dict):
    """Run `first` and hold its transaction open until `second` is blocked on the lead's row
    lock, then commit `first`. Returns (first result, second result or exception)."""
    db = SessionLocal()
    try:
        await db.begin()
        first_result = await consent.record_decision(db, request_id="t", **first)
        blocked = asyncio.create_task(_decide_in_own_transaction(**second))
        for _ in range(200):
            if await _lock_waiters() >= 1 or blocked.done():
                break
            await asyncio.sleep(0.05)
        assert not blocked.done(), "the second transaction did not wait for the row lock"
        assert await _lock_waiters() >= 1
        await db.commit()
    finally:
        await db.close()
    [second_result] = await asyncio.wait_for(
        asyncio.gather(blocked, return_exceptions=True), timeout=20
    )
    return first_result, second_result


def _grant(owner, notice_id, lead_id):
    return {
        "actor": owner, "lead_id": lead_id, "decision": "granted", "method": "attendee_screen",
        "notice_id": notice_id, "decided_at": DECIDED_AT,
    }


def _decline(owner, notice_id, lead_id, *, complete: bool):
    return {
        "actor": owner, "lead_id": lead_id, "decision": "declined",
        "method": "attendee_screen_later",
        "notice_id": notice_id if complete else uuid.uuid4(),  # unknown notice: incomplete
        "decided_at": DECIDED_AT if complete else None,
    }


@pytest.mark.parametrize("complete", [True, False], ids=["decline", "incomplete_decline"])
@pytest.mark.parametrize("decline_first", [False, True], ids=["grant_first", "decline_first"])
async def test_concurrent_grant_and_decline_end_declined_in_both_orders(
    client, complete, decline_first
):
    owner, notice_id, lead_id = await _setup(client)
    grant = _grant(owner, notice_id, lead_id)
    decline = _decline(owner, notice_id, lead_id, complete=complete)
    first, second = (decline, grant) if decline_first else (grant, decline)
    first_result, second_result = await _race(first, second)
    if decline_first:
        assert first_result.changed and first_result.lead.consent_decision == "declined"
        # The grant saw the committed decline through the refreshed lock and was refused.
        assert isinstance(second_result, consent.ConsentDeclined), second_result
    else:
        assert first_result.changed and first_result.lead.consent_decision == "granted"
        assert not isinstance(second_result, BaseException), second_result
        assert second_result.changed and second_result.lead.consent_decision == "declined"
        expected = () if complete else (consent.EVIDENCE_INCOMPLETE,)
        assert second_result.warnings == expected
    async with SessionLocal() as db:
        lead = (await db.execute(select(Lead).where(Lead.id == lead_id))).scalar_one()
        hold = await consent.processing_hold(db, lead)
    assert (lead.consent_decision, lead.consent_method) == ("declined", "attendee_screen_later")
    assert lead.consent_basis == "none" and hold == "consent_declined"
