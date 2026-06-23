import os

from tests.helpers import auth, create_team, otp_login


async def test_otp_login_and_me(client):
    tokens = await otp_login(client, "rep@snyk.io")
    assert tokens["token_type"] == "bearer"
    assert tokens["access_token"] and tokens["refresh_token"]

    r = await client.get("/v1/me", headers=auth(tokens["access_token"]))
    assert r.status_code == 200
    body = r.json()
    assert body["email"] == "rep@snyk.io"
    assert body["memberships"] == []  # no org yet


async def test_bad_otp_rejected(client):
    r = await client.post("/v1/auth/email/start", json={"email": "x@snyk.io"})
    auth_request_id = r.json()["auth_request_id"]
    r = await client.post(
        "/v1/auth/email/verify", json={"auth_request_id": auth_request_id, "code": "000000"}
    )
    assert r.status_code == 401


async def test_me_requires_auth(client):
    r = await client.get("/v1/me")
    assert r.status_code in (401, 403)


async def test_refresh_returns_new_tokens(client):
    tokens = await otp_login(client, "rep2@snyk.io")
    r = await client.post("/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
    assert r.status_code == 200, r.text
    new = r.json()
    assert new["access_token"] and new["refresh_token"]


async def test_refresh_reuse_does_not_mutually_invalidate(client):
    """Stable refresh tokens: repeated/concurrent refresh never invalidates (offline flush)."""
    tokens = await otp_login(client, "rep3@snyk.io")
    rt = tokens["refresh_token"]
    first = await client.post("/v1/auth/refresh", json={"refresh_token": rt})
    second = await client.post("/v1/auth/refresh", json={"refresh_token": rt})
    assert first.status_code == 200
    assert second.status_code == 200


async def test_refresh_drops_tenant_after_membership_removed(client):
    """A member removed from the org must lose tenant access on the next refresh."""
    owner = await otp_login(client, "own@x.io")
    team = await create_team(client, owner["access_token"], name="X")
    team_id = team["team"]["id"]
    await client.post(
        f"/v1/teams/{team_id}/members",
        json={"email": "rep@x.io", "role": "member"},
        headers=auth(team["access_token"]),
    )
    rep = await otp_login(client, "rep@x.io")  # token scoped to the org as a member
    assert (await client.get("/v1/events", headers=auth(rep["access_token"]))).status_code == 200

    # Remove the membership out-of-band (no remove-member endpoint in M0).
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import NullPool

    admin = create_async_engine(
        os.environ["ADMIN_DATABASE_URL"],
        poolclass=NullPool,
        connect_args={"statement_cache_size": 0},
    )
    async with admin.begin() as conn:
        await conn.execute(
            text(
                "DELETE FROM membership WHERE team_id = :t "
                "AND user_id = (SELECT id FROM app_user WHERE email = 'rep@x.io')"
            ),
            {"t": team_id},
        )
    await admin.dispose()

    # After refresh, the new access token must carry no tenant -> tenant endpoints 400.
    new = (
        await client.post("/v1/auth/refresh", json={"refresh_token": rep["refresh_token"]})
    ).json()
    r = await client.get("/v1/events", headers=auth(new["access_token"]))
    assert r.status_code == 400
