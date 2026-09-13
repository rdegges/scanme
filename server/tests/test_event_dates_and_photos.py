"""Calendar events and private original-photo review, across the API/DB/worker boundary."""

import uuid
from datetime import timedelta

import pytest
from botocore.exceptions import ClientError
from sqlalchemy import text

from app.core import capture_images, storage
from app.database import SessionLocal
from app.worker import sweep_capture_images
from tests.helpers import auth, create_event, otp_login


async def setup(client):
    token = (await otp_login(client, "owner@example.com"))["access_token"]
    event = await create_event(client, token)
    return token, event


async def photo(client, token, event, key=None):
    if key is None:
        upload = await client.post("/v1/uploads", json={}, headers=auth(token))
        assert upload.status_code == 200, upload.text
        key = upload.json()["object_key"]
    body = {
        "client_uuid": str(uuid.uuid4()),
        "source_type": "photo",
        "captured_at": "2026-09-07T12:00:00Z",
        "image_object_key": key,
    }
    response = await client.post(
        f"/v1/events/{event['id']}/leads",
        json=body,
        headers={**auth(token), "Idempotency-Key": body["client_uuid"]},
    )
    assert response.status_code == 201, response.text
    return response.json(), key


async def expire_puts():
    async with SessionLocal() as db:
        await db.execute(
            text("UPDATE capture_image SET upload_expires_at = now() - interval '1 hour'")
        )
        await db.commit()


async def test_calendar_event_optional_fields_and_export(client):
    token, _ = await setup(client)
    response = await client.post(
        "/v1/events",
        headers=auth(token),
        json={
            "name": "Community Day",
            "timezone": "America/Los_Angeles",
            "starts_at": "2026-11-01",
            "description": "Meet developers at booth 4.",
            "campaign_name": "FY27 Community",
        },
    )
    assert response.status_code == 201, response.text
    event = response.json()
    assert event["starts_at"] == "2026-11-01" and event["ends_at"] is None
    url = f"/v1/events/{event['id']}"
    changed = await client.patch(url, headers=auth(token), json={"ends_at": "2026-11-02"})
    assert changed.status_code == 200 and changed.json()["ends_at"] == "2026-11-02"
    exported = (await client.get(f"{url}/export?format=json", headers=auth(token))).json()
    assert exported["campaign_name"] == "FY27 Community"
    assert exported["event_description"] == "Meet developers at booth 4."
    # Travel/timezone changes do not move the dates. Clearing is different from omission.
    cleared = await client.patch(
        url,
        headers=auth(token),
        json={
            "timezone": "Pacific/Auckland",
            "ends_at": None,
            "description": None,
            "campaign_name": None,
        },
    )
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["starts_at"] == "2026-11-01"
    for field in ("ends_at", "description", "campaign_name"):
        assert cleared.json()[field] is None
    fetched = (await client.get(url, headers=auth(token))).json()
    assert fetched["description"] is None and fetched["campaign_name"] is None


@pytest.mark.parametrize(
    "zone,stamp,expected",
    [
        ("America/Los_Angeles", "2026-09-08T01:00:00Z", "2026-09-07"),
        ("Pacific/Auckland", "2026-09-07T23:00:00Z", "2026-09-08"),
    ],
)
async def test_legacy_event_instants_become_event_local_dates(client, zone, stamp, expected):
    token, _ = await setup(client)
    response = await client.post(
        "/v1/events",
        headers=auth(token),
        json={
            "name": "Legacy",
            "timezone": zone,
            "starts_at": stamp,
        },
    )
    assert response.status_code == 201, response.text
    assert response.json()["starts_at"] == expected


@pytest.mark.parametrize(
    "change",
    [
        {"ends_at": "2026-04-01"},
        {"starts_at": "2026-02-30"},
        {"starts_at": 0},
        {"starts_at": "2026-05-04T00:00:00"},
        {"description": "x" * 4001},
        {"campaign_name": "x" * 201},
    ],
)
async def test_event_rejects_invalid_dates_and_metadata(client, change):
    token, event = await setup(client)
    response = await client.patch(f"/v1/events/{event['id']}", headers=auth(token), json=change)
    assert response.status_code == 422, response.text


