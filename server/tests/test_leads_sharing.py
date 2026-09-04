"""Every teammate can edit every lead (single-tenant shared lead list); deleting stays with
the capturer and admins. The lead payload carries who captured and last edited it, plus its
custom values, so the app can show attribution and reconcile edits."""

import uuid

from tests.helpers import auth, create_event, otp_login


async def _two_reps(client):
    owner = (await otp_login(client, "owner@example.com"))["access_token"]
    event = await create_event(client, owner)
    alice = (await otp_login(client, "alice@example.com"))["access_token"]
    bob = (await otp_login(client, "bob@example.com"))["access_token"]
    return owner, event["id"], alice, bob


def _lead(**over):
    body = {
        "client_uuid": str(uuid.uuid4()),
        "captured_at": "2026-05-04T10:15:00-07:00",
        "source_type": "manual",
        "email": "lead@example.com",
        "first_name": "Ada",
        "last_name": "Lovelace",
        "company": "Analytical Engines",
        "notes": "asked about pricing",
    }
    body.update(over)
    return body


async def _ingest(client, token, event_id, body):
    r = await client.post(
        f"/v1/events/{event_id}/leads",
        json=body,
        headers={**auth(token), "Idempotency-Key": body["client_uuid"]},
    )
    assert r.status_code == 201, r.text
    return r.json()


async def test_member_edits_another_members_lead(client):
    _, event_id, alice, bob = await _two_reps(client)
    lead = await _ingest(client, alice, event_id, _lead())
    assert lead["captured_by_name"] == "alice"
    assert lead["updated_by"] is None and lead["updated_by_name"] is None

    r = await client.patch(f"/v1/leads/{lead['id']}", json={"hot_flag": True}, headers=auth(bob))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["hot_flag"] is True
    assert body["captured_by_name"] == "alice"
    assert body["updated_by_name"] == "bob"
    assert body["updated_at"] > lead["updated_at"]


async def test_updated_by_tracks_the_last_editor(client):
    _, event_id, alice, bob = await _two_reps(client)
    lead = await _ingest(client, alice, event_id, _lead())
    for token, name in ((alice, "alice"), (bob, "bob"), (alice, "alice")):
        r = await client.patch(f"/v1/leads/{lead['id']}", json={"notes": name}, headers=auth(token))
        assert r.json()["updated_by_name"] == name
    listed = (await client.get(f"/v1/events/{event_id}/leads", headers=auth(bob))).json()
    assert listed["leads"][0]["updated_by_name"] == "alice"


async def test_flags_cannot_be_nulled(client):
    _, event_id, alice, _ = await _two_reps(client)
    lead = await _ingest(client, alice, event_id, _lead())
    for field in ("hot_flag", "needs_review"):
        r = await client.patch(f"/v1/leads/{lead['id']}", json={field: None}, headers=auth(alice))
        assert r.status_code == 422, (field, r.text)


async def test_concurrent_disjoint_patches_both_land(client):
    import asyncio

    _, event_id, alice, bob = await _two_reps(client)
    lead = await _ingest(client, alice, event_id, _lead(company=None, notes=None))
    assert lead["needs_review"] is True  # company missing
    results = await asyncio.gather(
        client.patch(f"/v1/leads/{lead['id']}", json={"company": "Acme"}, headers=auth(alice)),
        client.patch(f"/v1/leads/{lead['id']}", json={"notes": "met at booth"}, headers=auth(bob)),
    )
    assert [r.status_code for r in results] == [200, 200]
    final = (await client.get(f"/v1/leads/{lead['id']}", headers=auth(alice))).json()
    assert final["company"] == "Acme" and final["notes"] == "met at booth"
    assert final["needs_review"] is False  # derived from the merged row, not a stale snapshot


async def test_member_cannot_delete_another_members_lead(client):
    owner, event_id, alice, bob = await _two_reps(client)
    lead = await _ingest(client, alice, event_id, _lead())
    assert (await client.delete(f"/v1/leads/{lead['id']}", headers=auth(bob))).status_code == 403
    assert (await client.delete(f"/v1/leads/{lead['id']}", headers=auth(alice))).status_code == 204
    lead2 = await _ingest(client, alice, event_id, _lead(email="x@example.com"))
    assert (await client.delete(f"/v1/leads/{lead2['id']}", headers=auth(owner))).status_code == 204


async def test_explicit_null_clears_a_field(client):
    _, event_id, alice, bob = await _two_reps(client)
    lead = await _ingest(client, alice, event_id, _lead())
    r = await client.patch(f"/v1/leads/{lead['id']}", json={"notes": None}, headers=auth(bob))
    assert r.status_code == 200
    assert r.json()["notes"] is None
    # A patch that omits a field leaves it alone (field-level merge, not a full replace).
    r = await client.patch(f"/v1/leads/{lead['id']}", json={"job_title": "CTO"}, headers=auth(bob))
    assert r.json()["company"] == "Analytical Engines"


async def test_list_and_get_carry_custom_values_and_attribution(client):
    owner, event_id, alice, _ = await _two_reps(client)
    f = await client.post(
        f"/v1/events/{event_id}/custom-fields",
        json={"key": "interest", "label": "Interest", "field_type": "text"},
        headers=auth(owner),
    )
    field_id = f.json()["id"]
    await _ingest(
        client, alice, event_id,
        _lead(custom_values=[{"field_id": field_id, "key": "interest", "value": "Platform"}]),
    )
    await _ingest(client, alice, event_id, _lead(email="second@example.com"))

    listed = (await client.get(f"/v1/events/{event_id}/leads", headers=auth(owner))).json()
    assert listed["count"] == 2
    by_email = {lead["email"]: lead for lead in listed["leads"]}
    assert by_email["lead@example.com"]["custom_values"] == [
        {"field_id": field_id, "key": "interest", "value": "Platform"}
    ]
    assert by_email["second@example.com"]["custom_values"] == []
    assert all(lead["captured_by_name"] == "alice" for lead in listed["leads"])
    assert all(lead["updated_at"] for lead in listed["leads"])

    first_id = by_email["lead@example.com"]["id"]
    one = (await client.get(f"/v1/leads/{first_id}", headers=auth(owner))).json()
    assert one["custom_values"][0]["value"] == "Platform"
    assert one["phone_raw"] is None and one["linkedin_url"] is None
