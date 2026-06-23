from tests.helpers import auth, create_event, create_team, otp_login


async def test_rls_isolates_tenants(client):
    # Two separate orgs with separate owners.
    a = await otp_login(client, "a@orga.io")
    team_a = await create_team(client, a["access_token"], name="Org A")
    token_a = team_a["access_token"]
    event_a = await create_event(client, token_a, name="A Show")

    b = await otp_login(client, "b@orgb.io")
    team_b = await create_team(client, b["access_token"], name="Org B")
    token_b = team_b["access_token"]

    # Org B cannot list Org A's events...
    r = await client.get("/v1/events", headers=auth(token_b))
    assert r.status_code == 200
    assert event_a["id"] not in [e["id"] for e in r.json()]

    # ...nor fetch one by id (RLS hides it -> 404).
    r = await client.get(f"/v1/events/{event_a['id']}", headers=auth(token_b))
    assert r.status_code == 404

    # Org A still sees its own event.
    r = await client.get("/v1/events", headers=auth(token_a))
    assert [e["id"] for e in r.json()] == [event_a["id"]]
