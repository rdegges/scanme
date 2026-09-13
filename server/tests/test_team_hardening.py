"""Edges of PR 5's team management and auth generations that the happy-path suites skip.

Covers the `gen` claim's shape, the lock ordering between offboarding and token issuance,
identity linking onto a pre-created account (SSO and email code), address normalization, and
the migration 0014 round trip. Spec USER-1/USER-2 and acceptance scenarios 10 and 11.
"""

import asyncio
import unicodedata
import uuid
from datetime import UTC, datetime, timedelta

import jwt
import pytest
from sqlalchemy import func, select, text

from app.config import settings
from app.database import SessionLocal, engine
from app.models import RefreshToken, User
from tests.helpers import auth, otp_login
from tests.test_auth_oidc import ISSUER, VERIFIER
from tests.test_auth_oidc import idp as idp  # noqa: PLC0414 — reused synthetic-IdP fixture

PREVIOUS_REVISION = "0013"


async def _owner(client) -> dict:
    return auth((await otp_login(client, "owner@example.com"))["access_token"])


async def _id_of(client, headers) -> str:
    return (await client.get("/v1/me", headers=headers)).json()["id"]


async def _generation(user_id) -> int:
    async with SessionLocal() as db:
        return (
            await db.execute(
                select(User.auth_generation).where(User.id == uuid.UUID(str(user_id)))
            )
        ).scalar_one()


def _token(user_id: str, gen) -> str:
    """A hand-minted access token so a claim value the server never issues can be tested."""
    issued = datetime.now(UTC)
    claims = {
        "sub": str(user_id),
        "type": "access",
        "iat": int(issued.timestamp()),
        "exp": int((issued + timedelta(minutes=5)).timestamp()),
    }
    if gen is not ...:
        claims["gen"] = gen
    return jwt.encode(claims, settings.jwt_secret, algorithm=settings.jwt_algorithm)


# --- the `gen` claim ---------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "gen,expected",
    [
        (0, 200),  # the current generation
        (..., 200),  # no claim at all: a pre-migration token means zero (spec USER-2)
        (1, 401),  # ahead of the account: forged or from a rolled-back database
        (-1, 401),
        (None, 401),  # not an integer at all
        ("nope", 401),
        ([0], 401),
    ],
    ids=["current", "absent", "ahead", "negative", "null", "text", "list"],
)
async def test_generation_claim_shapes(client, gen, expected):
    """Only the account's exact current generation is accepted; an unreadable claim is a 401,
    never a crash and never a silent fallback to zero."""
    alice = await otp_login(client, "alice@example.com")
    alice_id = await _id_of(client, auth(alice["access_token"]))
    r = await client.get("/v1/me", headers=auth(_token(alice_id, gen)))
    assert r.status_code == expected, r.text


async def test_a_generation_bump_does_not_touch_anyone_else(client):
    """Offboarding is per account: a shared bump would sign out the whole company."""
    owner = await _owner(client)
    alice = await otp_login(client, "alice@example.com")
    bob = await otp_login(client, "bob@example.com")
    alice_id = await _id_of(client, auth(alice["access_token"]))
    assert (
        await client.patch(f"/v1/users/{alice_id}", json={"disabled": True}, headers=owner)
    ).status_code == 200
    assert (await client.get("/v1/me", headers=auth(bob["access_token"]))).status_code == 200
    assert (await client.get("/v1/me", headers=owner)).status_code == 200
    bob_id = await _id_of(client, auth(bob["access_token"]))
    assert await _generation(alice_id) == 1
    assert await _generation(bob_id) == 0


async def test_removing_access_twice_bumps_once(client):
    """A repeated `disabled: true` is a no-op, so it cannot walk the generation forward and
    invalidate tokens minted between the two calls for no reason."""
    owner = await _owner(client)
    alice = await otp_login(client, "alice@example.com")
    alice_id = await _id_of(client, auth(alice["access_token"]))
    for _ in range(2):
        assert (
            await client.patch(f"/v1/users/{alice_id}", json={"disabled": True}, headers=owner)
        ).status_code == 200
    assert await _generation(alice_id) == 1


