"""Hostile and lossy paths through measured photo storage (spec STORE-1, scenario 15).

`test_storage_usage.py` covers the happy rollup, the shared key across two events, the bounded
batch, and one sanitized error. This file covers what the registry and the worker must survive
that the page's numbers depend on: every registry state classified exactly once, a key shared
inside one event and by a primary plus its duplicate, a still-referenced photo that another
lead's deletion has scheduled, a provider that fails in shapes botocore does not promise, the
cron's obligation never to raise, the promise that no row lock is held across a network call,
and a legacy backfill that is bounded, idempotent, and safe with repeated keys.
"""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select, text, update

from app.core import storage, storage_usage
from app.core.capture_images import claim_images
from app.core.security import now
from app.database import SessionLocal
from app.models import CaptureImage, Lead
from tests.helpers import auth, create_event, otp_login


async def _owner(client):
    token = (await otp_login(client, "owner@example.com"))["access_token"]
    headers = auth(token)
    event = (await create_event(client, token))["id"]
    me = (await client.get("/v1/me", headers=headers)).json()["id"]
    return headers, event, me


async def _presign(client, headers) -> str:
    r = await client.post("/v1/uploads", json={"content_type": "image/jpeg"}, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()["object_key"]


async def _photo_lead(client, headers, event, *, key=None, **fields) -> tuple[str, dict]:
    key = key or await _presign(client, headers)
    client_uuid = str(uuid.uuid4())
    r = await client.post(
        f"/v1/events/{event}/leads",
        json={
            "client_uuid": client_uuid,
            "captured_at": "2026-05-04T10:00:00-07:00",
            "source_type": "photo",
            "image_object_key": key,
            **fields,
        },
        headers={**headers, "Idempotency-Key": client_uuid},
    )
    assert r.status_code in {200, 201}, r.text
    return key, r.json()


async def _set(key: str, **values) -> None:
    async with SessionLocal() as db:
        await db.execute(
            update(CaptureImage).where(CaptureImage.object_key == key).values(**values)
        )
        await db.commit()


async def _summary():
    async with SessionLocal() as db:
        return await storage_usage.summary(db)


async def _rows() -> dict[str, CaptureImage]:
    async with SessionLocal() as db:
        return {r.object_key: r for r in (await db.execute(select(CaptureImage))).scalars().all()}


# --- classification ------------------------------------------------------------------------ #


async def test_every_registry_state_lands_in_exactly_one_company_bucket(client):
    """Six registry states, one live object each. The three company buckets must partition the
    live rows: no object counted twice, none dropped, and a finished deletion counted nowhere."""
    headers, event, me = await _owner(client)
    attached, _ = await _photo_lead(client, headers, event, email="a@x.com")
    duplicate = await _presign(client, headers)
    async with SessionLocal() as db, db.begin():
        db.add(
            Lead(
                event_id=uuid.UUID(event),
                captured_by=uuid.UUID(me),
                client_uuid=uuid.uuid4(),
                captured_at=datetime(2026, 5, 4, 11, tzinfo=UTC),
                source_type="photo",
                dedup_state="duplicate",
                image_object_key=duplicate,
            )
        )
    abandoned = await _presign(client, headers)  # presigned, unreferenced, inside its window
    due = await _presign(client, headers)
    await _set(due, delete_after=now() - timedelta(seconds=1))
    claimed = await _presign(client, headers)
    await _set(claimed, deletion_started_at=now(), delete_after=now() + timedelta(minutes=5))
    gone = await _presign(client, headers)
    await _set(gone, deleted_at=now(), delete_after=None)

    usage = await _summary()
    live = {attached, duplicate, abandoned, due, claimed}
    counted = (
        usage.company_photos.objects + usage.abandoned.objects + usage.pending_deletion.objects
    )
    assert counted == len(live), (
        f"{len(live)} live registry rows but {counted} counted "
        f"(photos={usage.company_photos.objects} abandoned={usage.abandoned.objects} "
        f"pending={usage.pending_deletion.objects})"
    )
    assert usage.company_photos.objects == 2  # attached + the duplicate record's photo
    assert usage.abandoned.objects == 1
    assert usage.pending_deletion.objects == 2  # due and already claimed
    assert usage.unmeasured == 5 and usage.measured_at is None
    assert usage.missing == 0 and usage.shared_keys == 0
    per_event = usage.events[0]
    assert per_event.attached.objects == 1 and per_event.duplicates.objects == 1
    assert per_event.pending_deletion.objects == 0 and per_event.shared == 0


async def test_a_key_shared_by_a_primary_and_its_duplicate_in_one_event_counts_once(client):
    """Two leads in one event referencing one object: one object company-wide, one attached
    photo for the event (not two), and the event flags it as shared."""
    headers, event, me = await _owner(client)
    key, primary = await _photo_lead(client, headers, event, email="dup@x.com")
    _, second = await _photo_lead(client, headers, event, key=key, email="dup@x.com")
    async with SessionLocal() as db:
        states = sorted(
            (await db.execute(select(Lead.dedup_state).where(Lead.image_object_key == key)))
            .scalars()
            .all()
        )
    assert states == ["duplicate", "primary"], states  # the API really does share the key
    await _set(key, byte_size=1024, size_checked_at=now())

    usage = await _summary()
    assert usage.company_photos.objects == 1 and usage.company_photos.known_bytes == 1024
    assert usage.shared_keys == 1
    eu = usage.events[0]
    assert eu.attached.objects == 1 and eu.attached.known_bytes == 1024
    assert eu.duplicates.objects == 0  # the duplicate record adds no object of its own
    assert eu.shared == 1
    assert primary["id"] != second["id"]


async def test_one_key_shared_by_three_events_counts_once_and_is_flagged_in_each(client):
    headers, event, me = await _owner(client)
    token = (await otp_login(client, "owner@example.com"))["access_token"]
    others = [(await create_event(client, token, name=n))["id"] for n in ("Second", "Third")]
    key, _ = await _photo_lead(client, headers, event, email="a@x.com")
    async with SessionLocal() as db, db.begin():
        for other in others:
            db.add(
                Lead(
                    event_id=uuid.UUID(other),
                    captured_by=uuid.UUID(me),
                    client_uuid=uuid.uuid4(),
                    captured_at=datetime(2026, 5, 4, 12, tzinfo=UTC),
                    source_type="photo",
                    dedup_state="duplicate",
                    image_object_key=key,
                )
            )
    await _set(key, byte_size=2048, size_checked_at=now())

    usage = await _summary()
    assert usage.company_photos.objects == 1 and usage.company_photos.known_bytes == 2048
    assert usage.shared_keys == 1  # one shared key, not one per extra reference
    by_name = {eu.event.name: eu for eu in usage.events}
    assert {n: by_name[n].shared for n in ("RSAC 2026", "Second", "Third")} == {
        "RSAC 2026": 1,
        "Second": 1,
        "Third": 1,
    }
    assert sum(eu.attached.objects + eu.duplicates.objects for eu in usage.events) == 3


async def _delete_one_of_two_leads_sharing_a_photo(client, headers, event, *, aged: bool):
    key, first = await _photo_lead(client, headers, event, email="dup@x.com")
    await _photo_lead(client, headers, event, key=key, email="dup@x.com")
    if aged:
        # A lead deleted days after capture: the signed PUT window has long since closed, so
        # the fence lands in the past instead of the future.
        await _set(key, upload_expires_at=now() - timedelta(days=3))
    assert (await client.delete(f"/v1/leads/{first['id']}", headers=headers)).status_code == 204
    async with SessionLocal() as db:
        survivors = (
            await db.execute(
                select(func.count()).select_from(Lead).where(Lead.image_object_key == key)
            )
        ).scalar_one()
    assert survivors == 1  # the object is still referenced
    return key


async def test_a_shared_photo_stays_attached_when_a_recent_lead_that_shares_it_is_deleted(client):
    """Deleting one of two leads that share a photo fences the object, but the fence is in the
    future while the signed PUT window is open, so the page still reports it as attached."""
    headers, event, me = await _owner(client)
    await _delete_one_of_two_leads_sharing_a_photo(client, headers, event, aged=False)
    usage = await _summary()
    assert usage.company_photos.objects == 1 and usage.pending_deletion.objects == 0
    async with SessionLocal() as db, db.begin():
        assert await claim_images(db) == []  # the cleanup worker will not delete it


async def test_a_referenced_photo_is_never_reported_pending_deletion(client):
    headers, event, me = await _owner(client)
    await _delete_one_of_two_leads_sharing_a_photo(client, headers, event, aged=True)
    usage = await _summary()
    assert usage.pending_deletion.objects == 0 and usage.company_photos.objects == 1


async def test_finished_deletions_and_zero_registry_rows_report_nothing_not_zero_bytes(client):
    usage = await _summary()
    assert usage.company_photos.objects == 0 and usage.events == []
    assert usage.measured_at is None and usage.unmeasured == 0
    assert usage.last_error is None and usage.last_error_at is None
    assert storage_usage.bucket_bytes(usage.company_photos) == "—"
    assert storage_usage.bucket_bytes(usage.abandoned) == "—"


async def test_a_measured_object_that_is_later_deleted_leaves_every_total(client):
    headers, event, me = await _owner(client)
    key, lead = await _photo_lead(client, headers, event, email="a@x.com")
    await _set(key, byte_size=5000, size_checked_at=now())
    assert (await _summary()).company_photos.known_bytes == 5000
    assert (await client.delete(f"/v1/leads/{lead['id']}", headers=headers)).status_code == 204
    await _set(key, deleted_at=now(), delete_after=None)
    usage = await _summary()
    assert usage.company_photos.objects == 0 and usage.abandoned.objects == 0
    assert usage.pending_deletion.objects == 0 and usage.unmeasured == 0
    assert usage.measured_at is None  # nothing live is measured any more


# --- unknown vs zero vs stale -------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, "Unknown"),
        (0, "0 B"),
        (1, "1 B"),
        (1023, "1023 B"),
        (1024, "1.0 KB"),
        (1536, "1.5 KB"),
        (1024**2, "1.0 MB"),
        (1024**3, "1.0 GB"),
        (1024**4, "1.0 TB"),
        (1024**5, "1024.0 TB"),
    ],
)
def test_human_bytes_boundaries(value, expected):
    assert storage_usage.human_bytes(value) == expected


