"""Edges of the consent API (spec CON-3, CON-4, CON-6, §7) that test_consent_api.py leaves out:
the batch and replay transports, zoneless decision times, folds into a declined primary, later
grants over the API, warning `as_of` with several declines, no-op event settings, and a primary
deleted while a duplicate's decline waits for its lock. Every notice is made-up wording.
"""

import uuid

from fastapi import HTTPException
from sqlalchemy import func, select

from app.core import leads as lead_ops
from app.database import SessionLocal
from app.models import AdminActivity, Lead
from tests.helpers import auth, create_event
from tests.test_consent_api import (
    DECIDED_AT,
    _decision,
    _evidence,
    _member,
    _notice,
    _owner,
    _patch,
    _post,
    _row,
)
from tests.test_consent_dedup_races import _capture, _in_own_transaction, _ingest, _race, _setup


def _body(email: str, **fields) -> dict:
    cu = str(uuid.uuid4())
    return {
        "client_uuid": cu, "captured_at": "2026-05-04T10:00:00-07:00", "source_type": "manual",
        "email": email, "last_name": "Fictional", "company": "Test Co", **fields,
    }


# --- transports ----------------------------------------------------------------------------- #


async def test_batch_ingest_records_consent_and_folds_a_same_batch_duplicate_decline(client):
    tok, owner, ev = await _owner(client)
    notice = await _notice(owner)
    items = [
        _body("casey@example.com", consent=_decision("granted", notice.id)),
        _body("Casey@Example.com", consent=_decision("declined", notice.id, origin="later_screen")),
        _body("drew@example.com", consent=_decision("pending", notice.id)),
    ]
    r = await client.post(f"/v1/events/{ev}/leads:batch", json=items, headers=auth(tok))
    assert r.status_code == 200, r.text
    first, dupe, other = r.json()["results"]
    assert first["status"] == 201 and dupe["status"] == 200
    assert dupe["lead"]["id"] == first["lead"]["id"]
    assert (dupe["lead"]["consent_decision"], dupe["lead"]["consent_method"]) == (
        "declined", "duplicate_capture_declined",
    )
    assert (await _row(first["lead"]["id"])).consent_decision == "declined"
    assert (other["status"], other["lead"]["consent_decision"]) == (201, "pending")


async def test_a_replayed_consent_capture_returns_its_receipt_and_a_changed_one_is_refused(client):
    tok, owner, ev = await _owner(client)
    notice = await _notice(owner)
    body = _body("emery@example.com", consent=_decision("granted", notice.id))
    headers = {**auth(tok), "Idempotency-Key": body["client_uuid"]}
    first = await client.post(f"/v1/events/{ev}/leads", json=body, headers=headers)
    again = await client.post(f"/v1/events/{ev}/leads", json=body, headers=headers)
    assert (first.status_code, again.status_code) == (201, 201)
    assert again.json() == first.json()
    # The consent object is part of the request hash: a different decision is not a replay.
    changed = {**body, "consent": _decision("declined", notice.id)}
    r = await client.post(f"/v1/events/{ev}/leads", json=changed, headers=headers)
    assert r.status_code == 422, r.text
    assert (await _row(first.json()["id"])).consent_decision == "granted"


async def test_an_explicit_null_consent_replays_a_body_sent_without_it(client):
    tok, _, ev = await _owner(client)
    body = _body("finley@example.com", opted_in=True)
    headers = {**auth(tok), "Idempotency-Key": body["client_uuid"]}
    first = await client.post(f"/v1/events/{ev}/leads", json=body, headers=headers)
    assert first.status_code == 201, first.text
    again = await client.post(
        f"/v1/events/{ev}/leads", json={**body, "consent": None}, headers=headers
    )
    assert again.status_code == 201, again.text
    assert again.json() == first.json()


async def test_a_zoneless_decision_time_is_read_as_utc(client):
    tok, owner, ev = await _owner(client)
    notice = await _notice(owner)
    out = await _post(
        client, tok, ev, consent=_decision("granted", notice.id, decided_at="2026-05-04T17:05:00")
    )
    assert (out["consent_decision"], out["warnings"]) == ("granted", [])
    assert (await _row(out["id"])).consent_timestamp == DECIDED_AT
    lead = await _post(client, tok, ev)
    patched = await _patch(
        client, tok, lead["id"],
        {"consent": _decision("granted", notice.id, decided_at="2026-05-04T17:05:00")},
    )
    assert patched["consent_decision"] == "granted"
    assert (await _row(lead["id"])).consent_timestamp == DECIDED_AT


