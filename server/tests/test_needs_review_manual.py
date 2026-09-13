"""needs_review for leads without an image (manual entry / QR): derived from the same
missing-field policy the extraction worker applies to photo leads, at create and on edits
that change the fields the policy reads."""

import uuid

from tests.helpers import auth, create_event, otp_login


async def _setup(client):
    owner = await otp_login(client, "owner@example.com")
    token = owner["access_token"]
    event = await create_event(client, token)
    return token, event["id"]


def _lead_body(**over):
    body = {
        "client_uuid": str(uuid.uuid4()),
        "captured_at": "2026-05-04T10:15:00-07:00",
        "source_type": "manual",
        "email": "lead@example.com",
        "first_name": "Ada",
        "last_name": "Lovelace",
        "company": "Analytical Engines",
    }
    body.update(over)
    return body


async def _ingest(client, token, event_id, body):
    headers = {**auth(token), "Idempotency-Key": body["client_uuid"]}
    r = await client.post(f"/v1/events/{event_id}/leads", json=body, headers=headers)
    assert r.status_code == 201, r.text
    return r.json()


async def _patch(client, token, lead_id, **fields):
    r = await client.patch(f"/v1/leads/{lead_id}", json=fields, headers=auth(token))
    assert r.status_code == 200, r.text
    return r.json()


async def test_complete_manual_lead_is_not_flagged(client):
    token, event_id = await _setup(client)
    lead = await _ingest(client, token, event_id, _lead_body())
    assert lead["needs_review"] is False


async def test_required_answers_keep_offline_capture_but_block_completing_review(client):
    token, event_id = await _setup(client)
    field = (await client.post(f"/v1/events/{event_id}/custom-fields", headers=auth(token),
        json={"key": "follow_up", "label": "Follow up?", "field_type": "boolean",
              "required": True})).json()
    lead = await _ingest(client, token, event_id, _lead_body())
    assert lead["needs_review"] is True
    # Clearing review without the required answer saves but leaves review on (spec FORM-2).
    kept = await client.patch(f"/v1/leads/{lead['id']}", headers=auth(token),
                              json={"needs_review": False})
    assert kept.status_code == 200 and kept.json()["needs_review"] is True
    # Explicit No is a complete answer (both the API boolean and the iOS string work).
    for value in (False, "false"):
        out = await _patch(client, token, lead["id"], needs_review=False,
                           custom_values=[{"field_id": field["id"], "key": "follow_up",
                                           "value": value}])
        assert out["needs_review"] is False


async def test_manual_lead_missing_email_is_flagged(client):
    token, event_id = await _setup(client)
    lead = await _ingest(client, token, event_id, _lead_body(email=None))
    assert lead["needs_review"] is True


async def test_manual_lead_missing_company_is_flagged(client):
    token, event_id = await _setup(client)
    lead = await _ingest(client, token, event_id, _lead_body(company=None))
    assert lead["needs_review"] is True


async def test_qr_lead_missing_last_name_is_flagged(client):
    token, event_id = await _setup(client)
    body = _lead_body(source_type="qr", last_name=None, badge_payload_raw="MECARD:N:Ada;;")
    lead = await _ingest(client, token, event_id, body)
    assert lead["needs_review"] is True


async def test_photo_lead_flag_is_left_to_the_worker(client, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "extraction_provider", "stub")
    # Photo leads are judged once extraction finishes, so create leaves the flag down even
    # though the fields are missing at ingest time.
    token, event_id = await _setup(client)
    r = await client.post("/v1/uploads", json={"content_type": "image/jpeg"}, headers=auth(token))
    assert r.status_code == 200, r.text
    key = r.json()["object_key"]
    body = _lead_body(source_type="photo", email=None, last_name=None, company=None,
                      image_object_key=key)
    lead = await _ingest(client, token, event_id, body)
    assert lead["needs_review"] is False
    assert lead["extraction_state"] == "pending"


async def test_patch_filling_missing_email_clears_flag(client):
    token, event_id = await _setup(client)
    lead = await _ingest(client, token, event_id, _lead_body(email=None))
    assert lead["needs_review"] is True
    out = await _patch(client, token, lead["id"], email="ada@example.com")
    assert out["needs_review"] is False


async def test_patch_removing_company_reflags(client):
    token, event_id = await _setup(client)
    lead = await _ingest(client, token, event_id, _lead_body())
    out = await _patch(client, token, lead["id"], company=None)
    assert out["needs_review"] is True


async def test_explicit_clear_survives_unrelated_edits(client):
    # A -> B -> A: the rep deliberately clears review on an email-less lead; a later edit that
    # touches only notes/hot must not re-flag it, but editing a policy field re-derives.
    token, event_id = await _setup(client)
    lead = await _ingest(client, token, event_id, _lead_body(email=None))
    out = await _patch(client, token, lead["id"], needs_review=False)
    assert out["needs_review"] is False
    out = await _patch(client, token, lead["id"], notes="met at the booth", hot_flag=True)
    assert out["needs_review"] is False
    out = await _patch(client, token, lead["id"], company=None)
    assert out["needs_review"] is True


async def test_explicit_flag_in_same_request_wins_over_derived(client):
    token, event_id = await _setup(client)
    lead = await _ingest(client, token, event_id, _lead_body(email=None))
    out = await _patch(client, token, lead["id"], email="ada@example.com", needs_review=True)
    assert out["needs_review"] is True