def test_bucket_bytes_never_shows_a_partial_total_as_the_total():
    empty = storage_usage.Bucket()
    assert storage_usage.bucket_bytes(empty) == "—"
    all_unknown = storage_usage.Bucket()
    all_unknown.add(None)
    all_unknown.add(None)
    assert storage_usage.bucket_bytes(all_unknown) == "Unknown"
    mixed = storage_usage.Bucket()
    mixed.add(1024 * 1024)
    mixed.add(None)
    assert storage_usage.bucket_bytes(mixed) == "1.0 MB + 1 unmeasured"
    measured_zero = storage_usage.Bucket()
    measured_zero.add(0)
    assert storage_usage.bucket_bytes(measured_zero) == "0 B"  # measured zero is not Unknown
    assert measured_zero.unknown == 0 and all_unknown.known_bytes == 0


async def test_a_failure_after_a_measurement_keeps_the_size_time_and_flags_only_the_failure(
    client,
):
    headers, event, me = await _owner(client)
    key, _ = await _photo_lead(client, headers, event, email="a@x.com")
    async with SessionLocal() as db, db.begin():
        await storage_usage.record_measurement(db, key, size=4096, error=None)
    first = (await _rows())[key].size_checked_at
    for attempt in range(3):
        async with SessionLocal() as db, db.begin():
            await storage_usage.record_measurement(
                db, key, size=None, error=f"ClientError ({attempt})"
            )
    row = (await _rows())[key]
    assert row.byte_size == 4096 and row.size_checked_at == first  # stale, never reset to zero
    usage = await _summary()
    assert usage.last_error == "ClientError (2)"  # the newest failure wins
    assert usage.unmeasured == 0 and usage.missing == 0
    assert usage.company_photos.known_bytes == 4096
    # A later success clears the failure without leaving a stale error on the page.
    async with SessionLocal() as db, db.begin():
        await storage_usage.record_measurement(db, key, size=8192, error=None)
    usage = await _summary()
    assert usage.last_error is None and usage.last_error_at is None
    assert usage.company_photos.known_bytes == 8192


