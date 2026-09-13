"""Team management: roles, ownership transfer, deactivation, and DB-backed authorization."""

from tests.helpers import auth, otp_login


async def _team(client):
    owner = await otp_login(client, "owner@example.com")
    alice = await otp_login(client, "alice@example.com")
    bob = await otp_login(client, "bob@example.com")
    ids = {}
    for name, tok in (("owner", owner), ("alice", alice), ("bob", bob)):
        ids[name] = (await client.get("/v1/me", headers=auth(tok["access_token"]))).json()["id"]
    return owner, alice, bob, ids


async def test_role_change_applies_without_a_new_token(client):
    owner, alice, _, ids = await _team(client)
    a = auth(alice["access_token"])
    assert (await client.get("/v1/users", headers=a)).status_code == 403  # member
    r = await client.patch(
        f"/v1/users/{ids['alice']}", json={"role": "admin"}, headers=auth(owner["access_token"])
    )
    assert r.status_code == 200, r.text
    assert r.json()["role"] == "admin"
    # Same access token, next request: admin now (the JWT carries identity only).
    assert (await client.get("/v1/users", headers=a)).status_code == 200
    assert (await client.get("/v1/me", headers=a)).json()["role"] == "admin"


async def test_access_token_carries_no_role(client):
    import jwt

    owner, *_ = await _team(client)
    claims = jwt.decode(owner["access_token"], options={"verify_signature": False})
    assert "role" not in claims
    assert claims["type"] == "access"


async def test_deactivation_is_immediate_and_kills_refresh(client):
    owner, alice, _, ids = await _team(client)
    a = auth(alice["access_token"])
    r = await client.patch(
        f"/v1/users/{ids['alice']}", json={"disabled": True}, headers=auth(owner["access_token"])
    )
    assert r.status_code == 200
    assert r.json()["disabled_at"] is not None
    me = await client.get("/v1/me", headers=a)
    assert me.status_code == 401 and me.json()["detail"] == "account_disabled"
    events = await client.get("/v1/events", headers=a)
    assert events.status_code == 401 and events.json()["detail"] == "account_disabled"
    refresh = await client.post("/v1/auth/refresh", json={"refresh_token": alice["refresh_token"]})
    assert refresh.status_code == 401
    assert refresh.json()["detail"] == "account_disabled"
    # Re-enable: the old refresh token stays revoked, but signing in again works.
    r = await client.patch(
        f"/v1/users/{ids['alice']}", json={"disabled": False}, headers=auth(owner["access_token"])
    )
    assert r.json()["disabled_at"] is None
    assert (
        await client.post("/v1/auth/refresh", json={"refresh_token": alice["refresh_token"]})
    ).status_code == 401
    again = await otp_login(client, "alice@example.com")
    assert (await client.get("/v1/me", headers=auth(again["access_token"]))).status_code == 200


async def test_deactivated_user_cannot_sign_in_again(client, monkeypatch):
    from app.config import settings

    owner, alice, _, ids = await _team(client)
    await client.patch(
        f"/v1/users/{ids['alice']}", json={"disabled": True}, headers=auth(owner["access_token"])
    )
    # Email code: refused before a code is even sent.
    r = await client.post("/v1/auth/email/start", json={"email": "alice@example.com"})
    assert r.status_code == 401 and r.json()["detail"] == "account_disabled"
    # Dev bypass funnels through the same token-issue step.
    monkeypatch.setattr(settings, "auth_dev_bypass", True)
    r = await client.post("/v1/auth/dev", json={"email": "alice@example.com"})
    assert r.status_code == 401 and r.json()["detail"] == "account_disabled"


async def test_transfer_onto_a_deactivated_user_is_refused(client):
    owner, _, _, ids = await _team(client)
    h = auth(owner["access_token"])
    await client.patch(f"/v1/users/{ids['bob']}", json={"disabled": True}, headers=h)
    r = await client.patch(f"/v1/users/{ids['bob']}", json={"role": "owner"}, headers=h)
    assert r.status_code == 400