# --- duplicates folded into a declined primary ---------------------------------------------- #


async def test_a_duplicate_grant_never_reopens_a_declined_primary(client):
    tok, owner, ev = await _owner(client)
    member_tok, _ = await _member(client)
    notice = await _notice(owner)
    primary = await _post(client, tok, ev, email="gray@example.com",
                          consent=_decision("declined", notice.id))
    before = _evidence(await _row(primary["id"]))
    for decision in ("granted", "pending"):
        out = await _post(client, member_tok, ev, expect=200, email="gray@example.com",
                          consent=_decision(decision, notice.id))
        assert (out["id"], out["consent_decision"]) == (primary["id"], "declined")
    assert _evidence(await _row(primary["id"])) == before


async def test_a_second_duplicate_decline_keeps_the_first_decline_evidence(client):
    tok, owner, ev = await _owner(client)
    member_tok, _ = await _member(client)
    notice = await _notice(owner)
    primary = await _post(client, tok, ev, email="harper@example.com",
                          consent=_decision("declined", notice.id))
    before = _evidence(await _row(primary["id"]))
    out = await _post(client, member_tok, ev, expect=200, email="harper@example.com",
                      consent=_decision("declined", notice.id, origin="later_screen"))
    assert (out["consent_method"], out["consent_decided_by"]) == (
        "attendee_screen", primary["consent_decided_by"],
    )
    assert _evidence(await _row(primary["id"])) == before


# --- later decisions over PATCH (CON-4) ----------------------------------------------------- #


async def test_patch_moves_pending_to_granted_and_a_later_grant_keeps_the_first(client):
    tok, owner, ev = await _owner(client)
    member_tok, member = await _member(client)
    first, second = await _notice(owner, "eu"), await _notice(owner, "uk")
    lead = await _post(client, tok, ev, consent=_decision("pending", first.id))
    assert lead["consent_basis"] == "none"
    granted = await _patch(client, member_tok, lead["id"],
                           {"consent": _decision("granted", first.id, origin="later_screen")})
    assert (granted["consent_decision"], granted["consent_basis"]) == ("granted", "consent")
    assert (granted["consent_method"], granted["consent_decided_by"]) == (
        "attendee_screen_later", str(member.id),
    )
    stored = _evidence(await _row(lead["id"]))
    # A different grant (another notice) or pending after a grant returns 200 and keeps it.
    for later in (_decision("granted", second.id, decided_at="2026-05-05T09:00:00Z"),
                  _decision("pending", second.id)):
        out = await _patch(client, tok, lead["id"], {"consent": later})
        assert out["consent_notice_id"] == str(first.id)
    assert _evidence(await _row(lead["id"])) == stored


async def test_patch_consent_on_a_missing_lead_is_404(client):
    tok, owner, _ = await _owner(client)
    notice = await _notice(owner)
    await _patch(client, tok, uuid.uuid4(), {"consent": _decision("declined", notice.id)},
                 expect=404)


async def test_a_pending_without_evidence_carries_the_warning_but_a_toggle_does_not(client):
    tok, owner, ev = await _owner(client)
    notice = await _notice(owner)
    asked_later = await _post(client, tok, ev, consent=_decision("pending", None, decided_at=None))
    assert asked_later["consent_decision"] == "pending"
    assert [w["code"] for w in asked_later["warnings"]] == ["consent_evidence_incomplete"]
    complete = await _post(client, tok, ev, consent=_decision("pending", notice.id))
    assert complete["warnings"] == []
    # The legacy toggle on an attendee-opt-in event is pending too, but it is no screen decision.
    r = await client.patch(
        f"/v1/events/{ev}",
        json={"consent_mode": "attendee_opt_in", "consent_notice_ids": [str(notice.id)]},
        headers=auth(tok),
    )
    assert r.status_code == 200, r.text
    toggle = await _post(client, tok, ev, opted_in=True)
    assert (toggle["consent_decision"], toggle["consent_method"], toggle["warnings"]) == (
        "pending", "legacy_toggle", [],
    )


# --- warnings (CON-6) ----------------------------------------------------------------------- #