async def test_record_measurement_ignores_a_key_the_registry_does_not_know(client):
    """A row deleted between the batch read and the write must not create one or raise."""
    async with SessionLocal() as db, db.begin():
        await storage_usage.record_measurement(db, "no/such/key", size=17, error=None)
        await storage_usage.record_measurement(db, "no/such/key", size=None, error="ClientError")
    async with SessionLocal() as db:
        assert (
            await db.execute(select(func.count()).select_from(CaptureImage))
        ).scalar_one() == 0


async def test_a_long_provider_error_is_truncated_before_it_reaches_the_column(client):
    """`last_error` is VARCHAR(200); an over-long reason must be cut, not raise a DataError."""
    headers, event, me = await _owner(client)
    key, _ = await _photo_lead(client, headers, event, email="a@x.com")
    async with SessionLocal() as db, db.begin():
        await storage_usage.record_measurement(db, key, size=None, error="E" * 5000)
    assert len((await _rows())[key].last_error) == storage_usage.ERROR_MAX


# --- sanitize_error ------------------------------------------------------------------------ #


class _OddResponse(Exception):
    """A provider error whose `response` is not the shape botocore documents."""

    def __init__(self, response):
        super().__init__("boom")
        self.response = response


class _Exploding(Exception):
    def __str__(self):  # pragma: no cover - only the formatting path would call this
        raise RuntimeError("PRIVATE never format me")