async def test_concurrent_transfers_leave_exactly_one_owner(client):
    import asyncio

    owner, _, _, ids = await _team(client)
    h = auth(owner["access_token"])
    results = await asyncio.gather(
        client.patch(f"/v1/users/{ids['alice']}", json={"role": "owner"}, headers=h),
        client.patch(f"/v1/users/{ids['bob']}", json={"role": "owner"}, headers=h),
    )
    codes = sorted(r.status_code for r in results)
    assert codes[0] == 200 and codes[1] in (403, 409), codes
    listed = (await client.get("/v1/users", headers=h)).json()
    assert [u["role"] for u in listed].count("owner") == 1
    assert next(u["role"] for u in listed if u["email"] == "owner@example.com") == "admin"


async def test_cannot_change_yourself(client):
    owner, _, _, ids = await _team(client)
    h = auth(owner["access_token"])
    assert (
        await client.patch(f"/v1/users/{ids['owner']}", json={"role": "member"}, headers=h)
    ).status_code == 400
    assert (
        await client.patch(f"/v1/users/{ids['owner']}", json={"disabled": True}, headers=h)
    ).status_code == 400


async def test_exactly_one_owner_and_transfer(client):
    owner, alice, bob, ids = await _team(client)
    h = auth(owner["access_token"])
    # Promote alice to admin; an admin cannot touch the owner or transfer ownership.
    await client.patch(f"/v1/users/{ids['alice']}", json={"role": "admin"}, headers=h)
    a = auth(alice["access_token"])
    assert (
        await client.patch(f"/v1/users/{ids['owner']}", json={"disabled": True}, headers=a)
    ).status_code == 403
    assert (
        await client.patch(f"/v1/users/{ids['bob']}", json={"role": "owner"}, headers=a)
    ).status_code == 403
    # The owner cannot be demoted or deactivated by anyone.
    assert (
        await client.patch(f"/v1/users/{ids['owner']}", json={"role": "member"}, headers=a)
    ).status_code == 403
    # Transfer by the owner: bob becomes owner, the old owner becomes admin.
    r = await client.patch(f"/v1/users/{ids['bob']}", json={"role": "owner"}, headers=h)
    assert r.status_code == 200 and r.json()["role"] == "owner"
    roles = {u["email"]: u["role"] for u in (await client.get("/v1/users", headers=h)).json()}
    assert roles == {
        "owner@example.com": "admin",
        "alice@example.com": "admin",
        "bob@example.com": "owner",
    }
    # The old owner is an admin now: cannot transfer again.
    assert (
        await client.patch(f"/v1/users/{ids['alice']}", json={"role": "owner"}, headers=h)
    ).status_code == 403
    # An admin can demote another admin and manage members.
    assert (
        await client.patch(f"/v1/users/{ids['alice']}", json={"role": "member"}, headers=h)
    ).json()["role"] == "member"


async def test_admin_manages_members(client):
    owner, alice, bob, ids = await _team(client)
    h = auth(owner["access_token"])
    await client.patch(f"/v1/users/{ids['alice']}", json={"role": "admin"}, headers=h)
    a = auth(alice["access_token"])
    r = await client.patch(f"/v1/users/{ids['bob']}", json={"disabled": True}, headers=a)
    assert r.status_code == 200 and r.json()["disabled_at"]
    assert (await client.get("/v1/me", headers=auth(bob["access_token"]))).status_code == 401
    listed = (await client.get("/v1/users", headers=a)).json()
    assert [u["email"] for u in listed] == [
        "owner@example.com",
        "alice@example.com",
        "bob@example.com",
    ]


async def test_deleted_user_token_is_rejected(client, db_session):
    from sqlalchemy import delete

    from app.models import RefreshToken, User

    _, _, bob, ids = await _team(client)
    await db_session.execute(delete(RefreshToken).where(RefreshToken.user_id == ids["bob"]))
    await db_session.execute(delete(User).where(User.id == ids["bob"]))
    await db_session.commit()
    r = await client.get("/v1/events", headers=auth(bob["access_token"]))
    assert r.status_code == 401 and r.json()["detail"] == "user no longer exists"
