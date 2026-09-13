"""Measured photo storage (spec STORE-1, scenario 15): unknown and stale sizes are told apart
from zero, shared keys count once in company totals, a provider failure stays visible, and the
worker's batch is bounded and network-free under locks."""

import uuid
from datetime import UTC, datetime, timedelta

from botocore.exceptions import ClientError
from sqlalchemy import select, update

from app.core import storage, storage_usage
from app.database import SessionLocal
from app.models import CaptureImage, Lead
from tests.helpers import auth, create_event, otp_login


async def _setup(client):
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    o = auth(tok)
    ev = (await create_event(client, tok))["id"]
    me = (await client.get("/v1/me", headers=o)).json()["id"]
    return o, ev, me


async def _photo_lead(client, o, ev, me, key=None, **fields):
    """A lead with an attached photo: presign (registers the key), then ingest referencing it."""
    if key is None:
        r = await client.post("/v1/uploads", json={"content_type": "image/jpeg"}, headers=o)
        assert r.status_code == 200, r.text
        key = r.json()["object_key"]
    client_uuid = str(uuid.uuid4())
    r = await client.post(
        f"/v1/events/{ev}/leads",
        json={
            "client_uuid": client_uuid,
            "captured_at": "2026-05-04T10:00:00-07:00",
            "source_type": "photo",
            "image_object_key": key,
            **fields,
        },
        headers={**o, "Idempotency-Key": client_uuid},
    )
    assert r.status_code == 201, r.text
    return key, r.json()


async def _set(key, **values):
    async with SessionLocal() as db:
        await db.execute(
            update(CaptureImage).where(CaptureImage.object_key == key).values(**values)
        )
        await db.commit()


async def test_unknown_stale_and_zero_are_distinct(client, monkeypatch):
    o, ev, me = await _setup(client)
    key, _ = await _photo_lead(client, o, ev, me, email="a@x.com")
    async with SessionLocal() as db:
        usage = await storage_usage.summary(db)
    assert usage.company_photos.objects == 1 and usage.company_photos.unknown == 1
    assert usage.unmeasured == 1 and usage.measured_at is None
    assert storage_usage.bucket_bytes(usage.company_photos) == "Unknown"
    # A measured size is a number; a failure later keeps it and shows the failure.
    async with SessionLocal() as db, db.begin():
        await storage_usage.record_measurement(db, key, size=2048, error=None)
    async with SessionLocal() as db:
        usage = await storage_usage.summary(db)
    assert usage.company_photos.known_bytes == 2048 and usage.unmeasured == 0
    assert usage.measured_at is not None and usage.last_error is None
    checked = usage.measured_at
    async with SessionLocal() as db, db.begin():
        await storage_usage.record_measurement(db, key, size=None, error="ClientError (503)")
    async with SessionLocal() as db:
        usage = await storage_usage.summary(db)
        row = (
            await db.execute(select(CaptureImage).where(CaptureImage.object_key == key))
        ).scalar_one()
    assert row.byte_size == 2048 and row.size_checked_at == checked  # stale, kept
    assert usage.last_error == "ClientError (503)" and usage.last_error_at is not None
    assert usage.company_photos.known_bytes == 2048
    # An absent object is zero bytes and flagged missing, not "unknown".
    async with SessionLocal() as db, db.begin():
        await storage_usage.record_measurement(db, key, size=None, error=None)
    async with SessionLocal() as db:
        usage = await storage_usage.summary(db)
    assert usage.company_photos.known_bytes == 0 and usage.company_photos.unknown == 0
    assert usage.missing == 1 and usage.events[0].missing == 1
    assert usage.last_error is None  # not_found is not a provider failure
    assert storage_usage.human_bytes(None) == "Unknown"
    assert storage_usage.human_bytes(0) == "0 B" and storage_usage.human_bytes(1536) == "1.5 KB"


async def test_shared_keys_count_once_for_the_company_and_are_flagged_per_event(client):
    o, ev, me = await _setup(client)
    tok2 = (await otp_login(client, "owner@example.com"))["access_token"]
    ev2 = (await create_event(client, tok2, name="Second"))["id"]
    key, lead = await _photo_lead(client, o, ev, me, email="a@x.com")
    # The same object referenced by a lead in another event (a duplicate record there).
    async with SessionLocal() as db, db.begin():
        db.add(
            Lead(
                event_id=uuid.UUID(ev2),
                captured_by=uuid.UUID(me),
                client_uuid=uuid.uuid4(),
                captured_at=datetime(2026, 5, 4, 12, tzinfo=UTC),
                source_type="photo",
                dedup_state="duplicate",
                image_object_key=key,
            )
        )
    await _set(key, byte_size=4096, size_checked_at=datetime.now(UTC))
    async with SessionLocal() as db:
        usage = await storage_usage.summary(db)
    assert usage.company_photos.objects == 1 and usage.company_photos.known_bytes == 4096
    assert usage.shared_keys == 1
    by_name = {eu.event.name: eu for eu in usage.events}
    assert by_name["RSAC 2026"].attached.objects == 1 and by_name["RSAC 2026"].shared == 1
    assert by_name["Second"].duplicates.objects == 1 and by_name["Second"].shared == 1
    assert by_name["Second"].attached.objects == 0


