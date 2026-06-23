import uuid

from tests.helpers import auth, create_event, create_team, otp_login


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


async def test_only_capturer_or_admin_can_edit_lead(client):
    owner = await otp_login(client, "owner@snyk.io")
    team = await create_team(client, owner["access_token"], name="Snyk")
    owner_token = team["access_token"]
    team_id = team["team"]["id"]
    event = await create_event(client, owner_token)

    # Add two members, B (the capturer) and C (a bystander).
    for em in ("b@snyk.io", "c@snyk.io"):
        await client.post(
            f"/v1/teams/{team_id}/members",
            json={"email": em, "role": "member"},
            headers=auth(owner_token),
        )
    b = await otp_login(client, "b@snyk.io")
    c = await otp_login(client, "c@snyk.io")

    body = _lead_body()
    r = await client.post(
        f"/v1/events/{event['id']}/leads",
        json=body,
        headers={**auth(b["access_token"]), "Idempotency-Key": body["client_uuid"]},
    )
    assert r.status_code == 201
    lead_id = r.json()["id"]

    # C (another member) cannot edit B's lead.
    r = await client.patch(
        f"/v1/leads/{lead_id}", json={"hot_flag": True}, headers=auth(c["access_token"])
    )
    assert r.status_code == 403

    # B (the capturer) can.
    r = await client.patch(
        f"/v1/leads/{lead_id}", json={"hot_flag": True}, headers=auth(b["access_token"])
    )
    assert r.status_code == 200
    assert r.json()["hot_flag"] is True

    # The owner (admin/owner) can too.
    r = await client.patch(
        f"/v1/leads/{lead_id}", json={"notes": "great chat"}, headers=auth(owner_token)
    )
    assert r.status_code == 200
    assert r.json()["notes"] == "great chat"

    # C still cannot delete it.
    r = await client.delete(f"/v1/leads/{lead_id}", headers=auth(c["access_token"]))
    assert r.status_code == 403
