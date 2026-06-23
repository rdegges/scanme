from tests.helpers import auth, create_event, create_team, otp_login


async def test_create_team_event_custom_field_and_join(client):
    # Owner creates a team and an event with a custom field.
    owner = await otp_login(client, "owner@snyk.io")
    team = await create_team(client, owner["access_token"], name="Snyk")
    owner_token = team["access_token"]
    assert team["role"] == "owner"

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

    # A second user is added to the org, logs in, and joins the event.
    r = await client.post(
        f"/v1/teams/{team['team']['id']}/members",
        json={"email": "rep@snyk.io", "role": "member"},
        headers=auth(owner_token),
    )
    assert r.status_code == 201, r.text

    rep = await otp_login(client, "rep@snyk.io")  # token now scoped to the org (first membership)
    r = await client.get("/v1/me", headers=auth(rep["access_token"]))
    assert r.json()["memberships"][0]["role"] == "member"

    r = await client.post(f"/v1/events/{event['id']}/join", headers=auth(rep["access_token"]))
    assert r.status_code == 200, r.text
    assert r.json()["joined"] is True

    r = await client.get("/v1/events", headers=auth(rep["access_token"]))
    assert r.status_code == 200
    assert [e["id"] for e in r.json()] == [event["id"]]


async def test_member_cannot_create_event(client):
    owner = await otp_login(client, "owner2@snyk.io")
    team = await create_team(client, owner["access_token"], name="Acme")
    await client.post(
        f"/v1/teams/{team['team']['id']}/members",
        json={"email": "lowly@acme.io", "role": "member"},
        headers=auth(team["access_token"]),
    )
    member = await otp_login(client, "lowly@acme.io")
    r = await client.post(
        "/v1/events",
        json={"name": "X", "timezone": "UTC", "starts_at": "2026-05-04T09:00:00Z"},
        headers=auth(member["access_token"]),
    )
    assert r.status_code == 403


async def test_invalid_timezone_rejected(client):
    owner = await otp_login(client, "owner3@snyk.io")
    team = await create_team(client, owner["access_token"])
    r = await client.post(
        "/v1/events",
        json={"name": "X", "timezone": "Mars/Olympus", "starts_at": "2026-05-04T09:00:00Z"},
        headers=auth(team["access_token"]),
    )
    assert r.status_code == 422
