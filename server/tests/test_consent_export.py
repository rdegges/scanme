"""Consent in the exports (spec CON-6): group-aware List Upload Opt-In and the JSON consent block.

Leads in the states from before attendee consent keep their CSV bytes (test_export_golden.py);
these tests cover the new states. Notice wording is made up and is not legal text.
"""

import csv
import io
import uuid
from datetime import UTC, datetime

from sqlalchemy import update

from app.core import consent
from app.database import SessionLocal
from app.deps import CurrentUser
from app.models import Lead
from tests.helpers import auth, create_event, otp_login, seed_declined_group

DECIDED_AT = datetime(2026, 5, 4, 17, 5, tzinfo=UTC)


async def _setup(client):
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    me = uuid.UUID((await client.get("/v1/me", headers=auth(tok))).json()["id"])
    ev = uuid.UUID((await create_event(client, tok))["id"])
    return tok, CurrentUser(id=me, role="owner"), ev


async def _export(client, tok, ev, fmt):
    r = await client.get(f"/v1/events/{ev}/export?format={fmt}", headers=auth(tok))
    assert r.status_code == 200, r.text
    return r


def _opt_ins(body: str) -> dict[str, str]:
    return {row["Email"]: row["List Upload Opt-In"] for row in csv.DictReader(io.StringIO(body))}


async def _lead(client, tok, ev, email, **fields) -> uuid.UUID:
    cu = str(uuid.uuid4())
    r = await client.post(
        f"/v1/events/{ev}/leads",
        json={"client_uuid": cu, "captured_at": "2026-05-04T10:00:00-07:00",
              "source_type": "manual", "email": email, "last_name": "Fictional",
              "company": "Test Co", **fields},
        headers={**auth(tok), "Idempotency-Key": cu},
    )
    assert r.status_code == 201, r.text
    return uuid.UUID(r.json()["id"])


async def test_a_declined_group_member_blanks_the_primary_opt_in(client, db_session):
    tok, owner, ev = await _setup(client)
    group = await seed_declined_group(db_session, ev, owner.id)
    rows = _opt_ins((await _export(client, tok, ev, "csv")).text)
    # The declined record is a duplicate, so it is not exported; its decline still holds the
    # primary. The control row is untouched, and the other event's lead is not in this file.
    assert rows == {"sam.group@example.com": "", "lee.solo@example.com": "Yes"}
    other = group["elsewhere"].event_id
    assert _opt_ins((await _export(client, tok, other, "csv")).text) == {
        "sam.group@example.com": "Yes"
    }
    body = (await _export(client, tok, ev, "json")).json()
    block = {lead["email"]: lead["consent"] for lead in body["leads"]}
    assert block["sam.group@example.com"]["hold_reason"] == "consent_declined_group"
    assert block["sam.group@example.com"]["effective_processable"] is False
    assert block["lee.solo@example.com"]["hold_reason"] is None
    assert block["lee.solo@example.com"]["effective_processable"] is True


async def test_every_held_state_blanks_the_opt_in(client):
    tok, owner, ev = await _setup(client)
    attendee = uuid.UUID((await create_event(client, tok, name="Attendee Booth"))["id"])
    async with SessionLocal() as db, db.begin():
        # An attendee consent event needs an active notice (made-up wording, not legal text).
        notice = await consent.create_notice(
            db, actor=owner, request_id="t", region_key="eu", title="Fictional booth notice",
            body="Made-up wording for automated tests. Not legal text.", agree_label="Okay",
            privacy_url="https://privacy.example.test/fictional", version="held-1",
            privacy_notice_version="pn-held-1",
        )
        await consent.set_event_consent(
            db, actor=owner, request_id="t", event_id=attendee, mode="attendee_opt_in",
            notice_ids=[notice.id],
        )
    pending = await _lead(client, tok, ev, "pending.person@example.com")
    declined = await _lead(client, tok, ev, "declined.person@example.com", opted_in=True)
    granted = await _lead(client, tok, ev, "granted.person@example.com")
    async with SessionLocal() as db, db.begin():
        await consent.record_decision(
            db, actor=owner, request_id="t", lead_id=pending, decision="pending",
            method="attendee_screen", notice_id=None, decided_at=None,
        )
        await consent.record_decision(
            db, actor=owner, request_id="t", lead_id=declined, decision="declined",
            method="admin_declined", notice_id=None, decided_at=None,
        )
        await db.execute(
            update(Lead).where(Lead.id == granted).values(
                consent_decision="granted", consent_method="attendee_screen"
            )
        )
    assert _opt_ins((await _export(client, tok, ev, "csv")).text) == {
        "pending.person@example.com": "",
        "declined.person@example.com": "",
        "granted.person@example.com": "Yes",
    }
    await _lead(client, tok, attendee, "not.asked@example.com", consent_basis="consent")
    await _lead(client, tok, attendee, "old.toggle@example.com", opted_in=True)
    assert _opt_ins((await _export(client, tok, attendee, "csv")).text) == {
        "not.asked@example.com": "",
        "old.toggle@example.com": "",  # the rep's toggle is pending on an attendee event
    }


