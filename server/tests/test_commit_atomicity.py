"""Every mutating native `/v1` route answers a commit-time failure with a 500 and no state.

The contract (docs/api.md Conventions, spec §14 PR 2): a response means the write is
committed. `Depends(get_db, scope="function")` puts the COMMIT before the response, so the
only honest answer to a failed COMMIT is a 500. These tests fail the COMMIT itself — every
statement has already reached Postgres — and then assert from a fresh session that nothing
survived. One case per mutating route family; a family that starts committing after the
response would come back green-with-a-200 here.
"""

import uuid

import httpx
import pytest
from sqlalchemy import func, select

from app.database import SessionLocal
from app.models import (
    AdminActivity,
    AuthRequest,
    CaptureImage,
    Event,
    EventCustomField,
    Lead,
    RefreshToken,
    SyncReceipt,
    User,
)
from tests.helpers import assert_opaque_500, auth, commit_fails, create_event, otp_login


@pytest.fixture
async def quiet_client():
    """The 500 path re-raises to the server log; don't let that abort the test client."""
    from app.main import app

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


def _lead_body(**over) -> dict:
    body = {
        "client_uuid": str(uuid.uuid4()),
        "captured_at": "2026-05-04T10:15:00-07:00",
        "source_type": "manual",
        "email": "ada@example.com",
        "first_name": "Ada",
        "last_name": "Lovelace",
        "company": "Analytical Engines",
    }
    body.update(over)
    return body


async def _count(model) -> int:
    async with SessionLocal() as db:
        return (await db.execute(select(func.count()).select_from(model))).scalar_one()


async def _post_lead(client, token, event_id, **over) -> dict:
    body = _lead_body(**over)
    r = await client.post(
        f"/v1/events/{event_id}/leads",
        json=body,
        headers={**auth(token), "Idempotency-Key": body["client_uuid"]},
    )
    assert r.status_code == 201, r.text
    return r.json()


# --- events ---------------------------------------------------------------- #


async def test_event_create_commit_failure_leaves_no_event_and_no_activity(quiet_client):
    token = (await otp_login(quiet_client, "owner@example.com"))["access_token"]
    before_activity = await _count(AdminActivity)

    with commit_fails() as intercepted:
        r = await quiet_client.post(
            "/v1/events",
            json={"name": "ghost", "timezone": "UTC", "starts_at": "2026-05-04T09:00:00Z"},
            headers=auth(token),
        )
    assert len(intercepted) == 1  # the request transaction, not some later one
    assert_opaque_500(r)
    assert await _count(Event) == 0
    assert await _count(AdminActivity) == before_activity  # the audit row died with the write


async def test_custom_field_add_commit_failure_leaves_no_field(quiet_client):
    token = (await otp_login(quiet_client, "owner@example.com"))["access_token"]
    event = await create_event(quiet_client, token)

    with commit_fails():
        r = await quiet_client.post(
            f"/v1/events/{event['id']}/custom-fields",
            json={"key": "budget", "label": "Budget", "field_type": "text"},
            headers=auth(token),
        )
    assert_opaque_500(r)
    assert await _count(EventCustomField) == 0
    listed = await quiet_client.get(
        f"/v1/events/{event['id']}/custom-fields", headers=auth(token)
    )
    assert listed.status_code == 200 and listed.json() == []


async def test_custom_field_retire_commit_failure_keeps_the_field_live(quiet_client):
    """Retiring a field is a soft delete that changes what the capture form shows. A failed
    commit must leave the field visible, not half-retired."""
    token = (await otp_login(quiet_client, "owner@example.com"))["access_token"]
    event = await create_event(quiet_client, token)
    field = (
        await quiet_client.post(
            f"/v1/events/{event['id']}/custom-fields",
            json={"key": "budget", "label": "Budget", "field_type": "text"},
            headers=auth(token),
        )
    ).json()
    before_activity = await _count(AdminActivity)

    with commit_fails():
        r = await quiet_client.delete(
            f"/v1/events/{event['id']}/custom-fields/{field['id']}", headers=auth(token)
        )
    assert_opaque_500(r)
    async with SessionLocal() as db:
        row = (
            await db.execute(
                select(EventCustomField).where(EventCustomField.id == uuid.UUID(field["id"]))
            )
        ).scalar_one()
    assert row.deleted_at is None
    listed = await quiet_client.get(
        f"/v1/events/{event['id']}/custom-fields", headers=auth(token)
    )
    assert [f["id"] for f in listed.json()] == [field["id"]]
    assert await _count(AdminActivity) == before_activity


# --- users ----------------------------------------------------------------- #


async def test_user_patch_commit_failure_leaves_the_role_unchanged(quiet_client):
    owner = (await otp_login(quiet_client, "owner@example.com"))["access_token"]
    await otp_login(quiet_client, "rep@example.com")
    rep = next(
        u
        for u in (await quiet_client.get("/v1/users", headers=auth(owner))).json()
        if u["email"] == "rep@example.com"
    )
    assert rep["role"] == "member"
    before_activity = await _count(AdminActivity)

    with commit_fails():
        r = await quiet_client.patch(
            f"/v1/users/{rep['id']}", json={"role": "admin"}, headers=auth(owner)
        )
    assert_opaque_500(r)
    async with SessionLocal() as db:
        row = (await db.execute(select(User).where(User.id == uuid.UUID(rep["id"])))).scalar_one()
    assert row.role == "member" and row.disabled_at is None
    assert await _count(AdminActivity) == before_activity


