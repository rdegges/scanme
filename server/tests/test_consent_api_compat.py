"""The consent API is additive (spec §7): a client that never sends `consent` sees exactly the
lead fields it saw before, and a capture queued before the deploy still matches its idempotency
receipt when it is retried after it.

This file deliberately imports nothing from the consent code, so the same tests run unchanged
against a build from before the consent API and pass there too.
"""

import uuid

from sqlalchemy import select

from app.core.users import display_name
from app.database import SessionLocal
from app.models import SyncReceipt
from tests.helpers import auth, create_event, otp_login

# LeadOut's keys before the consent API, in declaration order.
EXISTING_KEYS = (
    "has_capture_image", "id", "client_uuid", "event_id", "captured_by", "email", "first_name",
    "last_name", "company", "job_title", "phone_raw", "country", "linkedin_url", "notes",
    "hot_flag", "scorable", "source_type", "extraction_state", "needs_review", "consent_basis",
    "consent_method", "dedup_state", "captured_at", "created_at", "updated_at", "updated_by",
    "captured_by_name", "updated_by_name", "custom_values",
)

# A body exactly as a build from before the consent API sends it. Its digest below was
# computed on that build: `request_hash(LeadCreate(**PRE_CONSENT_BODY).model_dump_json())`.
PRE_CONSENT_BODY = {
    "client_uuid": "6f1c2d3e-4b5a-4c6d-8e7f-90a1b2c3d4e5",
    "captured_at": "2026-05-04T10:00:00-07:00",
    "source_type": "manual",
    "email": "Pre.Deploy@example.com",
    "first_name": "Pre",
    "last_name": "Deploy",
    "company": "Fictional Co",
    "opted_in": True,
    "custom_values": [],
}
PRE_CONSENT_DIGEST = "facd65f17b74848823b828fe1762b6b2c4a8c841a6fd8a4711ea9648ee03f42f"


async def _owner(client):
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    me = (await client.get("/v1/me", headers=auth(tok))).json()
    return tok, me, (await create_event(client, tok))["id"]


def _existing(body: dict) -> dict:
    return {key: body[key] for key in EXISTING_KEYS}


async def test_a_lead_without_consent_returns_every_existing_field_unchanged(client):
    tok, me, ev = await _owner(client)
    name = display_name(me["full_name"], me["email"])
    cu = str(uuid.uuid4())
    r = await client.post(
        f"/v1/events/{ev}/leads",
        json={
            "client_uuid": cu, "captured_at": "2026-05-04T10:00:00-07:00",
            "source_type": "manual", "email": "Pat.Plain@example.com", "first_name": "Pat",
            "last_name": "Plain", "company": "Fictional Co", "job_title": "Analyst",
            "notes": "booth chat", "hot_flag": True,
        },
        headers={**auth(tok), "Idempotency-Key": cu},
    )
    assert r.status_code == 201, r.text
    created = r.json()
    lead_id = created["id"]
    expected = {
        "has_capture_image": False, "id": lead_id, "client_uuid": cu, "event_id": ev,
        "captured_by": me["id"], "email": "pat.plain@example.com", "first_name": "Pat",
        "last_name": "Plain", "company": "Fictional Co", "job_title": "Analyst",
        "phone_raw": None, "country": None, "linkedin_url": None, "notes": "booth chat",
        "hot_flag": True, "scorable": True, "source_type": "manual", "extraction_state": None,
        "needs_review": False, "consent_basis": "legitimate_interest",
        "consent_method": "event_default", "dedup_state": "primary",
        "captured_at": "2026-05-04T17:00:00Z", "created_at": created["created_at"],
        "updated_at": created["updated_at"], "updated_by": None,
        "captured_by_name": name, "updated_by_name": None,
        "custom_values": [],
    }
    assert _existing(created) == expected
    assert _existing((await client.get(f"/v1/leads/{lead_id}", headers=auth(tok))).json()) == (
        expected
    )
    listed = (await client.get(f"/v1/events/{ev}/leads", headers=auth(tok))).json()
    assert [_existing(lead) for lead in listed["leads"]] == [expected]
    r = await client.patch(f"/v1/leads/{lead_id}", json={"notes": "follow up"}, headers=auth(tok))
    assert r.status_code == 200, r.text
    patched = r.json()
    assert _existing(patched) == expected | {
        "notes": "follow up", "updated_at": patched["updated_at"], "updated_by": me["id"],
        "updated_by_name": name,
    }


async def test_a_pre_consent_body_hashes_to_the_same_idempotency_digest(client):
    tok, _, ev = await _owner(client)
    key = PRE_CONSENT_BODY["client_uuid"]
    r = await client.post(
        f"/v1/events/{ev}/leads", json=PRE_CONSENT_BODY,
        headers={**auth(tok), "Idempotency-Key": key},
    )
    assert r.status_code == 201, r.text
    async with SessionLocal() as db:
        receipt = (
            await db.execute(select(SyncReceipt).where(SyncReceipt.key == uuid.UUID(key)))
        ).scalar_one()
    assert receipt.request_hash == PRE_CONSENT_DIGEST


async def test_a_capture_claimed_before_the_deploy_replays_after_it(client):
    """The phone sent the body, the old build stored the receipt, the response was lost; the
    retry reaches the new build with the same bytes and must get the stored response back."""
    tok, _, ev = await _owner(client)
    key = uuid.UUID(PRE_CONSENT_BODY["client_uuid"])
    stored = {"id": str(uuid.uuid4()), "note": "stored by the earlier build"}
    async with SessionLocal() as db, db.begin():
        db.add(
            SyncReceipt(
                key=key, request_hash=PRE_CONSENT_DIGEST, in_flight=False,
                response_status=201, response_body=stored,
            )
        )
    for body in (PRE_CONSENT_BODY, {**PRE_CONSENT_BODY, "consent": None}):
        r = await client.post(
            f"/v1/events/{ev}/leads", json=body, headers={**auth(tok), "Idempotency-Key": str(key)}
        )
        assert (r.status_code, r.json()) == (201, stored), r.text