async def test_a_legacy_token_dies_with_an_account_wide_logout(client):
    """Rollout case: a phone still holding a pre-migration token (no `gen`) must lose access
    when its owner signs out of all devices, exactly like a current token."""
    alice = await otp_login(client, "alice@example.com")
    alice_id = await _id_of(client, auth(alice["access_token"]))
    legacy = auth(_token(alice_id, ...))
    assert (await client.get("/v1/me", headers=legacy)).status_code == 200
    assert (
        await client.post(
            "/v1/auth/logout", json={"all_devices": True}, headers=auth(alice["access_token"])
        )
    ).status_code == 204
    assert (await client.get("/v1/me", headers=legacy)).status_code == 401


# --- lock ordering ------------------------------------------------------------------------ #


async def test_removing_access_while_a_refresh_is_in_flight(client):
    """Spec USER-2/scenario 11: the two orders (refresh first, removal first) both end with the
    account offline. The refresh may win the race and mint a token, but that token is already
    dead by the time it is used, and the refresh token itself is revoked."""
    owner = await _owner(client)
    alice = await otp_login(client, "alice@example.com")
    alice_id = await _id_of(client, auth(alice["access_token"]))

    refreshed, removal = await asyncio.gather(
        client.post("/v1/auth/refresh", json={"refresh_token": alice["refresh_token"]}),
        client.patch(f"/v1/users/{alice_id}", json={"disabled": True}, headers=owner),
    )
    assert removal.status_code == 200, removal.text
    assert refreshed.status_code in (200, 401), refreshed.text
    if refreshed.status_code == 200:
        minted = await client.get("/v1/me", headers=auth(refreshed.json()["access_token"]))
        assert minted.status_code == 401, minted.text
    # Whatever happened, the refresh token is revoked and no further token can be minted.
    again = await client.post(
        "/v1/auth/refresh", json={"refresh_token": alice["refresh_token"]}
    )
    assert again.status_code == 401
    async with SessionLocal() as db:
        unrevoked = (
            await db.execute(
                select(func.count())
                .select_from(RefreshToken)
                .where(
                    RefreshToken.user_id == uuid.UUID(alice_id),
                    RefreshToken.revoked_at.is_(None),
                )
            )
        ).scalar_one()
    assert unrevoked == 0


async def test_many_refreshes_against_one_removal_never_deadlock(client):
    """Both paths take the user row lock before touching refresh tokens; a different order
    would deadlock here rather than serialize."""
    owner = await _owner(client)
    alice = await otp_login(client, "alice@example.com")
    alice_id = await _id_of(client, auth(alice["access_token"]))
    results = await asyncio.gather(
        *[
            client.post("/v1/auth/refresh", json={"refresh_token": alice["refresh_token"]})
            for _ in range(5)
        ],
        client.patch(f"/v1/users/{alice_id}", json={"disabled": True}, headers=owner),
        client.patch(f"/v1/users/{alice_id}", json={"full_name": "Alice A"}, headers=owner),
        return_exceptions=True,
    )
    assert not any(isinstance(r, BaseException) for r in results), results
    assert all(r.status_code in (200, 401) for r in results), [r.status_code for r in results]
    assert (await client.get("/v1/me", headers=auth(alice["access_token"]))).status_code == 401


async def test_concurrent_transfers_from_two_devices_leave_exactly_one_owner(client):
    """Spec USER-2: "concurrent transfers cannot produce zero or multiple owners" — now
    through the shared core.users path, with three candidates instead of two."""
    owner = await _owner(client)
    ids = []
    for email in ("a@example.com", "b@example.com", "c@example.com"):
        tokens = await otp_login(client, email)
        ids.append(await _id_of(client, auth(tokens["access_token"])))
    results = await asyncio.gather(
        *[client.patch(f"/v1/users/{i}", json={"role": "owner"}, headers=owner) for i in ids]
    )
    codes = sorted(r.status_code for r in results)
    assert codes.count(200) == 1, [r.status_code for r in results]
    assert all(c in (403, 409) for c in codes if c != 200), codes
    listed = (await client.get("/v1/users", headers=owner)).json()
    assert [u["role"] for u in listed].count("owner") == 1
    assert next(u["role"] for u in listed if u["email"] == "owner@example.com") == "admin"