# --- leads ----------------------------------------------------------------- #


async def test_ingest_commit_failure_leaves_no_lead_and_no_idempotency_receipt(quiet_client):
    token = (await otp_login(quiet_client, "owner@example.com"))["access_token"]
    event = await create_event(quiet_client, token)
    body = _lead_body()

    with commit_fails():
        r = await quiet_client.post(
            f"/v1/events/{event['id']}/leads",
            json=body,
            headers={**auth(token), "Idempotency-Key": body["client_uuid"]},
        )
    assert_opaque_500(r)
    assert await _count(Lead) == 0
    # The receipt must die with the lead, or the key would be burned on a capture that
    # never happened and the phone's retry would be answered with a phantom replay.
    assert await _count(SyncReceipt) == 0


async def test_ingest_after_a_failed_commit_replays_to_a_real_201(quiet_client):
    """The phone's queue retries with the SAME Idempotency-Key. That retry must create the
    lead (201), never a 200 replaying a response for a row that was rolled back."""
    token = (await otp_login(quiet_client, "owner@example.com"))["access_token"]
    event = await create_event(quiet_client, token)
    body = _lead_body()
    headers = {**auth(token), "Idempotency-Key": body["client_uuid"]}

    with commit_fails():
        first = await quiet_client.post(
            f"/v1/events/{event['id']}/leads", json=body, headers=headers
        )
    assert_opaque_500(first)

    retry = await quiet_client.post(f"/v1/events/{event['id']}/leads", json=body, headers=headers)
    assert retry.status_code == 201, retry.text
    lead_id = retry.json()["id"]
    # Not a phantom: the id in the 201 resolves to a committed, readable lead.
    fetched = await quiet_client.get(f"/v1/leads/{lead_id}", headers=auth(token))
    assert fetched.status_code == 200 and fetched.json()["email"] == body["email"]
    assert await _count(Lead) == 1

    # And the key is now genuinely burned: a third send replays the real response.
    third = await quiet_client.post(f"/v1/events/{event['id']}/leads", json=body, headers=headers)
    assert third.status_code == 201 and third.json()["id"] == lead_id
    assert await _count(Lead) == 1


async def test_batch_ingest_commit_failure_leaves_no_leads(quiet_client):
    token = (await otp_login(quiet_client, "owner@example.com"))["access_token"]
    event = await create_event(quiet_client, token)
    items = [_lead_body(email="a@example.com"), _lead_body(email="b@example.com")]

    with commit_fails():
        r = await quiet_client.post(
            f"/v1/events/{event['id']}/leads:batch", json=items, headers=auth(token)
        )
    assert_opaque_500(r)
    assert await _count(Lead) == 0  # all-or-nothing: no half-flushed batch


async def test_lead_delete_commit_failure_keeps_the_lead(quiet_client):
    token = (await otp_login(quiet_client, "owner@example.com"))["access_token"]
    event = await create_event(quiet_client, token)
    lead = await _post_lead(quiet_client, token, event["id"])
    before_activity = await _count(AdminActivity)

    with commit_fails():
        r = await quiet_client.delete(f"/v1/leads/{lead['id']}", headers=auth(token))
    assert_opaque_500(r)
    # A 500 on delete means "still there" — the client must not drop it from its list.
    still = await quiet_client.get(f"/v1/leads/{lead['id']}", headers=auth(token))
    assert still.status_code == 200 and still.json()["id"] == lead["id"]
    assert await _count(AdminActivity) == before_activity


async def test_lead_patch_commit_failure_keeps_the_photo_retention_schedule(quiet_client):
    """The delete path also reschedules the capture image for deletion; a failed commit must
    not leave a photo marked for cleanup while its lead survives."""
    token = (await otp_login(quiet_client, "owner@example.com"))["access_token"]
    event = await create_event(quiet_client, token)
    key = (
        await quiet_client.post("/v1/uploads", json={}, headers=auth(token))
    ).json()["object_key"]
    lead = await _post_lead(quiet_client, token, event["id"], source_type="photo",
                            image_object_key=key, email=None)
    async with SessionLocal() as db:
        before = (
            await db.execute(select(CaptureImage).where(CaptureImage.object_key == key))
        ).scalar_one()
        before_delete_after = before.delete_after

    with commit_fails():
        r = await quiet_client.delete(f"/v1/leads/{lead['id']}", headers=auth(token))
    assert_opaque_500(r)
    async with SessionLocal() as db:
        after = (
            await db.execute(select(CaptureImage).where(CaptureImage.object_key == key))
        ).scalar_one()
    assert after.delete_after == before_delete_after
    assert after.deletion_started_at is None and after.deleted_at is None


# --- uploads --------------------------------------------------------------- #