async def test_prior_decline_as_of_is_the_latest_of_several_declines(client):
    tok, owner, ev = await _owner(client)
    notice = await _notice(owner)
    events = [(await create_event(client, tok, name=f"Booth {n}"))["id"] for n in range(2)]
    declines = [
        await _post(client, tok, other, email="indy@example.com",
                    consent=_decision("declined", notice.id))
        for other in events
    ]
    lead = await _post(client, tok, ev, email="INDY@example.com")
    latest = max(d["consent_recorded_at"] for d in declines)
    assert lead["warnings"] == [{"code": "prior_decline", "as_of": latest}]
    # Each declined lead sees the other one's decline, never its own.
    for mine, theirs in ((0, 1), (1, 0)):
        got = (await client.get(f"/v1/leads/{declines[mine]['id']}", headers=auth(tok))).json()
        assert got["warnings"] == [
            {"code": "prior_decline", "as_of": declines[theirs]["consent_recorded_at"]}
        ]


# --- event settings (CON-2) ----------------------------------------------------------------- #


async def test_repeating_the_event_consent_settings_changes_nothing(client):
    tok, owner, ev = await _owner(client)
    eu, uk = await _notice(owner, "eu"), await _notice(owner, "uk")
    settings = {"consent_mode": "attendee_opt_in",
                "consent_notice_ids": [str(eu.id), str(uk.id), str(eu.id)]}
    r = await client.patch(f"/v1/events/{ev}", json=settings, headers=auth(tok))
    assert r.status_code == 200, r.text
    revision = r.json()["configuration_revision"]
    # A repeated id keeps its first position.
    member_tok, _ = await _member(client)
    detail = (await client.get(f"/v1/events/{ev}", headers=auth(member_tok))).json()
    assert [n["id"] for n in detail["consent_notices"]] == [str(eu.id), str(uk.id)]
    r = await client.patch(f"/v1/events/{ev}", json=settings, headers=auth(tok))
    assert (r.status_code, r.json()["configuration_revision"]) == (200, revision)
    async with SessionLocal() as db:
        count = (await db.execute(
            select(func.count()).select_from(AdminActivity)
            .where(AdminActivity.action == "event.consent_changed")
        )).scalar_one()
    assert count == 1


async def test_metadata_and_consent_in_one_event_patch_apply_both(client):
    tok, owner, ev = await _owner(client)
    notice = await _notice(owner)
    start = (await client.get(f"/v1/events/{ev}", headers=auth(tok))).json()
    r = await client.patch(
        f"/v1/events/{ev}",
        json={"name": "Renamed Booth", "consent_mode": "attendee_opt_in",
              "consent_notice_ids": [str(notice.id)],
              "expected_revision": start["configuration_revision"]},
        headers=auth(tok),
    )
    assert r.status_code == 200, r.text
    assert (r.json()["name"], r.json()["consent_mode"]) == ("Renamed Booth", "attendee_opt_in")
    # Documented: the metadata change and the consent change each move the revision.
    assert r.json()["configuration_revision"] == start["configuration_revision"] + 2
    detail = (await client.get(f"/v1/events/{ev}", headers=auth(tok))).json()
    assert [n["id"] for n in detail["consent_notices"]] == [str(notice.id)]


# --- a deleted primary under a waiting duplicate decline (CON-4) ---------------------------- #


async def test_a_duplicate_decline_waiting_on_a_deleted_primary_is_not_lost(client):
    """The pre-check sees a committed primary, then waits for its lock while another
    transaction deletes it. The capture must not fail with an unhandled error (a 500 at the
    endpoint), and the attendee's decline must end up stored."""
    owner, member, ev, notice_id = await _setup(client)
    created = await _in_own_transaction(
        lambda db: _ingest(db, ev, owner, _capture(notice_id, "granted"))
    )
    primary_id = uuid.UUID(created[1]["id"])
    capture = _capture(notice_id, "declined")
    key = uuid.uuid4()

    async def delete_primary(db):
        lead = await lead_ops.lock_lead(db, primary_id)
        await lead_ops.remove(db, actor=owner, request_id="t", lead=lead)
        await db.flush()

    async def duplicate_decline(db):
        return await _ingest(db, ev, member, capture, key)

    _, result = await _race(delete_primary, duplicate_decline)
    assert not isinstance(result, Exception) or isinstance(result, HTTPException), repr(result)
    if not isinstance(result, Exception):
        assert result[1]["consent_decision"] == "declined"
    else:
        # A refusal the phone retries under the same key must then store the decline.
        retried = await _in_own_transaction(lambda db: _ingest(db, ev, member, capture, key))
        assert retried[1]["consent_decision"] == "declined"
    async with SessionLocal() as db:
        stored = (await db.execute(select(Lead).where(Lead.event_id == ev))).scalars().all()
    assert [(lead.consent_decision, lead.consent_timestamp) for lead in stored] == [
        ("declined", DECIDED_AT)
    ]