async def test_photo_access_is_private_shared_and_bounded(client, monkeypatch):
    token, event = await setup(client)
    lead, key = await photo(client, token, event)
    assert lead["has_capture_image"] is True
    monkeypatch.setattr(
        storage, "get_object", lambda object_key: b"original" if object_key == key else b"wrong"
    )
    url = f"/v1/leads/{lead['id']}/image"
    assert (await client.get(url)).status_code == 401
    teammate = (await otp_login(client, "rep@example.com"))["access_token"]
    response = await client.get(url, headers=auth(teammate))
    assert response.status_code == 200 and response.content == b"original"
    assert "no-store" in response.headers["cache-control"]
    assert response.headers["x-content-type-options"] == "nosniff"
    unknown = await client.get(f"/v1/leads/{uuid.uuid4()}/image", headers=auth(token))
    assert unknown.status_code == 404
    member = (await client.get("/v1/me", headers=auth(teammate))).json()
    disabled = await client.patch(
        f"/v1/users/{member['id']}", json={"disabled": True}, headers=auth(token)
    )
    assert disabled.status_code == 200
    assert (await client.get(url, headers=auth(teammate))).status_code == 401

    def oversized(key):
        raise storage.ObjectTooLarge()

    monkeypatch.setattr(storage, "get_object", oversized)
    assert (await client.get(url, headers=auth(token))).status_code == 413

    def missing(key):
        raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")

    monkeypatch.setattr(storage, "get_object", missing)
    assert (await client.get(url, headers=auth(token))).status_code == 404


async def test_deleting_lead_durably_deletes_image_with_retry(client, monkeypatch):
    token, event = await setup(client)
    lead, key = await photo(client, token, event)
    deleted = []
    monkeypatch.setattr(storage, "delete_object", lambda key: deleted.append(key))
    assert await sweep_capture_images({}) == 0  # attached images never expire
    teammate = (await otp_login(client, "rep@example.com"))["access_token"]
    url = f"/v1/leads/{lead['id']}"
    assert (await client.delete(url, headers=auth(teammate))).status_code == 403
    await expire_puts()
    assert (await client.delete(url, headers=auth(token))).status_code == 204
    assert (await client.get(f"{url}/image", headers=auth(token))).status_code == 404

    def unavailable(key):
        raise OSError("offline")

    monkeypatch.setattr(storage, "delete_object", unavailable)
    assert await sweep_capture_images({}) == 0
    async with SessionLocal() as db:
        await db.execute(text("UPDATE capture_image SET delete_after = now()"))
        await db.commit()
    monkeypatch.setattr(storage, "delete_object", lambda key: deleted.append(key))
    assert await sweep_capture_images({}) == 1
    assert deleted == [key]
    assert await sweep_capture_images({}) == 0


async def test_shared_object_survives_until_last_lead_is_deleted(client, monkeypatch):
    token, event = await setup(client)
    first, key = await photo(client, token, event)
    second, _ = await photo(client, token, event, key)
    await expire_puts()
    deleted = []
    monkeypatch.setattr(storage, "delete_object", lambda key: deleted.append(key))
    await client.delete(f"/v1/leads/{first['id']}", headers=auth(token))
    assert await sweep_capture_images({}) == 0 and deleted == []
    await client.delete(f"/v1/leads/{second['id']}", headers=auth(token))
    assert await sweep_capture_images({}) == 1 and deleted == [key]


async def test_final_deletion_waits_for_signed_put_expiry(client, monkeypatch):
    token, event = await setup(client)
    lead, key = await photo(client, token, event)
    deleted = []
    monkeypatch.setattr(storage, "delete_object", lambda key: deleted.append(key))
    assert (await client.delete(f"/v1/leads/{lead['id']}", headers=auth(token))).status_code == 204
    assert await sweep_capture_images({}) == 0 and deleted == []
    future = capture_images.now() + timedelta(days=2)
    monkeypatch.setattr(capture_images, "now", lambda: future)
    assert await sweep_capture_images({}) == 1 and deleted == [key]