async def test_upload_presign_commit_failure_leaves_no_image_lock(quiet_client):
    """The presign registers a CaptureImage row so the key can later be attached. A 500 must
    not leave a lock row for a URL the client never received."""
    token = (await otp_login(quiet_client, "owner@example.com"))["access_token"]

    with commit_fails():
        r = await quiet_client.post("/v1/uploads", json={}, headers=auth(token))
    assert_opaque_500(r)
    assert "url" not in r.text and "Signature" not in r.text
    assert await _count(CaptureImage) == 0


# --- auth ------------------------------------------------------------------ #


async def test_email_start_commit_failure_leaves_no_auth_request(quiet_client):
    with commit_fails():
        r = await quiet_client.post("/v1/auth/email/start", json={"email": "owner@example.com"})
    assert_opaque_500(r)
    assert "auth_request_id" not in r.text
    assert await _count(AuthRequest) == 0
    # The caller can start over immediately: the resend throttle is keyed off a committed row.
    again = await quiet_client.post("/v1/auth/email/start", json={"email": "owner@example.com"})
    assert again.status_code == 200, again.text


async def test_email_verify_commit_failure_issues_no_token_and_keeps_the_code_usable(
    quiet_client,
):
    from app.core.email import get_email_provider

    start = await quiet_client.post("/v1/auth/email/start", json={"email": "owner@example.com"})
    auth_request_id = start.json()["auth_request_id"]
    code = get_email_provider().sent["owner@example.com"]

    with commit_fails():
        r = await quiet_client.post(
            "/v1/auth/email/verify", json={"auth_request_id": auth_request_id, "code": code}
        )
    assert_opaque_500(r)
    assert "access_token" not in r.text
    assert await _count(RefreshToken) == 0  # no session handed out for a failed sign-in
    assert await _count(User) == 0  # nor a half-created account
    async with SessionLocal() as db:
        req = (
            await db.execute(
                select(AuthRequest).where(AuthRequest.id == uuid.UUID(auth_request_id))
            )
        ).scalar_one()
    assert req.consumed_at is None and req.attempts == 0

    # The single-use code was not burned by the failure: the retry signs in.
    retry = await quiet_client.post(
        "/v1/auth/email/verify", json={"auth_request_id": auth_request_id, "code": code}
    )
    assert retry.status_code == 200, retry.text
    assert retry.json()["access_token"]


async def test_refresh_commit_failure_does_not_revoke_the_old_refresh_token(quiet_client):
    tokens = await otp_login(quiet_client, "owner@example.com")

    with commit_fails():
        r = await quiet_client.post(
            "/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]}
        )
    assert_opaque_500(r)
    async with SessionLocal() as db:
        rows = (await db.execute(select(RefreshToken))).scalars().all()
    assert len(rows) == 1 and rows[0].revoked_at is None

    # The device is not locked out: the same refresh token still mints access.
    ok = await quiet_client.post(
        "/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]}
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["refresh_token"] == tokens["refresh_token"]
    me = await quiet_client.get("/v1/me", headers=auth(ok.json()["access_token"]))
    assert me.status_code == 200


async def test_logout_commit_failure_leaves_the_session_alive(quiet_client):
    """A 500 on logout means "still signed in". Reporting success for a revocation that rolled
    back would tell a user their stolen device was cut off when it was not."""
    tokens = await otp_login(quiet_client, "owner@example.com")

    with commit_fails():
        r = await quiet_client.post(
            "/v1/auth/logout", json={"all_devices": True}, headers=auth(tokens["access_token"])
        )
    assert_opaque_500(r)
    async with SessionLocal() as db:
        rows = (await db.execute(select(RefreshToken))).scalars().all()
    assert len(rows) == 1 and rows[0].revoked_at is None
    ok = await quiet_client.post(
        "/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]}
    )
    assert ok.status_code == 200, ok.text


async def test_single_device_logout_commit_failure_keeps_that_token_alive(quiet_client):
    """The per-device branch (`logout` with a refresh_token) revokes exactly one session.
    A failed commit must revoke none — and must not revoke the other device's token either."""
    phone = await otp_login(quiet_client, "owner@example.com")
    laptop = await quiet_client.post(
        "/v1/auth/refresh", json={"refresh_token": phone["refresh_token"]}
    )
    assert laptop.status_code == 200

    with commit_fails():
        r = await quiet_client.post(
            "/v1/auth/logout",
            json={"refresh_token": phone["refresh_token"]},
            headers=auth(phone["access_token"]),
        )
    assert_opaque_500(r)
    async with SessionLocal() as db:
        rows = (await db.execute(select(RefreshToken))).scalars().all()
    assert [row.revoked_at for row in rows] == [None]

    # Retried, it does revoke — proving the test exercised the real revocation branch.
    ok = await quiet_client.post(
        "/v1/auth/logout",
        json={"refresh_token": phone["refresh_token"]},
        headers=auth(phone["access_token"]),
    )
    assert ok.status_code == 204, ok.text
    dead = await quiet_client.post(
        "/v1/auth/refresh", json={"refresh_token": phone["refresh_token"]}
    )
    assert dead.status_code == 401
