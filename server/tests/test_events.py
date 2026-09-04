from tests.helpers import auth, create_event, otp_login


async def test_create_event_custom_field_and_join(client):
    # First user owns the deployment and can create events.
    owner = await otp_login(client, "owner@example.com")
    owner_token = owner["access_token"]
    me = (await client.get("/v1/me", headers=auth(owner_token))).json()
    assert me["role"] == "owner"
    assert me["org_name"]

    event = await create_event(client, owner_token)
    assert event["timezone"] == "America/Los_Angeles"
    assert event["join_code"]

    r = await client.post(
        f"/v1/events/{event['id']}/custom-fields",
        json={"key": "campaign_name", "label": "Campaign Name", "field_type": "text"},
        headers=auth(owner_token),
    )
    assert r.status_code == 201, r.text

    r = await client.get(f"/v1/events/{event['id']}", headers=auth(owner_token))
    assert r.status_code == 200
    assert [f["key"] for f in r.json()["custom_fields"]] == ["campaign_name"]

    # A second user (a member by bootstrap) signs in and joins the event.
    rep = await otp_login(client, "rep@example.com")
    rep_me = (await client.get("/v1/me", headers=auth(rep["access_token"]))).json()
    assert rep_me["role"] == "member"

    r = await client.post(f"/v1/events/{event['id']}/join", headers=auth(rep["access_token"]))
    assert r.status_code == 200, r.text
    assert r.json()["joined"] is True

    r = await client.get("/v1/events", headers=auth(rep["access_token"]))
    assert r.status_code == 200
    assert [e["id"] for e in r.json()] == [event["id"]]


async def test_member_cannot_create_event(client):
    await otp_login(client, "owner2@example.com")  # first user -> owner
    member = await otp_login(client, "lowly@acme.io")  # second user -> member
    r = await client.post(
        "/v1/events",
        json={"name": "X", "timezone": "UTC", "starts_at": "2026-05-04T09:00:00Z"},
        headers=auth(member["access_token"]),
    )
    assert r.status_code == 403


async def test_invalid_timezone_rejected(client):
    owner = await otp_login(client, "owner3@example.com")
    r = await client.post(
        "/v1/events",
        json={"name": "X", "timezone": "Mars/Olympus", "starts_at": "2026-05-04T09:00:00Z"},
        headers=auth(owner["access_token"]),
    )
    assert r.status_code == 422
