import os

from tests.helpers import auth, otp_login


async def test_otp_login_and_me(client):
    tokens = await otp_login(client, "rep@snyk.io")
    assert tokens["token_type"] == "bearer"
    assert tokens["access_token"] and tokens["refresh_token"]

    r = await client.get("/v1/me", headers=auth(tokens["access_token"]))
    assert r.status_code == 200
    body = r.json()
    assert body["email"] == "rep@snyk.io"
    assert body["role"] == "owner"  # first user to authenticate owns the deployment
    assert body["org_name"] == "My Organization"  # the configured single-tenant default


async def test_email_domain_allowlist(client, monkeypatch):
    """With an allowlist set, only the company's domain(s) may start sign-in."""
    from app.config import settings

    monkeypatch.setattr(settings, "allowed_email_domains", "snyk.io, acme.com")
    bad = await client.post("/v1/auth/email/start", json={"email": "intruder@evil.com"})
    assert bad.status_code == 403  # no OTP sent to a disallowed domain
    good = await client.post("/v1/auth/email/start", json={"email": "rep@snyk.io"})
    assert good.status_code == 200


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


async def test_refresh_after_user_deleted_401(client):
    """A user deleted out-of-band must lose access on the next refresh, not keep it."""
    rep = await otp_login(client, "gone@x.io")
    assert (await client.get("/v1/events", headers=auth(rep["access_token"]))).status_code == 200

    # Delete the user out-of-band (as the owner/superuser role).
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import NullPool

    admin = create_async_engine(
        os.environ["ADMIN_DATABASE_URL"],
        poolclass=NullPool,
        connect_args={"statement_cache_size": 0},
    )
    async with admin.begin() as conn:
        await conn.execute(text("DELETE FROM app_user WHERE email = 'gone@x.io'"))
    await admin.dispose()

    r = await client.post("/v1/auth/refresh", json={"refresh_token": rep["refresh_token"]})
    assert r.status_code == 401
