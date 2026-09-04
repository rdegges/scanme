import uuid

from tests.helpers import auth, create_event, otp_login


def _lead_body(**over):
    body = {
        "client_uuid": str(uuid.uuid4()),
        "captured_at": "2026-05-04T10:15:00-07:00",
        "email": "x@example.com",
        "first_name": "Ada",
        "last_name": "Lovelace",
        "company": "AE",
    }
    body.update(over)
    return body


async def test_any_member_edits_but_only_capturer_or_admin_deletes(client):
    owner = await otp_login(client, "owner@example.com")  # first user -> owner
    owner_token = owner["access_token"]
    event = await create_event(client, owner_token)

    # B (the capturer) and C (a bystander) are members by bootstrap.
    b = await otp_login(client, "b@example.com")
    c = await otp_login(client, "c@example.com")

    body = _lead_body()
    r = await client.post(
        f"/v1/events/{event['id']}/leads",
        json=body,
        headers={**auth(b["access_token"]), "Idempotency-Key": body["client_uuid"]},
    )
    assert r.status_code == 201
    lead_id = r.json()["id"]

    # C (another member) edits B's lead: the lead list is shared across the team.
    r = await client.patch(
        f"/v1/leads/{lead_id}", json={"hot_flag": True}, headers=auth(c["access_token"])
    )
    assert r.status_code == 200
    assert r.json()["hot_flag"] is True
    assert r.json()["updated_by_name"] == "c"

    # B (the capturer) can too.
    r = await client.patch(
        f"/v1/leads/{lead_id}", json={"hot_flag": False}, headers=auth(b["access_token"])
    )
    assert r.status_code == 200
    assert r.json()["hot_flag"] is False

    # The owner (admin/owner) can too.
    r = await client.patch(
        f"/v1/leads/{lead_id}", json={"notes": "great chat"}, headers=auth(owner_token)
    )
    assert r.status_code == 200
    assert r.json()["notes"] == "great chat"

    # Deleting stays with the capturer and admins: C cannot.
    r = await client.delete(f"/v1/leads/{lead_id}", headers=auth(c["access_token"]))
    assert r.status_code == 403
