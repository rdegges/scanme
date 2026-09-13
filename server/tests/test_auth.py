import os

from tests.helpers import auth, otp_login


async def test_otp_login_and_me(client):
    tokens = await otp_login(client, "rep@example.com")
    assert tokens["token_type"] == "bearer"
    assert tokens["access_token"] and tokens["refresh_token"]

    r = await client.get("/v1/me", headers=auth(tokens["access_token"]))
    assert r.status_code == 200
    body = r.json()
    assert body["email"] == "rep@example.com"
    assert body["role"] == "owner"  # first user to authenticate owns the deployment
    assert body["org_name"] == "My Organization"  # the configured single-tenant default


async def test_email_domain_allowlist(client, monkeypatch):
    """With an allowlist set, only the company's domain(s) may start sign-in."""
    from app.config import settings

    monkeypatch.setattr(settings, "allowed_email_domains", "example.com, acme.com")
    bad = await client.post("/v1/auth/email/start", json={"email": "intruder@evil.com"})
    assert bad.status_code == 403  # no OTP sent to a disallowed domain
    good = await client.post("/v1/auth/email/start", json={"email": "rep@example.com"})
    assert good.status_code == 200


async def test_production_empty_allowlist_refuses_signin(client, monkeypatch):
    """B6: in production an empty ALLOWED_EMAIL_DOMAINS must fail closed (an open sign-in +
    first-user-owner is an owner land-grab). Dev behavior (empty = open) is unchanged."""
    from app.config import settings

    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "allowed_email_domains", "")
    r = await client.post("/v1/auth/email/start", json={"email": "anyone@evil.com"})
    assert r.status_code == 503, r.text

    # With a domain configured, production sign-in works again.
    monkeypatch.setattr(settings, "allowed_email_domains", "example.com")
    ok = await client.post("/v1/auth/email/start", json={"email": "rep@example.com"})
    assert ok.status_code == 200, ok.text


async def test_dev_empty_allowlist_stays_open(client, monkeypatch):
    """B6 guard must not change local/dev behavior: empty allowlist stays open in development."""
    from app.config import settings

    monkeypatch.setattr(settings, "environment", "development")
    monkeypatch.setattr(settings, "allowed_email_domains", "")
    r = await client.post("/v1/auth/email/start", json={"email": "anyone@evil.com"})
    assert r.status_code == 200, r.text


async def test_otp_resend_is_throttled(client):
    """B7: a second OTP request for the same email before the resend interval is rejected."""
    r1 = await client.post("/v1/auth/email/start", json={"email": "rep@example.com"})
    assert r1.status_code == 200
    r2 = await client.post("/v1/auth/email/start", json={"email": "rep@example.com"})
    assert r2.status_code == 429, r2.text


async def test_consumed_auth_requests_are_purged(client):
    """B7: stale (consumed/expired) auth_request rows are purged opportunistically so the
    table can't grow unbounded — and a consumed row no longer throttles a fresh request."""
    from sqlalchemy import func, select

    from app.database import SessionLocal
    from app.models import AuthRequest

    await otp_login(client, "rep@example.com")  # creates then consumes one row
    r = await client.post("/v1/auth/email/start", json={"email": "rep@example.com"})
    assert r.status_code == 200, r.text  # consumed row doesn't count toward the throttle

    async with SessionLocal() as s:
        n = (
            await s.execute(
                select(func.count())
                .select_from(AuthRequest)
                .where(AuthRequest.email == "rep@example.com")
            )
        ).scalar_one()
    assert n == 1  # the consumed row was purged; only the fresh unconsumed one remains


async def test_bad_otp_rejected(client):
    r = await client.post("/v1/auth/email/start", json={"email": "x@example.com"})
    auth_request_id = r.json()["auth_request_id"]
    r = await client.post(
        "/v1/auth/email/verify", json={"auth_request_id": auth_request_id, "code": "000000"}
    )
    assert r.status_code == 401


async def test_me_requires_auth(client):
    r = await client.get("/v1/me")
    assert r.status_code in (401, 403)


async def test_refresh_returns_new_tokens(client):
    tokens = await otp_login(client, "rep2@example.com")
    r = await client.post("/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
    assert r.status_code == 200, r.text
    new = r.json()
    assert new["access_token"] and new["refresh_token"]


async def test_refresh_reuse_does_not_mutually_invalidate(client):
    """Stable refresh tokens: repeated/concurrent refresh never invalidates (offline flush)."""
    tokens = await otp_login(client, "rep3@example.com")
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


async def _expire_refresh_tokens(at):
    """Move every stored refresh token's expiry, as the owner role the tests use elsewhere."""
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import NullPool

    admin = create_async_engine(
        os.environ["ADMIN_DATABASE_URL"],
        poolclass=NullPool,
        connect_args={"statement_cache_size": 0},
    )
    async with admin.begin() as conn:
        await conn.execute(text("UPDATE refresh_token SET expires_at = :at"), {"at": at})
    await admin.dispose()


async def test_expired_refresh_token_is_rejected_at_its_exact_expiry(client, monkeypatch):
    """An offline phone must be signed out at the expiry instant, not one second later."""
    from datetime import timedelta

    from app.core import security

    tokens = await otp_login(client, "expired@example.com")
    frozen = security.now() + timedelta(days=30)
    await _expire_refresh_tokens(frozen)
    monkeypatch.setattr(security, "now", lambda: frozen - timedelta(seconds=1))
    live = await client.post("/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
    assert live.status_code == 200, live.text
    await _expire_refresh_tokens(frozen)  # no rotation happened; re-pin the same token
    monkeypatch.setattr(security, "now", lambda: frozen)
    r = await client.post("/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
    assert r.status_code == 401
    assert r.json()["detail"] == "invalid refresh token"