# --- identity linking onto a pre-created account ------------------------------------------ #


async def test_sso_first_sign_in_links_and_keeps_the_admin_given_name(client, idp):
    """Spec USER-1: "A supplied display name must survive later SSO login"."""
    owner = await _owner(client)
    idp.sub, idp.email, idp.name = "00u-ada", "ada@example.com", "Ada From The IdP"
    created = await client.post(
        "/v1/users",
        json={"email": "ada@example.com", "full_name": "Ada Lovelace", "role": "admin"},
        headers=owner,
    )
    assert created.status_code == 201, created.text
    r = await client.post(
        "/v1/auth/oidc", json={"code": "good-code", "code_verifier": VERIFIER}
    )
    assert r.status_code == 200, r.text
    me = (await client.get("/v1/me", headers=auth(r.json()["access_token"]))).json()
    assert me["id"] == created.json()["id"]  # linked, not duplicated
    assert me["full_name"] == "Ada Lovelace" and me["role"] == "admin"
    async with SessionLocal() as db:
        subject = (
            await db.execute(select(User.oidc_sub).where(User.id == uuid.UUID(me["id"])))
        ).scalar_one()
        total = (await db.execute(select(func.count()).select_from(User))).scalar_one()
    assert subject == f"{ISSUER}#00u-ada" and total == 2  # issuer-scoped subject


async def test_sso_fills_the_name_only_when_pre_creation_left_it_blank(client, idp):
    """The other half of the rule: pre-creation without a name is not a claim about the name,
    so the provider's name is accepted on first sign-in."""
    owner = await _owner(client)
    idp.sub, idp.email, idp.name = "00u-ada", "ada@example.com", "Ada From The IdP"
    assert (
        await client.post("/v1/users", json={"email": "ada@example.com"}, headers=owner)
    ).status_code == 201
    r = await client.post(
        "/v1/auth/oidc", json={"code": "good-code", "code_verifier": VERIFIER}
    )
    me = (await client.get("/v1/me", headers=auth(r.json()["access_token"]))).json()
    assert me["full_name"] == "Ada From The IdP" and me["role"] == "member"


async def test_a_pre_created_account_with_no_name_shows_its_email_after_an_email_code_login(
    client,
):
    """Pins a real difference from automatic creation: `email_user` names a *new* account after
    the address' local part, but a pre-created row it only links to keeps its blank name, so
    the portal falls back to the address. Deliberate or not, it is the shipped behavior."""
    owner = await _owner(client)
    assert (
        await client.post("/v1/users", json={"email": "ada@example.com"}, headers=owner)
    ).status_code == 201
    tokens = await otp_login(client, "ada@example.com")
    me = (await client.get("/v1/me", headers=auth(tokens["access_token"]))).json()
    assert me["full_name"] is None
    # An account created by the sign-in itself is named from the address instead.
    other = await otp_login(client, "bob@example.com")
    assert (await client.get("/v1/me", headers=auth(other["access_token"]))).json()[
        "full_name"
    ] == "bob"


@pytest.mark.parametrize(
    "created_as,signs_in_as",
    [
        ("Grace.Hopper@Example.COM", "grace.hopper@example.com"),
        ("grace.hopper@example.com", "GRACE.HOPPER@EXAMPLE.COM"),
        ("Grace.Hopper@Example.COM", "GRACE.HOPPER@example.com"),
    ],
)
async def test_case_differences_between_pre_creation_and_sign_in_are_one_account(
    client, created_as, signs_in_as
):
    """Spec USER-1: "Create an account with normalized email"."""
    owner = await _owner(client)
    created = await client.post(
        "/v1/users",
        json={"email": created_as, "full_name": "Grace Hopper", "role": "admin"},
        headers=owner,
    )
    assert created.status_code == 201, created.text
    assert created.json()["email"] == "grace.hopper@example.com"
    tokens = await otp_login(client, signs_in_as)
    me = (await client.get("/v1/me", headers=auth(tokens["access_token"]))).json()
    assert me["id"] == created.json()["id"]
    assert me["full_name"] == "Grace Hopper" and me["role"] == "admin"
    async with SessionLocal() as db:
        total = (await db.execute(select(func.count()).select_from(User))).scalar_one()
    assert total == 2