async def test_abandoned_and_pending_deletion_are_their_own_buckets(client):
    o, ev, me = await _setup(client)
    r = await client.post("/v1/uploads", json={"content_type": "image/jpeg"}, headers=o)
    abandoned = r.json()["object_key"]  # presigned, never referenced
    key, lead = await _photo_lead(client, o, ev, me, email="a@x.com")
    async with SessionLocal() as db:
        usage = await storage_usage.summary(db)
    assert usage.abandoned.objects == 1 and usage.company_photos.objects == 1
    # Deleting the lead schedules its photo: no longer attached; inside its fence window it is
    # unreferenced (abandoned), and once due or claimed it is pending deletion.
    assert (await client.delete(f"/v1/leads/{lead['id']}", headers=o)).status_code == 204
    async with SessionLocal() as db:
        usage = await storage_usage.summary(db)
    assert usage.company_photos.objects == 0 and usage.abandoned.objects == 2
    assert usage.pending_deletion.objects == 0 and abandoned != key
    await _set(key, deletion_started_at=datetime.now(UTC))
    async with SessionLocal() as db:
        usage = await storage_usage.summary(db)
    assert usage.pending_deletion.objects == 1 and usage.abandoned.objects == 1
    await _set(abandoned, delete_after=datetime.now(UTC) - timedelta(seconds=1))
    async with SessionLocal() as db:
        usage = await storage_usage.summary(db)
    assert usage.pending_deletion.objects == 2 and usage.abandoned.objects == 0
    # Once the worker finishes the delete, the object leaves every bucket.
    await _set(key, deleted_at=datetime.now(UTC))
    async with SessionLocal() as db:
        usage = await storage_usage.summary(db)
    assert usage.pending_deletion.objects == 1


async def test_measurement_batch_is_bounded_unmeasured_first_and_stale_after_a_week(client):
    o, ev, me = await _setup(client)
    keys = []
    for i in range(3):
        key, _ = await _photo_lead(client, o, ev, me, email=f"p{i}@x.com")
        keys.append(key)
    fresh = datetime.now(UTC)
    await _set(keys[0], byte_size=10, size_checked_at=fresh)
    await _set(keys[1], byte_size=10, size_checked_at=fresh - timedelta(days=8))
    async with SessionLocal() as db:
        picked = await storage_usage.keys_to_measure(db, limit=1)
        assert picked == [keys[2]]  # unmeasured first
        picked = await storage_usage.keys_to_measure(db)
        assert picked == [keys[2], keys[1]]  # then the stale one; the fresh one waits
    # The worker sweep: HEAD outside transactions, absent objects and failures recorded.
    from app.worker import sweep_storage_measurements

    calls = []

    def head(key):
        calls.append(key)
        if key == keys[2]:
            return 777
        raise ClientError({"Error": {"Code": "503"}}, "HeadObject")

    monkeypatch_target = storage
    original = monkeypatch_target.object_size
    monkeypatch_target.object_size = head
    try:
        measured = await sweep_storage_measurements({})
    finally:
        monkeypatch_target.object_size = original
    assert measured == 1 and sorted(calls) == sorted([keys[2], keys[1]])
    async with SessionLocal() as db:
        rows = {r.object_key: r for r in (await db.execute(select(CaptureImage))).scalars().all()}
    assert rows[keys[2]].byte_size == 777 and rows[keys[2]].last_error is None
    assert rows[keys[1]].byte_size == 10 and rows[keys[1]].last_error == "ClientError (503)"
    assert rows[keys[1]].size_checked_at == fresh - timedelta(days=8)  # stale, kept


async def test_legacy_attachments_are_registered_and_the_error_is_sanitized(client):
    o, ev, me = await _setup(client)
    key, lead = await _photo_lead(client, o, ev, me, email="a@x.com")
    # Simulate a lead that predates the registry.
    async with SessionLocal() as db:
        await db.execute(
            update(Lead)
            .where(Lead.id == uuid.UUID(lead["id"]))
            .values(image_object_key="legacy/one.jpg")
        )
        await db.execute(CaptureImage.__table__.delete().where(CaptureImage.object_key == key))
        await db.commit()
    async with SessionLocal() as db, db.begin():
        assert await storage_usage.register_legacy_attachments(db) == 1
        assert await storage_usage.register_legacy_attachments(db) == 0
    async with SessionLocal() as db:
        row = (
            await db.execute(
                select(CaptureImage).where(CaptureImage.object_key == "legacy/one.jpg")
            )
        ).scalar_one()
        assert row.delete_after is None and row.byte_size is None
        usage = await storage_usage.summary(db)
    assert usage.company_photos.objects == 1 and usage.unmeasured == 1
    exc = ClientError({"Error": {"Code": "AccessDenied", "Message": "secret-host key"}}, "Head")
    text = storage_usage.sanitize_error(exc)
    assert text == "ClientError (AccessDenied)" and "secret" not in text
    assert storage_usage.sanitize_error(RuntimeError("x" * 500)) == "RuntimeError"