async def test_json_consent_block_for_pending_declined_legacy_and_later(client):
    tok, owner, ev = await _setup(client)
    async with SessionLocal() as db, db.begin():
        notice = await consent.create_notice(
            db, actor=owner, request_id="t", region_key="eu", title="Fictional booth notice",
            body="Made-up wording for automated tests. Not legal text.", agree_label="Okay",
            privacy_url="https://privacy.example.test/fictional", version="json-1",
            privacy_notice_version="pn-json-1",
        )
    await _lead(client, tok, ev, "legacy.toggle@example.com", opted_in=True)
    pending = await _lead(client, tok, ev, "ask.later@example.com")
    declined = await _lead(client, tok, ev, "said.no@example.com")
    later = await _lead(client, tok, ev, "said.yes.later@example.com")
    old_build = await _lead(client, tok, ev, "old.build@example.com")
    async with SessionLocal() as db, db.begin():
        for lead_id, decision, method in (
            (pending, "pending", "attendee_screen"),
            (declined, "declined", "attendee_screen"),
            (later, "granted", "attendee_screen_later"),
        ):
            await consent.record_decision(
                db, actor=owner, request_id="t", lead_id=lead_id, decision=decision,
                method=method, notice_id=notice.id, decided_at=DECIDED_AT,
            )
        # A row written by a pre-0019 build during a deploy.
        await db.execute(
            update(Lead).where(Lead.id == old_build).values(
                consent_method="explicit_toggle", consent_basis="consent"
            )
        )
        await consent.retire_notice(db, actor=owner, request_id="t", notice_id=notice.id)
    body = (await _export(client, tok, ev, "json")).json()
    blocks = {lead["email"]: lead["consent"] for lead in body["leads"]}
    owner_id = str(owner.id)
    resolved = {
        "notice_id": str(notice.id),
        "notice_region": "eu",
        "notice_version": "json-1",
        "privacy_notice_version": "pn-json-1",
        "privacy_url": "https://privacy.example.test/fictional",
    }
    unresolved = dict.fromkeys(
        ("notice_id", "notice_region", "privacy_notice_version", "privacy_url")
    )

    def subset(block, keys):
        return {key: block[key] for key in keys}

    assert subset(blocks["ask.later@example.com"], resolved) == resolved
    assert blocks["ask.later@example.com"] | {"recorded_at": None} == {
        "consent_basis": "none", "consent_method": "attendee_screen",
        "consent_timestamp": DECIDED_AT.isoformat(), "decision": "pending",
        "method": "attendee_screen", **resolved, "decided_at": DECIDED_AT.isoformat(),
        "recorded_at": None, "decided_by": owner_id, "effective_processable": False,
        "hold_reason": "consent_pending",
    }
    assert blocks["ask.later@example.com"]["recorded_at"] is not None
    said_no = blocks["said.no@example.com"]
    assert (said_no["decision"], said_no["hold_reason"], said_no["effective_processable"]) == (
        "declined", "consent_declined", False,
    )
    # The notice was retired after these decisions; it still resolves.
    yes_later = blocks["said.yes.later@example.com"]
    assert subset(yes_later, resolved) == resolved
    assert (yes_later["decision"], yes_later["method"], yes_later["hold_reason"]) == (
        "granted", "attendee_screen_later", None,
    )
    assert yes_later["consent_basis"] == "consent" and yes_later["effective_processable"] is True
    toggle = blocks["legacy.toggle@example.com"]
    assert subset(toggle, unresolved) == unresolved
    assert (toggle["decision"], toggle["method"], toggle["notice_version"]) == (
        "granted", "legacy_toggle", "v1",
    )
    assert toggle["decided_by"] == owner_id and toggle["recorded_at"] is not None
    assert toggle["effective_processable"] is True
    old = blocks["old.build@example.com"]
    assert (old["consent_method"], old["method"], old["decision"]) == (
        "explicit_toggle", "legacy_toggle", "granted",
    )
    assert old["effective_processable"] is True and old["decided_by"] is None