def test_sanitize_error_reports_a_class_name_and_code_and_nothing_else():
    from botocore.exceptions import ClientError

    exc = ClientError(
        {"Error": {"Code": "AccessDenied", "Message": "https://minio:9000 key AKIAsecret"}},
        "HeadObject",
    )
    assert storage_usage.sanitize_error(exc) == "ClientError (AccessDenied)"
    assert storage_usage.sanitize_error(TimeoutError("connect to 10.0.0.4:9000")) == "TimeoutError"
    assert storage_usage.sanitize_error(_Exploding()) == "_Exploding"
    long_code = _OddResponse({"Error": {"Code": "C" * 5000}})
    assert len(storage_usage.sanitize_error(long_code)) == storage_usage.ERROR_MAX
    assert storage_usage.sanitize_error(_OddResponse({})) == "_OddResponse"
    assert storage_usage.sanitize_error(_OddResponse("not a dict")) == "_OddResponse"


@pytest.mark.parametrize(
    "response",
    [
        pytest.param({"Error": "AccessDenied"}, id="error-is-a-string"),
        pytest.param({"Error": None}, id="error-is-null"),
        pytest.param({"Error": ["AccessDenied"]}, id="error-is-a-list"),
    ],
)
def test_sanitize_error_survives_a_response_whose_error_member_is_not_a_mapping(response):
    """The sanitizer runs inside the cron's `except` block, so anything it raises escapes the
    handler and kills the sweep. It must degrade to the class name for any response shape."""
    assert storage_usage.sanitize_error(_OddResponse(response)) == "_OddResponse"


# --- the worker sweep ---------------------------------------------------------------------- #


async def test_the_sweep_records_a_failure_and_keeps_going_for_every_failure_shape(
    client, monkeypatch
):
    """One bad object must not cost the rest of the batch its measurement, and the cron must
    return rather than raise no matter what the storage client throws."""
    from botocore.exceptions import ClientError

    from app.worker import sweep_storage_measurements

    headers, event, me = await _owner(client)
    keys = [
        (await _photo_lead(client, headers, event, email=f"p{i}@x.com"))[0] for i in range(5)
    ]
    order = {key: i for i, key in enumerate(sorted(keys))}
    failures = {
        0: ClientError({"Error": {"Code": "SlowDown"}}, "HeadObject"),
        1: _OddResponse({"Error": "AccessDenied"}),
        2: TimeoutError("connect timeout"),
        3: _OddResponse({"Error": None}),
    }

    def head(key):
        exc = failures.get(order[key])
        if exc is not None:
            raise exc
        return 4242

    monkeypatch.setattr(storage, "object_size", head)
    measured = await sweep_storage_measurements({})

    rows = await _rows()
    assert measured == 1, f"one object answered; the sweep reported {measured}"
    good = sorted(keys)[4]
    assert rows[good].byte_size == 4242 and rows[good].size_checked_at is not None
    for index in failures:
        row = rows[sorted(keys)[index]]
        assert row.last_error and row.error_at is not None, f"no failure recorded for {index}"
        assert row.size_checked_at is None and row.byte_size is None  # still unmeasured
        assert "PRIVATE" not in row.last_error and "timeout" not in row.last_error