async def test_a_decomposed_unicode_address_is_stored_in_the_same_form_sign_in_uses(client):
    """`EmailStr` normalizes an address to NFC before it reaches `core.users.create_user`, so
    the stored address is the one a later sign-in resolves to. Without that, the same person
    gets two accounts and loses the admin-assigned name and role (spec USER-1 "normalized
    email", acceptance scenario 10 "yields one account")."""
    owner = await _owner(client)
    decomposed = unicodedata.normalize("NFD", "müller@example.com")
    composed = unicodedata.normalize("NFC", "müller@example.com")
    assert decomposed != composed  # the fixture is actually testing something
    created = await client.post(
        "/v1/users",
        json={"email": decomposed, "full_name": "Mia Müller", "role": "admin"},
        headers=owner,
    )
    assert created.status_code == 201, created.text
    assert created.json()["email"] == composed
    tokens = await otp_login(client, composed)
    me = (await client.get("/v1/me", headers=auth(tokens["access_token"]))).json()
    assert me["id"] == created.json()["id"], "the sign-in created a second account"
    assert me["full_name"] == "Mia Müller" and me["role"] == "admin"


# --- migration 0014 ------------------------------------------------------------------------ #


def _alembic_config():
    from alembic.config import Config

    from tests.conftest import ROOT

    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    return cfg


async def test_migration_0014_round_trip_defaults_existing_users_to_zero(client):
    """Rollout and rollback: downgrading drops the column, and re-applying gives every existing
    row generation 0, so the upgrade itself signs nobody out (spec USER-2). Leaving the schema
    at head is part of the test: the rest of the suite shares this database."""
    from alembic import command

    owner = await _owner(client)
    alice = await otp_login(client, "alice@example.com")
    alice_id = await _id_of(client, auth(alice["access_token"]))
    assert (
        await client.patch(f"/v1/users/{alice_id}", json={"disabled": True}, headers=owner)
    ).status_code == 200
    assert await _generation(alice_id) == 1

    cfg = _alembic_config()
    await engine.dispose()  # DDL needs the table, not idle pooled connections
    try:
        await asyncio.to_thread(command.downgrade, cfg, PREVIOUS_REVISION)
        async with engine.connect() as conn:
            columns = (
                await conn.execute(
                    text(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_name = 'app_user'"
                    )
                )
            ).scalars().all()
        assert "auth_generation" not in columns
    finally:
        await asyncio.to_thread(command.upgrade, cfg, "head")
        await engine.dispose()

    async with engine.connect() as conn:
        rows = (
            await conn.execute(
                text("SELECT email, auth_generation FROM app_user ORDER BY email")
            )
        ).all()
        default = (
            await conn.execute(
                text(
                    "SELECT column_default, is_nullable FROM information_schema.columns "
                    "WHERE table_name = 'app_user' AND column_name = 'auth_generation'"
                )
            )
        ).one()
    assert [row.auth_generation for row in rows] == [0, 0], rows
    assert default.column_default == "0" and default.is_nullable == "NO"

    # Everyone is back at generation 0, so tokens minted at 1 before the downgrade are refused
    # and a fresh sign-in works — the upgrade never strands a client without a way back in.
    assert (
        await client.patch(f"/v1/users/{alice_id}", json={"disabled": False}, headers=owner)
    ).status_code == 200
    assert (await client.get("/v1/me", headers=auth(_token(alice_id, 1)))).status_code == 401
    again = await otp_login(client, "alice@example.com")
    assert (await client.get("/v1/me", headers=auth(again["access_token"]))).status_code == 200
    assert jwt.decode(again["access_token"], options={"verify_signature": False})["gen"] == 0