async def test_object_size_maps_absence_to_none(monkeypatch):
    class FakeClient:
        def head_object(self, Bucket, Key):
            if Key == "gone":
                raise ClientError({"Error": {"Code": "404"}}, "HeadObject")
            if Key == "down":
                raise ClientError({"Error": {"Code": "503"}}, "HeadObject")
            return {"ContentLength": 42}

    monkeypatch.setattr(storage, "_client", lambda endpoint: FakeClient())
    assert storage.object_size("there") == 42
    assert storage.object_size("gone") is None
    try:
        storage.object_size("down")
    except ClientError as exc:
        assert exc.response["Error"]["Code"] == "503"
    else:  # pragma: no cover
        raise AssertionError("a provider failure must propagate")


async def test_failing_keys_wait_an_hour_and_do_not_starve_the_batch(client):
    o, ev, me = await _setup(client)
    keys = []
    for i in range(3):
        key, _ = await _photo_lead(client, o, ev, me, email=f"s{i}@x.com")
        keys.append(key)
    stamp = datetime.now(UTC)
    # Two keys failed a minute ago; one measurement is a month old.
    await _set(keys[0], last_error="ClientError (403)", error_at=stamp - timedelta(minutes=1))
    await _set(keys[1], last_error="ClientError (403)", error_at=stamp - timedelta(minutes=1))
    await _set(keys[2], byte_size=10, size_checked_at=stamp - timedelta(days=30))
    async with SessionLocal() as db:
        assert await storage_usage.keys_to_measure(db, limit=2) == [keys[2]]
    # After their hour the failed keys are picked again, unmeasured first.
    await _set(keys[0], error_at=stamp - timedelta(hours=2))
    async with SessionLocal() as db:
        assert await storage_usage.keys_to_measure(db, limit=2) == [keys[0], keys[2]]


async def test_a_hanging_provider_is_recorded_as_a_timeout(client, monkeypatch):
    import time

    from app.worker import sweep_storage_measurements

    o, ev, me = await _setup(client)
    key, _ = await _photo_lead(client, o, ev, me, email="h@x.com")
    monkeypatch.setattr(storage_usage, "HEAD_TIMEOUT", 0.2)
    monkeypatch.setattr(storage, "object_size", lambda k: time.sleep(1) or 5)
    assert await sweep_storage_measurements({}) == 0
    async with SessionLocal() as db:
        row = (
            await db.execute(select(CaptureImage).where(CaptureImage.object_key == key))
        ).scalar_one()
        usage = await storage_usage.summary(db)
    assert row.last_error == "Timeout" and row.byte_size is None
    assert usage.last_error == "Timeout" and usage.unmeasured == 1


async def test_deletion_failures_surface_on_the_storage_page(client, monkeypatch):
    from app.worker import sweep_capture_images

    o, ev, me = await _setup(client)
    key, lead = await _photo_lead(client, o, ev, me, email="d@x.com")
    assert (await client.delete(f"/v1/leads/{lead['id']}", headers=o)).status_code == 204
    await _set(key, delete_after=datetime.now(UTC) - timedelta(seconds=1))

    def refused(k):
        raise ClientError({"Error": {"Code": "AccessDenied"}}, "DeleteObject")

    monkeypatch.setattr(storage, "delete_object", refused)
    assert await sweep_capture_images({}) == 0
    async with SessionLocal() as db:
        usage = await storage_usage.summary(db)
    assert usage.last_error == "ClientError (AccessDenied)"
    assert usage.pending_deletion.objects == 1


async def test_a_confirmed_absence_outranks_a_later_failure(client):
    o, ev, me = await _setup(client)
    key, _ = await _photo_lead(client, o, ev, me, email="a@x.com")
    async with SessionLocal() as db, db.begin():
        await storage_usage.record_measurement(db, key, size=None, error=None)
    async with SessionLocal() as db, db.begin():
        await storage_usage.record_measurement(db, key, size=None, error="ClientError (503)")
    async with SessionLocal() as db:
        row = (
            await db.execute(select(CaptureImage).where(CaptureImage.object_key == key))
        ).scalar_one()
        usage = await storage_usage.summary(db)
    assert row.last_error == storage_usage.NOT_FOUND and row.byte_size == 0
    assert usage.missing == 1 and usage.last_error is None
