"""Native token generations (spec USER-2, PR 5): removing access or signing out everywhere
ends every access token already issued, and restoring access does not bring them back."""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import jwt
from sqlalchemy import select

from app.config import settings
from app.database import SessionLocal
from app.models import User
from tests.helpers import auth, otp_login


async def _pair(client):
    owner = await otp_login(client, "owner@example.com")
    alice = await otp_login(client, "alice@example.com")
    alice_id = (await client.get("/v1/me", headers=auth(alice["access_token"]))).json()["id"]
    return auth(owner["access_token"]), alice, alice_id


def _legacy_token(user_id: str) -> str:
    """A token minted before the migration: no `gen` claim at all."""
    issued = datetime.now(UTC)
    return jwt.encode(
        {
            "sub": user_id,
            "type": "access",
            "iat": int(issued.timestamp()),
            "exp": int((issued + timedelta(minutes=5)).timestamp()),
        },
        settings.jwt_secret,
        algorithm=settings.jwt_algorithm,
    )


async def test_tokens_carry_the_generation_and_legacy_tokens_mean_zero(client):
    _, alice, alice_id = await _pair(client)
    claims = jwt.decode(alice["access_token"], options={"verify_signature": False})
    assert claims["gen"] == 0
    legacy = _legacy_token(alice_id)
    assert (await client.get("/v1/me", headers=auth(legacy))).status_code == 200


async def test_restoring_access_does_not_revive_old_tokens(client):
    o, alice, alice_id = await _pair(client)
    a = auth(alice["access_token"])
    legacy = auth(_legacy_token(alice_id))
    assert (await client.get("/v1/me", headers=a)).status_code == 200
    assert (
        await client.patch(f"/v1/users/{alice_id}", json={"disabled": True}, headers=o)
    ).status_code == 200
    assert (await client.get("/v1/me", headers=a)).json()["detail"] == "account_disabled"
    assert (
        await client.patch(f"/v1/users/{alice_id}", json={"disabled": False}, headers=o)
    ).status_code == 200
    # Before this change, clearing disabled_at made the unexpired token usable again.
    assert (await client.get("/v1/me", headers=a)).status_code == 401
    assert (await client.get("/v1/me", headers=legacy)).status_code == 401
    assert (
        await client.post("/v1/auth/refresh", json={"refresh_token": alice["refresh_token"]})
    ).status_code == 401
    # A fresh sign-in works and carries the new generation.
    again = await otp_login(client, "alice@example.com")
    assert jwt.decode(again["access_token"], options={"verify_signature": False})["gen"] == 1
    assert (await client.get("/v1/me", headers=auth(again["access_token"]))).status_code == 200
    async with SessionLocal() as db:
        gen = (
            await db.execute(select(User.auth_generation).where(User.id == uuid.UUID(alice_id)))
        ).scalar_one()
    assert gen == 1


async def test_account_wide_logout_ends_access_tokens_immediately(client):
    _, alice, _ = await _pair(client)
    other_device = await otp_login(client, "alice@example.com")
    r = await client.post(
        "/v1/auth/logout", json={"all_devices": True}, headers=auth(alice["access_token"])
    )
    assert r.status_code == 204
    for tokens in (alice, other_device):
        assert (await client.get("/v1/me", headers=auth(tokens["access_token"]))).status_code == 401
        assert (
            await client.post("/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
        ).status_code == 401
    again = await otp_login(client, "alice@example.com")
    assert (await client.get("/v1/me", headers=auth(again["access_token"]))).status_code == 200


async def test_single_device_logout_leaves_other_devices_and_generation_alone(client):
    _, alice, alice_id = await _pair(client)
    other = await otp_login(client, "alice@example.com")
    r = await client.post(
        "/v1/auth/logout",
        json={"refresh_token": alice["refresh_token"]},
        headers=auth(alice["access_token"]),
    )
    assert r.status_code == 204
    assert (
        await client.post("/v1/auth/refresh", json={"refresh_token": alice["refresh_token"]})
    ).status_code == 401
    assert (await client.get("/v1/me", headers=auth(other["access_token"]))).status_code == 200
    assert (
        await client.post("/v1/auth/refresh", json={"refresh_token": other["refresh_token"]})
    ).status_code == 200
    async with SessionLocal() as db:
        gen = (
            await db.execute(select(User.auth_generation).where(User.id == uuid.UUID(alice_id)))
        ).scalar_one()
    assert gen == 0


async def test_refresh_mints_the_current_generation_and_races_logout_safely(client):
    _, alice, _ = await _pair(client)
    r = await client.post("/v1/auth/refresh", json={"refresh_token": alice["refresh_token"]})
    assert r.status_code == 200
    assert jwt.decode(r.json()["access_token"], options={"verify_signature": False})["gen"] == 0
    results = await asyncio.gather(
        *[
            client.post("/v1/auth/refresh", json={"refresh_token": alice["refresh_token"]})
            for _ in range(3)
        ],
        client.post(
            "/v1/auth/logout", json={"all_devices": True}, headers=auth(alice["access_token"])
        ),
    )
    assert results[-1].status_code == 204
    # Whatever a racing refresh returned is unusable once the logout has committed.
    for r in results[:-1]:
        assert r.status_code in (200, 401)
        if r.status_code == 200:
            assert (
                await client.get("/v1/me", headers=auth(r.json()["access_token"]))
            ).status_code == 401
    assert (
        await client.post("/v1/auth/refresh", json={"refresh_token": alice["refresh_token"]})
    ).status_code == 401
