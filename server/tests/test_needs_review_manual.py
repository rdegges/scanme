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


async def _required_field(client, token, event_id, **over):
    body = {"key": "interest", "label": "Interest", "field_type": "text", "required": True}
    body.update(over)
    r = await client.post(
        f"/v1/events/{event_id}/custom-fields", json=body, headers=auth(token)
    )
    assert r.status_code == 201, r.text
    return r.json()


async def test_empty_choices_are_not_an_answer_but_zero_is(client):
    """An empty list is an unanswered multi-select; 0 and False are real answers."""
    token, event_id = await _setup(client)
    choices = await _required_field(
        client, token, event_id, key="topics", field_type="multi_select",
        options=["Platform", "Pricing"],
    )
    count = await _required_field(client, token, event_id, key="seats", field_type="number")
    answers = [
        {"field_id": choices["id"], "key": "topics", "value": []},
        {"field_id": count["id"], "key": "seats", "value": 0},
    ]
    lead = await _ingest(client, token, event_id, _lead_body(custom_values=answers))
    assert lead["needs_review"] is True, "an empty multi-select is still unanswered"
    # Clearing review with a required question still empty is not refused; the flag stays on.
    kept = await client.patch(
        f"/v1/leads/{lead['id']}",
        json={"needs_review": False, "custom_values": answers},
        headers=auth(token),
    )
    assert kept.status_code == 200, kept.text
    assert kept.json()["needs_review"] is True, "an empty multi-select keeps review open"
    answers[0]["value"] = ["Platform"]
    completed = await _patch(client, token, lead["id"], needs_review=False, custom_values=answers)
    assert completed["needs_review"] is False, "zero is a complete answer for the number field"


async def test_offline_capture_answering_every_required_question_is_complete(client):
    token, event_id = await _setup(client)
    field = await _required_field(client, token, event_id)
    lead = await _ingest(
        client,
        token,
        event_id,
        _lead_body(
            custom_values=[{"field_id": field["id"], "key": "interest", "value": "Platform"}]
        ),
    )
    assert lead["needs_review"] is False


async def test_whitespace_answer_does_not_complete_a_required_question(client):
    token, event_id = await _setup(client)
    field = await _required_field(client, token, event_id)
    lead = await _ingest(
        client,
        token,
        event_id,
        _lead_body(custom_values=[{"field_id": field["id"], "key": "interest", "value": "   "}]),
    )
    assert lead["needs_review"] is True