async def test_the_sweep_holds_no_registry_row_lock_while_it_talks_to_storage(client, monkeypatch):
    """`claim_images` documents the rule for deletion; measurement must obey it too, or one
    slow HEAD blocks every ingest that wants to attach or release a photo."""
    from app.worker import sweep_storage_measurements

    headers, event, me = await _owner(client)
    for i in range(3):
        await _photo_lead(client, headers, event, email=f"p{i}@x.com")
    loop = asyncio.get_running_loop()
    probes: list[str] = []

    async def _probe() -> str:
        async with SessionLocal() as db, db.begin():
            try:
                await db.execute(
                    text("SELECT object_key FROM capture_image FOR UPDATE NOWAIT")
                )
            except Exception as exc:  # noqa: BLE001 — the class name is the evidence
                return type(exc).__name__
        return "unlocked"

    def head(key):
        probes.append(asyncio.run_coroutine_threadsafe(_probe(), loop).result(timeout=15))
        return 1

    monkeypatch.setattr(storage, "object_size", head)
    assert await sweep_storage_measurements({}) == 3
    assert probes == ["unlocked", "unlocked", "unlocked"], probes


async def test_the_batch_is_bounded_by_the_documented_size(client, monkeypatch):
    """One run measures MEASURE_BATCH objects and no more, whatever the backlog; the next run
    picks up where it stopped and then stops calling storage entirely."""
    from app.worker import sweep_storage_measurements

    backlog = storage_usage.MEASURE_BATCH + 10
    async with SessionLocal() as db, db.begin():
        db.add_all(
            CaptureImage(object_key=f"backlog/{i:03d}.jpg", upload_expires_at=now())
            for i in range(backlog)
        )
    calls: list[str] = []
    monkeypatch.setattr(storage, "object_size", lambda key: calls.append(key) or 9)
    assert await sweep_storage_measurements({}) == storage_usage.MEASURE_BATCH
    assert len(calls) == storage_usage.MEASURE_BATCH
    assert len(set(calls)) == len(calls)  # no object measured twice in one run
    async with SessionLocal() as db:
        remaining = await storage_usage.keys_to_measure(db, limit=backlog)
    assert len(remaining) == 10 and not set(remaining) & set(calls)
    calls.clear()
    assert await sweep_storage_measurements({}) == 10
    assert await sweep_storage_measurements({}) == 0 and len(calls) == 10


def test_the_measurement_cron_is_registered_every_ten_minutes():
    from app.worker import WorkerSettings, sweep_storage_measurements

    jobs = {job.coroutine.__name__: job for job in WorkerSettings.cron_jobs}
    assert "sweep_storage_measurements" in jobs, sorted(jobs)
    minutes = sorted(jobs["sweep_storage_measurements"].minute)
    gaps = {b - a for a, b in zip(minutes, minutes[1:], strict=False)}
    assert len(minutes) == 6 and gaps == {10}, minutes
    assert storage_usage.MEASURE_BATCH == 50
    assert storage_usage.REMEASURE_AFTER == timedelta(days=7)
    assert sweep_storage_measurements.__doc__


async def test_stale_measurements_are_refreshed_and_fresh_ones_are_left_alone(client):
    headers, event, me = await _owner(client)
    keys = [
        (await _photo_lead(client, headers, event, email=f"p{i}@x.com"))[0] for i in range(3)
    ]
    stamp = now()
    await _set(keys[0], byte_size=1, size_checked_at=stamp)
    await _set(keys[1], byte_size=1, size_checked_at=stamp - timedelta(days=6, hours=23))
    await _set(keys[2], byte_size=1, size_checked_at=stamp - timedelta(days=7, seconds=30))
    async with SessionLocal() as db:
        assert await storage_usage.keys_to_measure(db) == [keys[2]]
        assert await storage_usage.keys_to_measure(db, remeasure_after=timedelta(days=6)) == [
            keys[2],
            keys[1],
        ]
        assert await storage_usage.keys_to_measure(db, limit=0) == []


