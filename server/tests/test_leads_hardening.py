"""Lead write-path hardening: patch email conflict (B3), duplicate custom field_id de-dupe
(B4), and server-authoritative custom-value key (B9)."""

import uuid

from tests.helpers import auth, create_event, otp_login


async def _setup(client):
    owner = await otp_login(client, "owner@example.com")
    token = owner["access_token"]
    event = await create_event(client, token)
    return token, event["id"]


async def _add_field(client, token, event_id, key="campaign_name"):
    r = await client.post(
        f"/v1/events/{event_id}/custom-fields",
        json={"key": key, "label": "Campaign", "field_type": "text"},
        headers=auth(token),
    )
    assert r.status_code == 201, r.text
    return r.json()["id"]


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
    return await client.post(
        f"/v1/events/{event_id}/leads",
        json=body,
        headers={**auth(token), "Idempotency-Key": body["client_uuid"]},
    )


async def _export_json(client, token, event_id):
    r = await client.get(f"/v1/events/{event_id}/export?format=json", headers=auth(token))
    assert r.status_code == 200, r.text
    return {lead["server_lead_id"]: lead for lead in r.json()["leads"]}


async def test_patch_email_to_existing_primary_returns_409(client):
    # B3: editing a lead's email to one already held by another primary lead in the same event
    # collides with uq_lead_event_email — must be a clean 409, not a 500.
    token, event_id = await _setup(client)
    a = await _ingest(client, token, event_id, _lead_body(email="a@ex.com"))
    b = await _ingest(client, token, event_id, _lead_body(email="b@ex.com"))
    assert a.status_code == 201 and b.status_code == 201
    p = await client.patch(
        f"/v1/leads/{b.json()['id']}", json={"email": "a@ex.com"}, headers=auth(token)
    )
    assert p.status_code == 409, p.text


async def test_ingest_duplicate_field_id_last_wins_and_uses_server_key(client):
    # B4: a repeated field_id in one ingest must not violate UNIQUE(lead, field)/lose the
    # capture — de-dupe last-wins. B9: the stored key is the field's real key, not the client's.
    token, event_id = await _setup(client)
    fid = await _add_field(client, token, event_id)
    body = _lead_body(
        custom_values=[
            {"field_id": fid, "key": "client-supplied-junk", "value": "first"},
            {"field_id": fid, "key": "more-junk", "value": "second"},
        ]
    )
    r = await _ingest(client, token, event_id, body)
    assert r.status_code == 201, r.text

    leads = await _export_json(client, token, event_id)
    # Exactly one custom value survived (last-wins), keyed by the field's real server-side key.
    assert leads[r.json()["id"]]["custom_fields"] == {"campaign_name": "second"}


async def test_patch_duplicate_field_id_last_wins_and_uses_server_key(client):
    # B4 + B9 on the patch path.
    token, event_id = await _setup(client)
    fid = await _add_field(client, token, event_id)
    r = await _ingest(client, token, event_id, _lead_body())
    assert r.status_code == 201
    lead_id = r.json()["id"]

    p = await client.patch(
        f"/v1/leads/{lead_id}",
        json={
            "custom_values": [
                {"field_id": fid, "key": "junk", "value": "one"},
                {"field_id": fid, "key": "junk2", "value": "two"},
            ]
        },
        headers=auth(token),
    )
    assert p.status_code == 200, p.text

    leads = await _export_json(client, token, event_id)
    assert leads[lead_id]["custom_fields"] == {"campaign_name": "two"}
