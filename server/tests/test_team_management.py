"""Pre-created accounts and display names (spec USER-1, PR 5): an admin sets a teammate up
ahead of their first sign-in; the account is never minted credentials and never reactivated
by accident; a supplied name survives the person's own sign-in."""

import asyncio
import uuid

from sqlalchemy import func, select

from app.config import settings
from app.core.email import get_email_provider
from app.database import SessionLocal
from app.models import AdminActivity, User
from tests.helpers import auth, otp_login


async def _owner(client):
    tokens = await otp_login(client, "owner@example.com")
    return auth(tokens["access_token"])


async def _user_count() -> int:
    async with SessionLocal() as db:
        return (await db.execute(select(func.count()).select_from(User))).scalar_one()


async def test_pre_create_sets_name_and_role_and_mints_nothing(client):
    o = await _owner(client)
    r = await client.post(
        "/v1/users",
        json={
            "email": "  Grace.Hopper@Example.com ",
            "full_name": "  Grace Hopper ",
            "role": "admin",
        },
        headers={**o, "X-Request-ID": "team-add-1"},
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["email"] == "grace.hopper@example.com" and body["full_name"] == "Grace Hopper"
    assert body["role"] == "admin" and body["disabled_at"] is None
    assert set(body) == {"id", "email", "full_name", "role", "disabled_at", "created_at"}
    listed = (await client.get("/v1/users", headers=o)).json()
    assert [u["email"] for u in listed] == ["owner@example.com", "grace.hopper@example.com"]
    # No credentials exist for her yet: nothing to refresh, and no code was sent.
    assert "grace.hopper@example.com" not in get_email_provider().sent
    async with SessionLocal() as db:
        row = (
            await db.execute(select(AdminActivity).where(AdminActivity.action == "user.created"))
        ).scalar_one()
    assert str(row.target_id) == body["id"] and row.request_id == "team-add-1"
    assert row.changed_fields == ["email", "full_name", "role"]
    assert "grace" not in str(row.__dict__).lower()
    # Default role is member; owner cannot be assigned.
    r = await client.post("/v1/users", json={"email": "rep@example.com"}, headers=o)
    assert r.status_code == 201 and r.json()["role"] == "member" and r.json()["full_name"] is None
    r = await client.post(
        "/v1/users", json={"email": "boss@example.com", "role": "owner"}, headers=o
    )
    assert r.status_code == 422


async def test_supplied_name_and_role_survive_the_persons_own_sign_in(client):
    o = await _owner(client)
    r = await client.post(
        "/v1/users",
        json={"email": "ada@example.com", "full_name": "Ada Lovelace", "role": "admin"},
        headers=o,
    )
    assert r.status_code == 201
    before = await _user_count()
    ada = await otp_login(client, "ada@example.com")
    me = (await client.get("/v1/me", headers=auth(ada["access_token"]))).json()
    assert me["full_name"] == "Ada Lovelace" and me["role"] == "admin"
    assert await _user_count() == before  # linked to the pre-created account, not duplicated


async def test_existing_addresses_are_a_409_that_names_the_account(client):
    o = await _owner(client)
    rep = await otp_login(client, "rep@example.com")
    rep_id = (await client.get("/v1/me", headers=auth(rep["access_token"]))).json()["id"]
    r = await client.post("/v1/users", json={"email": "REP@example.com"}, headers=o)
    assert r.status_code == 409 and r.json() == {"detail": "user_exists", "user_id": rep_id}
    # A disabled account is named too, and stays disabled: never a silent reactivation.
    assert (
        await client.patch(f"/v1/users/{rep_id}", json={"disabled": True}, headers=o)
    ).status_code == 200
    r = await client.post(
        "/v1/users", json={"email": "rep@example.com", "role": "admin"}, headers=o
    )
    assert r.status_code == 409 and r.json()["user_id"] == rep_id
    listed = {u["email"]: u for u in (await client.get("/v1/users", headers=o)).json()}
    assert listed["rep@example.com"]["disabled_at"] is not None
    assert listed["rep@example.com"]["role"] == "member"


async def test_domain_policy_and_permissions_apply_to_pre_creation(client, monkeypatch):
    o = await _owner(client)
    member = await otp_login(client, "member@example.com")
    r = await client.post(
        "/v1/users", json={"email": "x@example.com"}, headers=auth(member["access_token"])
    )
    assert r.status_code == 403
    monkeypatch.setattr(settings, "allowed_email_domains", "example.com")
    r = await client.post("/v1/users", json={"email": "someone@elsewhere.com"}, headers=o)
    assert r.status_code == 403 and "domain" in r.json()["detail"]
    r = await client.post("/v1/users", json={"email": "not-an-email"}, headers=o)
    assert r.status_code == 422
    r = await client.post(
        "/v1/users", json={"email": "ok@example.com", "full_name": "x" * 201}, headers=o
    )
    assert r.status_code == 422
    assert (
        await client.post("/v1/users", json={"email": "ok@example.com"}, headers=o)
    ).status_code == 201


async def test_pre_creation_racing_first_sign_in_yields_one_account(client):
    o = await _owner(client)
    r = await client.post("/v1/auth/email/start", json={"email": "race@example.com"})
    assert r.status_code == 200
    proof = r.json()["auth_request_id"]
    code = get_email_provider().sent["race@example.com"]
    before = await _user_count()
    create, verify = await asyncio.gather(
        client.post(
            "/v1/users",
            json={"email": "race@example.com", "full_name": "Racer", "role": "admin"},
            headers=o,
        ),
        client.post("/v1/auth/email/verify", json={"auth_request_id": proof, "code": code}),
    )
    assert verify.status_code == 200, verify.text
    assert create.status_code in (201, 409), create.text
    assert await _user_count() == before + 1
    me = (await client.get("/v1/me", headers=auth(verify.json()["access_token"]))).json()
    if create.status_code == 201:
        # Pre-creation won: the sign-in linked to it and kept the admin's name and role.
        assert me["full_name"] == "Racer" and me["role"] == "admin"
    else:
        # Sign-in won: creation named the existing account instead of duplicating it.
        assert create.json()["user_id"] == me["id"]


async def test_rename_is_for_non_owner_teammates_only(client):
    o = await _owner(client)
    rep = await otp_login(client, "rep@example.com")
    rep_id = (await client.get("/v1/me", headers=auth(rep["access_token"]))).json()["id"]
    owner_id = (await client.get("/v1/me", headers=o)).json()["id"]
    r = await client.patch(f"/v1/users/{rep_id}", json={"full_name": "  Rep Person "}, headers=o)
    assert r.status_code == 200 and r.json()["full_name"] == "Rep Person"
    assert (
        await client.patch(f"/v1/users/{rep_id}", json={"full_name": "   "}, headers=o)
    ).status_code == 422
    # An admin (not the owner) may rename a member but not the owner.
    admin = await otp_login(client, "admin@example.com")
    admin_id = (await client.get("/v1/me", headers=auth(admin["access_token"]))).json()["id"]
    assert (
        await client.patch(f"/v1/users/{admin_id}", json={"role": "admin"}, headers=o)
    ).status_code == 200
    a = auth(admin["access_token"])
    assert (
        await client.patch(f"/v1/users/{rep_id}", json={"full_name": "Renamed"}, headers=a)
    ).status_code == 200
    assert (
        await client.patch(f"/v1/users/{owner_id}", json={"full_name": "Boss"}, headers=a)
    ).status_code == 403
    assert (
        await client.patch(f"/v1/users/{owner_id}", json={"full_name": "Boss"}, headers=o)
    ).status_code == 400
    # A renamed teammate's own sign-in keeps the admin-given name.
    assert (await client.get("/v1/me", headers=auth(rep["access_token"]))).json()[
        "full_name"
    ] == "Renamed"
    async with SessionLocal() as db:
        rows = (
            (await db.execute(select(AdminActivity).where(AdminActivity.action == "user.renamed")))
            .scalars()
            .all()
        )
    assert len(rows) == 2 and all(r.changed_fields == ["full_name"] for r in rows)


async def test_transfer_and_remove_in_one_request_is_refused(client):
    o = await _owner(client)
    rep = await otp_login(client, "rep@example.com")
    rep_id = (await client.get("/v1/me", headers=auth(rep["access_token"]))).json()["id"]
    r = await client.patch(
        f"/v1/users/{rep_id}", json={"role": "owner", "disabled": True}, headers=o
    )
    assert r.status_code == 400
    listed = {u["email"]: u for u in (await client.get("/v1/users", headers=o)).json()}
    assert (
        listed["owner@example.com"]["role"] == "owner"
        and listed["rep@example.com"]["role"] == "member"
    )
    assert listed["rep@example.com"]["disabled_at"] is None


async def test_a_preloaded_target_is_re_read_under_the_lock(client):
    """The portal loads the target before calling update_user. A change that commits in between
    (here: an ownership transfer) must be visible to the guards, or an admin could deactivate
    the new owner or demote them to zero owners."""
    from sqlalchemy import text

    from app.core import users as team
    from app.deps import CurrentUser

    o = await _owner(client)
    bob = await otp_login(client, "bob@example.com")
    bob_id = (await client.get("/v1/me", headers=auth(bob["access_token"]))).json()["id"]
    xan = await otp_login(client, "xan@example.com")
    xan_id = (await client.get("/v1/me", headers=auth(xan["access_token"]))).json()["id"]
    assert (
        await client.patch(f"/v1/users/{xan_id}", json={"role": "admin"}, headers=o)
    ).status_code == 200
    owner_id = (await client.get("/v1/me", headers=o)).json()["id"]

    async with SessionLocal() as db, db.begin():
        preloaded = (
            await db.execute(select(User).where(User.id == uuid.UUID(bob_id)))
        ).scalar_one()
        assert preloaded.role == "member"
        # Meanwhile the owner transfers ownership to Bob and it commits.
        async with SessionLocal() as other, other.begin():
            await other.execute(
                text("UPDATE app_user SET role = 'admin' WHERE id = :o"), {"o": owner_id}
            )
            await other.execute(
                text("UPDATE app_user SET role = 'owner' WHERE id = :b"), {"b": bob_id}
            )
        # Xan's request now proceeds with the row still referenced in the session.
        try:
            await team.update_user(
                db,
                actor=CurrentUser(id=uuid.UUID(xan_id), role="admin"),
                target_id=uuid.UUID(bob_id),
                request_id="r",
                disabled=True,
            )
        except team.UserError as exc:
            assert exc.status_code == 403 and "owner" in exc.detail
        else:
            raise AssertionError("deactivating the new owner must be refused")
        assert preloaded is not None
    async with SessionLocal() as db:
        roles = dict((await db.execute(select(User.email, User.role))).all())
    assert roles == {
        "owner@example.com": "admin",
        "bob@example.com": "owner",
        "xan@example.com": "admin",
    }
    assert sum(1 for r in roles.values() if r == "owner") == 1