@pytest.mark.parametrize("concurrent", [False, True])
async def test_duplicate_photo_keeps_its_own_original(client, monkeypatch, concurrent):
    import asyncio

    token, event = await setup(client)
    bodies = []
    for _ in range(2):
        key = (await client.post("/v1/uploads", json={}, headers=auth(token))).json()["object_key"]
        bodies.append(
            {
                "client_uuid": str(uuid.uuid4()),
                "captured_at": "2026-09-07T12:00:00Z",
                "source_type": "photo",
                "image_object_key": key,
                "email": "ada@example.com",
            }
        )

    async def send(body):
        return await client.post(
            f"/v1/events/{event['id']}/leads",
            json=body,
            headers={**auth(token), "Idempotency-Key": body["client_uuid"]},
        )

    responses = (
        await asyncio.gather(*(send(body) for body in bodies))
        if concurrent
        else [await send(body) for body in bodies]
    )
    assert [r.status_code for r in responses] == [201, 201]
    leads = [r.json() for r in responses]
    assert sorted(lead["dedup_state"] for lead in leads) == ["duplicate", "primary"]
    assert leads[0]["id"] != leads[1]["id"]
    monkeypatch.setattr(storage, "get_object", lambda key: key.encode())
    for lead, body in zip(leads, bodies, strict=True):
        original = await client.get(f"/v1/leads/{lead['id']}/image", headers=auth(token))
        assert original.content == body["image_object_key"].encode()
    replay = await send(bodies[1])
    assert replay.json()["id"] == leads[1]["id"]


async def test_migrations_preserve_event_local_days_and_existing_image_references(client):
    import importlib
    import os

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import NullPool

    token, event = await setup(client)
    _, key = await photo(client, token, event)
    from tests.conftest import _TEST_DB

    url = os.environ["ADMIN_DATABASE_URL"]
    assert url.endswith("/" + _TEST_DB)  # DDL only against the suite's disposable database
    engine = create_async_engine(url, poolclass=NullPool)
    dates = importlib.import_module("migrations.versions.0009_event_calendar_dates")
    images = importlib.import_module("migrations.versions.0010_capture_image_lifecycle")

    def migrate(connection, action):
        with Operations.context(MigrationContext.configure(connection)):
            action()

    try:
        async with engine.connect() as conn:
            transaction = await conn.begin()
            try:
                await conn.run_sync(lambda c: migrate(c, images.downgrade))
                await conn.run_sync(lambda c: migrate(c, dates.downgrade))
                await conn.execute(
                    text("""
                    UPDATE event SET timezone = 'America/Los_Angeles',
                        starts_at = '2026-09-08T01:00:00Z', ends_at = '2026-09-08T03:00:00Z'
                    WHERE id = :id
                """),
                    {"id": event["id"]},
                )
                await conn.run_sync(lambda c: migrate(c, dates.upgrade))
                await conn.run_sync(lambda c: migrate(c, images.upgrade))
                start, end = (
                    await conn.execute(
                        text("SELECT starts_at, ends_at FROM event WHERE id = :id"),
                        {"id": event["id"]},
                    )
                ).one()
                assert start.isoformat() == "2026-09-07" and end is None
                retained = (
                    await conn.execute(
                        text("SELECT delete_after FROM capture_image WHERE object_key = :key"),
                        {"key": key},
                    )
                ).one()
                assert retained.delete_after is None
            finally:
                await transaction.rollback()  # restores the original schema/data, even on failure
    finally:
        await engine.dispose()


async def test_abandoned_upload_expires_and_cannot_be_attached_later(client, monkeypatch):
    token, event = await setup(client)
    key = (await client.post("/v1/uploads", json={}, headers=auth(token))).json()["object_key"]
    deleted = []
    monkeypatch.setattr(storage, "delete_object", lambda key: deleted.append(key))
    assert await sweep_capture_images({}) == 0
    async with SessionLocal() as db:
        await db.execute(text("UPDATE capture_image SET delete_after = now()"))
        await db.commit()
    assert await sweep_capture_images({}) == 1 and deleted == [key]
    body = {
        "client_uuid": str(uuid.uuid4()),
        "captured_at": "2026-09-07T12:00:00Z",
        "source_type": "photo",
        "image_object_key": key,
    }
    response = await client.post(
        f"/v1/events/{event['id']}/leads",
        json=body,
        headers={**auth(token), "Idempotency-Key": body["client_uuid"]},
    )
    assert response.status_code == 422, response.text
    assert response.json()["detail"] == "capture_image_expired"
    body.pop("image_object_key")
    response = await client.post(
        f"/v1/events/{event['id']}/leads",
        json=body,
        headers={**auth(token), "Idempotency-Key": body["client_uuid"]},
    )
    assert response.status_code == 422
    body["image_object_key"] = (
        await client.post("/v1/uploads", json={}, headers=auth(token))
    ).json()["object_key"]
    recovered = await client.post(
        f"/v1/events/{event['id']}/leads",
        json=body,
        headers={**auth(token), "Idempotency-Key": body["client_uuid"]},
    )
    assert recovered.status_code == 201, recovered.text