# --- legacy backfill ----------------------------------------------------------------------- #


async def _make_legacy(client, headers, event, count: int, *, shared: bool = False) -> list[str]:
    """Point `count` leads at keys the registry has never seen, the way pre-registry rows look."""
    keys = []
    for i in range(count):
        key, lead = await _photo_lead(client, headers, event, email=f"legacy{i}@x.com")
        legacy = "legacy/one.jpg" if shared else f"legacy/{i}.jpg"
        async with SessionLocal() as db:
            await db.execute(
                update(Lead).where(Lead.id == uuid.UUID(lead["id"])).values(image_object_key=legacy)
            )
            await db.execute(
                CaptureImage.__table__.delete().where(CaptureImage.object_key == key)
            )
            await db.commit()
        keys.append(legacy)
    return keys


async def test_legacy_registration_is_bounded_idempotent_and_deduplicates_repeated_keys(client):
    headers, event, me = await _owner(client)
    await _make_legacy(client, headers, event, 5)
    async with SessionLocal() as db, db.begin():
        assert await storage_usage.register_legacy_attachments(db, limit=2) == 2
    async with SessionLocal() as db, db.begin():
        assert await storage_usage.register_legacy_attachments(db, limit=2) == 2
    async with SessionLocal() as db, db.begin():
        assert await storage_usage.register_legacy_attachments(db, limit=2) == 1
    async with SessionLocal() as db, db.begin():
        assert await storage_usage.register_legacy_attachments(db, limit=2) == 0
    rows = await _rows()
    assert len(rows) == 5
    assert all(r.delete_after is None and r.byte_size is None for r in rows.values())
    # Registered rows are never candidates for the cleanup sweep, whatever their upload window.
    async with SessionLocal() as db, db.begin():
        assert await claim_images(db) == []


async def test_three_leads_sharing_one_legacy_key_register_it_once(client):
    headers, event, me = await _owner(client)
    await _make_legacy(client, headers, event, 3, shared=True)
    async with SessionLocal() as db, db.begin():
        registered = await storage_usage.register_legacy_attachments(db)
    assert registered == 1, "the backfill must not try to insert one key three times"
    rows = await _rows()
    assert list(rows) == ["legacy/one.jpg"]
    usage = await _summary()
    assert usage.company_photos.objects == 1 and usage.shared_keys == 1


async def test_the_sweep_registers_and_then_measures_a_legacy_attachment(client, monkeypatch):
    from app.worker import sweep_storage_measurements

    headers, event, me = await _owner(client)
    (legacy,) = await _make_legacy(client, headers, event, 1)
    monkeypatch.setattr(storage, "object_size", lambda key: 321 if key == legacy else 0)
    assert await sweep_storage_measurements({}) == 1
    row = (await _rows())[legacy]
    assert row.byte_size == 321 and row.last_error is None
    usage = await _summary()
    assert usage.company_photos.known_bytes == 321 and usage.unmeasured == 0
    assert storage_usage.bucket_bytes(usage.company_photos) == "321 B"


# --- proposed contracts (not failures; the current behavior is pinned in the report) -------- #


async def test_a_key_measured_before_its_upload_landed_is_rechecked_soon(client):
    headers, event, me = await _owner(client)
    key, _ = await _photo_lead(client, headers, event, email="a@x.com")
    async with SessionLocal() as db, db.begin():
        await storage_usage.record_measurement(db, key, size=None, error=None)
    assert (await _summary()).missing == 1
    async with SessionLocal() as db:
        assert await storage_usage.keys_to_measure(db) == [key]


async def test_an_abandoned_upload_that_never_arrived_is_not_reported_missing(client, monkeypatch):
    from app.worker import sweep_storage_measurements

    headers, event, me = await _owner(client)
    await _presign(client, headers)
    monkeypatch.setattr(storage, "object_size", lambda key: None)
    await sweep_storage_measurements({})
    usage = await _summary()
    assert usage.abandoned.objects == 1
    assert usage.missing == 0