async def test_interrupted_cleanup_cannot_lose_a_new_attachment(client, monkeypatch):
    token, event = await setup(client)
    key = (await client.post("/v1/uploads", json={}, headers=auth(token))).json()["object_key"]
    async with SessionLocal() as db:
        await db.execute(text("UPDATE capture_image SET delete_after = now()"))
        assert await capture_images.claim_images(db) == [key]
        await db.commit()
    # A worker stopped here, or its S3 thread outlived a cancelled task. The durable claim
    # must reject attachments even though deletion has not yet been confirmed.
    body = {
        "client_uuid": str(uuid.uuid4()),
        "captured_at": "2026-09-07T12:00:00Z",
        "source_type": "photo",
        "image_object_key": key,
    }
    rejected = await client.post(
        f"/v1/events/{event['id']}/leads",
        json=body,
        headers={**auth(token), "Idempotency-Key": body["client_uuid"]},
    )
    assert rejected.status_code == 422
    assert rejected.json()["detail"] == "capture_image_expired"
    future = capture_images.now() + timedelta(minutes=10)
    monkeypatch.setattr(capture_images, "now", lambda: future)
    deleted = []
    monkeypatch.setattr(storage, "delete_object", lambda key: deleted.append(key))
    assert await sweep_capture_images({}) == 1 and deleted == [key]


async def test_photo_capture_recovers_when_a_concurrent_primary_wins(client, monkeypatch):
    """Force the interleaving the retry branch exists for: both captures clear the duplicate
    pre-check before either row is committed, so one INSERT must lose and recover."""
    import asyncio

    from app.api import leads as leads_api

    token, event = await setup(client)
    real_lock = leads_api.lock_image
    both_past_the_precheck = asyncio.Barrier(2)

    async def synchronized(db, object_key):
        # Fail fast instead of hanging if only one request ever reaches this point.
        await asyncio.wait_for(both_past_the_precheck.wait(), timeout=20)
        return await real_lock(db, object_key)

    monkeypatch.setattr(leads_api, "lock_image", synchronized)
    bodies = []
    for _ in range(2):
        key = (await client.post("/v1/uploads", json={}, headers=auth(token))).json()["object_key"]
        bodies.append({
            "client_uuid": str(uuid.uuid4()),
            "captured_at": "2026-09-07T12:00:00Z",
            "source_type": "photo",
            "image_object_key": key,
            "email": "ada@example.com",
        })

    async def send(body):
        return await client.post(
            f"/v1/events/{event['id']}/leads",
            json=body,
            headers={**auth(token), "Idempotency-Key": body["client_uuid"]},
        )

    responses = await asyncio.gather(*(send(body) for body in bodies))
    assert [r.status_code for r in responses] == [201, 201], [r.text for r in responses]
    leads = [r.json() for r in responses]
    assert sorted(lead["dedup_state"] for lead in leads) == ["duplicate", "primary"]
    assert {lead["client_uuid"] for lead in leads} == {body["client_uuid"] for body in bodies}
    monkeypatch.setattr(storage, "get_object", lambda key: key.encode())
    for lead, body in zip(leads, bodies, strict=True):
        assert lead["has_capture_image"] is True
        original = await client.get(f"/v1/leads/{lead['id']}/image", headers=auth(token))
        assert original.content == body["image_object_key"].encode()
    # The loser keeps a durable extraction job, so its photo is still read and reviewed.
    for lead in leads:
        poll = await client.get(f"/v1/leads/{lead['id']}/extraction", headers=auth(token))
        assert poll.json()["job_state"] == "queued", poll.text
