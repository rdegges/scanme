"""Confirmed archived-event photo cleanup (spec STORE-2, scenarios 16–18): the exact previewed
set, every changed-target refusal, the fences against reattachment and late extraction, the
worker completing from durable records, and honest status through failures."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, update

from app.core import photo_cleanup as cleanup
from app.core import storage
from app.database import SessionLocal
from app.deps import CurrentUser
from app.models import AdminActivity, CaptureImage, ExtractionJob, Lead, PhotoCleanup
from tests.helpers import auth, create_event, otp_login


async def _setup(client, archived=True):
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    o = auth(tok)
    ev = (await create_event(client, tok))["id"]
    me = (await client.get("/v1/me", headers=o)).json()["id"]
    if archived:
        r = await client.patch(f"/v1/events/{ev}", json={"status": "archived"}, headers=o)
        assert r.status_code == 200, r.text
    return o, ev, me


async def _photo_lead(client, o, ev, **fields):
    r = await client.post("/v1/uploads", json={"content_type": "image/jpeg"}, headers=o)
    key = r.json()["object_key"]
    client_uuid = str(uuid.uuid4())
    r = await client.post(
        f"/v1/events/{ev}/leads",
        json={
            "client_uuid": client_uuid,
            "captured_at": "2026-05-04T10:00:00-07:00",
            "source_type": "photo",
            "image_object_key": key,
            "email": fields.pop("email", f"{uuid.uuid4().hex[:8]}@x.com"),
            "last_name": "L",
            "company": "C",
            **fields,
        },
        headers={**o, "Idempotency-Key": client_uuid},
    )
    assert r.status_code == 201, r.text
    return key, r.json()


async def _finish(lead_id, *, review=False, job_state="done"):
    """Make a photo lead eligible: review clear and its extraction job done."""
    async with SessionLocal() as db:
        await db.execute(
            update(Lead).where(Lead.id == uuid.UUID(lead_id)).values(needs_review=review)
        )
        await db.execute(
            update(ExtractionJob)
            .where(ExtractionJob.lead_id == uuid.UUID(lead_id))
            .values(state=job_state)
        )
        await db.commit()


async def _event(ev):
    from app.models import Event

    async with SessionLocal() as db:
        return (await db.execute(select(Event).where(Event.id == uuid.UUID(ev)))).scalar_one()


def _actor(me):
    return CurrentUser(id=uuid.UUID(me), role="owner")


async def test_eligibility_predicate_and_skip_reasons(client):
    o, ev, me = await _setup(client)
    tok2 = (await otp_login(client, "owner@example.com"))["access_token"]
    other = (await create_event(client, tok2, name="Other"))["id"]
    ok_key, ok = await _photo_lead(client, o, ev)
    await _finish(ok["id"])
    review_key, flagged = await _photo_lead(client, o, ev)
    await _finish(flagged["id"], review=True)
    pending_key, pending = await _photo_lead(client, o, ev)
    await _finish(pending["id"], job_state="queued")
    shared_key, shared = await _photo_lead(client, o, ev)
    await _finish(shared["id"])
    async with SessionLocal() as db, db.begin():
        db.add(
            Lead(
                event_id=uuid.UUID(other),
                captured_by=uuid.UUID(me),
                client_uuid=uuid.uuid4(),
                captured_at=datetime(2026, 5, 4, 12, tzinfo=UTC),
                source_type="photo",
                dedup_state="duplicate",
                image_object_key=shared_key,
            )
        )
    scheduled_key, scheduled = await _photo_lead(client, o, ev)
    await _finish(scheduled["id"])
    async with SessionLocal() as db:
        await db.execute(
            update(CaptureImage)
            .where(CaptureImage.object_key == scheduled_key)
            .values(deletion_started_at=datetime.now(UTC))
        )
        await db.commit()
    event = await _event(ev)
    async with SessionLocal() as db:
        found = await cleanup.eligible(db, event, datetime.now(UTC))
    assert found.keys == [ok_key]
    assert found.skipped == {
        "needs_review": 1,
        "extraction_pending": 1,
        "shared_outside_event": 1,
        "shared_with_ineligible": 0,
        "after_cutoff": 0,
        "already_scheduled": 1,
    }
    # The cutoff is a server time: a lead recorded after it is outside the selection.
    async with SessionLocal() as db:
        earlier = await cleanup.eligible(db, event, datetime.now(UTC) - timedelta(hours=1))
    assert earlier.keys == [] and earlier.skipped["after_cutoff"] >= 1
    assert found.unknown == 1 and found.known_bytes == 0  # never measured: unknown, not zero


async def test_preview_requires_an_archived_event_and_records_no_attendee_data(client):
    o, ev, me = await _setup(client, archived=False)
    key, lead = await _photo_lead(client, o, ev, email="ada@example.com")
    await _finish(lead["id"])
    event = await _event(ev)
    async with SessionLocal() as db, db.begin():
        with pytest.raises(cleanup.CleanupError) as exc:
            await cleanup.preview(db, actor=_actor(me), request_id="t", event=event)
        assert exc.value.status_code == 422
    r = await client.patch(f"/v1/events/{ev}", json={"status": "archived"}, headers=o)
    assert r.status_code == 200
    event = await _event(ev)
    async with SessionLocal() as db, db.begin():
        op, found = await cleanup.preview(db, actor=_actor(me), request_id="t", event=event)
        assert op is not None and found.keys == [key]
        assert op.state == "previewed" and op.eligible_count == 1
        assert op.expires_at - op.cutoff == timedelta(minutes=10)
        assert op.event_revision == event.configuration_revision
        assert len(op.digest) == 64 and op.digest == found.digest
    async with SessionLocal() as db:
        row = (await db.execute(select(PhotoCleanup))).scalar_one()
        blob = str(row.__dict__)
        assert "ada@example.com" not in blob and key not in blob
        act = (
            await db.execute(
                select(AdminActivity).where(AdminActivity.action == "photo_cleanup.previewed")
            )
        ).scalar_one()
        assert act.counts == {"eligible": 1, "skipped": 0}


async def test_an_empty_eligible_set_records_nothing(client):
    o, ev, me = await _setup(client)
    key, lead = await _photo_lead(client, o, ev)  # extraction still queued: not eligible
    event = await _event(ev)
    async with SessionLocal() as db, db.begin():
        op, found = await cleanup.preview(db, actor=_actor(me), request_id="t", event=event)
        assert op is None and found.keys == []
        assert found.skipped["extraction_pending"] == 1
    async with SessionLocal() as db:
        assert (await db.execute(select(PhotoCleanup))).first() is None
        previews = (
            await db.execute(
                select(AdminActivity).where(AdminActivity.action == "photo_cleanup.previewed")
            )
        ).first()
        assert previews is None  # nothing to record for an empty set


async def test_confirmation_detaches_the_exact_set_and_fences_the_objects(client):
    o, ev, me = await _setup(client)
    key, lead = await _photo_lead(client, o, ev)
    await _finish(lead["id"])
    before = (await client.get(f"/v1/leads/{lead['id']}", headers=o)).json()
    assert before["has_capture_image"] is True
    event = await _event(ev)
    async with SessionLocal() as db, db.begin():
        op, _ = await cleanup.preview(db, actor=_actor(me), request_id="t", event=event)
        op_id = op.id
    async with SessionLocal() as db, db.begin():
        op = await cleanup.confirm(
            db, actor=_actor(me), request_id="t", op_id=op_id, typed_name=event.name
        )
        assert op.state == "pending" and op.detached_count == 1 and op.pending_count == 1
    after = (await client.get(f"/v1/leads/{lead['id']}", headers=o)).json()
    assert after["has_capture_image"] is False
    assert after["updated_at"] > before["updated_at"]  # a material change moved updated_at
    assert after["email"] == before["email"] and after["needs_review"] is False
    async with SessionLocal() as db:
        image = (
            await db.execute(select(CaptureImage).where(CaptureImage.object_key == key))
        ).scalar_one()
        assert image.cleanup_id == op_id and image.detached_at is not None
        assert image.delete_after >= image.upload_expires_at + timedelta(minutes=5)
        act = (
            await db.execute(
                select(AdminActivity).where(AdminActivity.action == "photo_cleanup.confirmed")
            )
        ).scalar_one()
        assert act.counts == {"detached": 1, "leads": 1, "scheduled": 1}
    # Fence: the object can never be attached again, however the request arrives.
    client_uuid = str(uuid.uuid4())
    r = await client.post(
        f"/v1/events/{ev}/leads",
        json={
            "client_uuid": client_uuid,
            "captured_at": "2026-05-04T10:00:00-07:00",
            "source_type": "photo",
            "image_object_key": key,
            "email": "late@example.com",
        },
        headers={**o, "Idempotency-Key": client_uuid},
    )
    assert r.status_code == 422 and "capture_image_expired" in r.text
    # Confirming again is a no-op.
    async with SessionLocal() as db, db.begin():
        again = await cleanup.confirm(
            db, actor=_actor(me), request_id="t", op_id=op_id, typed_name=event.name
        )
        assert again.state == "pending" and again.detached_count == 1
    # The photo download reports no original now.
    assert (await client.get(f"/v1/leads/{lead['id']}/image", headers=o)).status_code == 404


async def test_every_changed_target_needs_a_new_preview(client):
    o, ev, me = await _setup(client)
    key, lead = await _photo_lead(client, o, ev)
    await _finish(lead["id"])
    event = await _event(ev)

    async def fresh_preview():
        async with SessionLocal() as db, db.begin():
            op, _ = await cleanup.preview(
                db, actor=_actor(me), request_id="t", event=await _event(ev)
            )
            return op.id

    async def confirm(op_id, name=None):
        async with SessionLocal() as db, db.begin():
            return await cleanup.confirm(
                db, actor=_actor(me), request_id="t", op_id=op_id, typed_name=name or event.name
            )

    # Wrong name.
    op_id = await fresh_preview()
    with pytest.raises(cleanup.CleanupError) as exc:
        await confirm(op_id, name="Wrong")
    assert exc.value.status_code == 422
    # Event revision moved (a colleague edited the setup).
    r = await client.patch(f"/v1/events/{ev}", json={"location": "Hall 7"}, headers=o)
    assert r.status_code == 200
    with pytest.raises(cleanup.CleanupChanged):
        await confirm(op_id)
    # Eligible set changed: the lead got flagged for review again.
    op_id = await fresh_preview()
    await _finish(lead["id"], review=True)
    with pytest.raises(cleanup.CleanupChanged):
        await confirm(op_id)
    await _finish(lead["id"])
    # Event restored since the preview.
    op_id = await fresh_preview()
    r = await client.patch(f"/v1/events/{ev}", json={"status": "active"}, headers=o)
    assert r.status_code == 200
    with pytest.raises(cleanup.CleanupChanged):
        await confirm(op_id)
    r = await client.patch(f"/v1/events/{ev}", json={"status": "archived"}, headers=o)
    # Expired preview.
    op_id = await fresh_preview()
    async with SessionLocal() as db:
        await db.execute(
            update(PhotoCleanup)
            .where(PhotoCleanup.id == op_id)
            .values(expires_at=datetime.now(UTC) - timedelta(seconds=1))
        )
        await db.commit()
    with pytest.raises(cleanup.CleanupError) as exc:
        await confirm(op_id)
    assert exc.value.status_code == 409 and "expired" in exc.value.detail
    # A late upload after the preview is never swept in: the digest still matches, the new
    # photo stays attached, and only the previewed one goes.
    op_id = await fresh_preview()
    late_key, late = await _photo_lead(client, o, ev)
    await _finish(late["id"])
    op = await confirm(op_id)
    assert op.detached_count == 1
    assert (await client.get(f"/v1/leads/{late['id']}", headers=o)).json()["has_capture_image"]
    async with SessionLocal() as db:
        assert (
            await db.execute(
                select(CaptureImage.cleanup_id).where(CaptureImage.object_key == late_key)
            )
        ).scalar_one() is None
    # Nothing was detached by any refused attempt.
    kept = (await client.get(f"/v1/leads/{lead['id']}", headers=o)).json()
    assert kept["has_capture_image"] is False  # only by the one confirmed operation


async def test_worker_completes_from_durable_records_and_shows_failures(client, monkeypatch):
    from app.worker import sweep_capture_images

    o, ev, me = await _setup(client)
    key, lead = await _photo_lead(client, o, ev)
    await _finish(lead["id"])
    key2, lead2 = await _photo_lead(client, o, ev)
    await _finish(lead2["id"])
    event = await _event(ev)
    async with SessionLocal() as db, db.begin():
        op, _ = await cleanup.preview(db, actor=_actor(me), request_id="t", event=event)
        op_id = op.id
    async with SessionLocal() as db, db.begin():
        await cleanup.confirm(
            db, actor=_actor(me), request_id="t", op_id=op_id, typed_name=event.name
        )
    # The fence window has not passed: the sweep claims nothing yet.
    monkeypatch.setattr(storage, "delete_object", lambda k: None)
    assert await sweep_capture_images({}) == 0
    async with SessionLocal() as db:
        await db.execute(
            update(CaptureImage)
            .where(CaptureImage.cleanup_id == op_id)
            .values(delete_after=datetime.now(UTC) - timedelta(seconds=1))
        )
        await db.commit()
    # First object deletes, the second hits a provider outage: retrying, with the reason.
    calls = []

    def flaky(k):
        calls.append(k)
        if k == key2:
            raise RuntimeError("boom")

    monkeypatch.setattr(storage, "delete_object", flaky)
    assert await sweep_capture_images({}) == 1
    async with SessionLocal() as db:
        op = (await db.execute(select(PhotoCleanup).where(PhotoCleanup.id == op_id))).scalar_one()
    assert op.state == "retrying" and op.deleted_count == 1 and op.pending_count == 1
    assert op.last_error == "RuntimeError" and op.error_at is not None
    # The claim retries after its window; once storage cooperates the operation completes.
    async with SessionLocal() as db:
        await db.execute(
            update(CaptureImage)
            .where(CaptureImage.object_key == key2)
            .values(delete_after=datetime.now(UTC) - timedelta(seconds=1))
        )
        await db.commit()
    monkeypatch.setattr(storage, "delete_object", lambda k: None)
    assert await sweep_capture_images({}) == 1
    async with SessionLocal() as db:
        op = (await db.execute(select(PhotoCleanup).where(PhotoCleanup.id == op_id))).scalar_one()
        done = (
            await db.execute(
                select(AdminActivity).where(AdminActivity.action == "photo_cleanup.completed")
            )
        ).scalar_one()
    assert op.state == "complete" and op.deleted_count == 2 and op.pending_count == 0
    assert op.completed_at is not None and op.last_error is None
    assert done.actor_id is None and done.counts == {"deleted": 2}


@pytest.mark.parametrize("provider", ["stub", ""])
async def test_a_late_extraction_never_touches_a_detached_photo(client, monkeypatch, provider):
    """With or without an AI provider configured: the fence runs before provider resolution, so
    a stray delivery for a detached photo fails as photo_detached instead of routing the lead
    back to review (the no-provider path would otherwise re-flag it)."""
    from app.config import settings
    from app.worker import extract_vision

    monkeypatch.setattr(settings, "extraction_provider", provider)
    o, ev, me = await _setup(client)
    key, lead = await _photo_lead(client, o, ev)
    await _finish(lead["id"])
    event = await _event(ev)
    async with SessionLocal() as db, db.begin():
        op, _ = await cleanup.preview(db, actor=_actor(me), request_id="t", event=event)
        op_id = op.id
    async with SessionLocal() as db, db.begin():
        await cleanup.confirm(
            db, actor=_actor(me), request_id="t", op_id=op_id, typed_name=event.name
        )
    # A stale queue delivery for the old job arrives after the cleanup.
    async with SessionLocal() as db:
        job = (
            await db.execute(
                select(ExtractionJob).where(ExtractionJob.lead_id == uuid.UUID(lead["id"]))
            )
        ).scalar_one()
        await db.execute(
            update(ExtractionJob).where(ExtractionJob.id == job.id).values(state="queued")
        )
        await db.commit()
        job_id = job.id
    fetched = []
    monkeypatch.setattr(storage, "get_object", lambda k, **kw: fetched.append(k) or b"x")
    state = await extract_vision({}, job_id=str(job_id), lead_id=lead["id"], object_key=key)
    assert state == "failed" and fetched == []  # nothing read, nothing written back
    after = (await client.get(f"/v1/leads/{lead['id']}", headers=o)).json()
    assert after["has_capture_image"] is False and after["needs_review"] is False
    async with SessionLocal() as db:
        job = (
            await db.execute(select(ExtractionJob).where(ExtractionJob.id == job_id))
        ).scalar_one()
    assert job.state == "failed" and job.error == "photo_detached"


async def test_legacy_photos_without_registry_rows_are_fenced_and_deleted(client, monkeypatch):
    """A photo attached before the registry existed has no capture_image row. Confirmation
    creates one so the object is fenced, scheduled, deleted, and counted; complete is claimed
    only after every selected object is gone."""
    from app.worker import sweep_capture_images

    o, ev, me = await _setup(client)
    key1, lead1 = await _photo_lead(client, o, ev)
    key2, lead2 = await _photo_lead(client, o, ev)
    await _finish(lead1["id"])
    await _finish(lead2["id"])
    async with SessionLocal() as db:
        await db.execute(CaptureImage.__table__.delete().where(CaptureImage.object_key == key2))
        await db.commit()
    event = await _event(ev)
    async with SessionLocal() as db, db.begin():
        op, found = await cleanup.preview(db, actor=_actor(me), request_id="t", event=event)
        assert sorted(found.keys) == sorted([key1, key2])
        op_id = op.id
    async with SessionLocal() as db, db.begin():
        op = await cleanup.confirm(
            db, actor=_actor(me), request_id="t", op_id=op_id, typed_name=event.name
        )
        assert op.detached_count == 2 and op.pending_count == 2
    client_uuid = str(uuid.uuid4())
    r = await client.post(
        f"/v1/events/{ev}/leads",
        json={
            "client_uuid": client_uuid,
            "captured_at": "2026-05-04T10:00:00-07:00",
            "source_type": "photo",
            "image_object_key": key2,
            "email": "late@example.com",
        },
        headers={**o, "Idempotency-Key": client_uuid},
    )
    assert r.status_code == 422, r.text  # the legacy key is fenced now
    deleted = []
    monkeypatch.setattr(storage, "delete_object", lambda k: deleted.append(k))
    async with SessionLocal() as db:
        await db.execute(
            update(CaptureImage)
            .where(CaptureImage.cleanup_id == op_id)
            .values(delete_after=datetime.now(UTC) - timedelta(seconds=1))
        )
        await db.commit()
    assert await sweep_capture_images({}) == 2
    assert sorted(deleted) == sorted([key1, key2])
    async with SessionLocal() as db:
        op = (await db.execute(select(PhotoCleanup).where(PhotoCleanup.id == op_id))).scalar_one()
    assert op.state == "complete" and op.deleted_count == 2


async def test_a_lead_reflagged_between_the_recheck_and_the_lock_is_a_conflict(client, monkeypatch):
    """The eligibility recheck runs again under the row locks, so a change that lands in the
    round trip between the first recheck and the locks still refuses the confirmation."""
    o, ev, me = await _setup(client)
    key, lead = await _photo_lead(client, o, ev)
    await _finish(lead["id"])
    event = await _event(ev)
    async with SessionLocal() as db, db.begin():
        op, _ = await cleanup.preview(db, actor=_actor(me), request_id="t", event=event)
        op_id = op.id
    original = cleanup.eligible
    calls = {"n": 0}

    async def flag_after_first_recheck(db, event, cutoff):
        result = await original(db, event, cutoff)
        calls["n"] += 1
        if calls["n"] == 1:
            async with SessionLocal() as other:
                await other.execute(
                    update(Lead).where(Lead.id == uuid.UUID(lead["id"])).values(needs_review=True)
                )
                await other.commit()
        return result

    monkeypatch.setattr(cleanup, "eligible", flag_after_first_recheck)
    async with SessionLocal() as db, db.begin():
        with pytest.raises(cleanup.CleanupChanged):
            await cleanup.confirm(
                db, actor=_actor(me), request_id="t", op_id=op_id, typed_name=event.name
            )
    after = (await client.get(f"/v1/leads/{lead['id']}", headers=o)).json()
    assert after["has_capture_image"] is True and after["needs_review"] is True


async def test_a_late_writeback_for_a_detached_photo_writes_nothing(client):
    """`_apply_result` checks under the lead lock that the lead still references the job's
    object; after a cleanup it fails the job as photo_detached and leaves the lead alone."""
    from app.core.extraction import ExtractionResult
    from app.worker import _apply_result

    o, ev, me = await _setup(client)
    key, lead = await _photo_lead(client, o, ev)
    await _finish(lead["id"])
    event = await _event(ev)
    async with SessionLocal() as db, db.begin():
        op, _ = await cleanup.preview(db, actor=_actor(me), request_id="t", event=event)
        op_id = op.id
    async with SessionLocal() as db, db.begin():
        await cleanup.confirm(
            db, actor=_actor(me), request_id="t", op_id=op_id, typed_name=event.name
        )
    async with SessionLocal() as db:
        job = (
            await db.execute(
                select(ExtractionJob).where(ExtractionJob.lead_id == uuid.UUID(lead["id"]))
            )
        ).scalar_one()
        job_id = job.id
    before = (await client.get(f"/v1/leads/{lead['id']}", headers=o)).json()
    result = ExtractionResult(first_name="Late", company="Writeback", overall_confidence=0.99)
    assert await _apply_result(job_id, uuid.UUID(lead["id"]), result) == "failed"
    after = (await client.get(f"/v1/leads/{lead['id']}", headers=o)).json()
    assert after["first_name"] == before["first_name"] and after["company"] == before["company"]
    assert after["updated_at"] == before["updated_at"]
    async with SessionLocal() as db:
        job = (
            await db.execute(select(ExtractionJob).where(ExtractionJob.id == job_id))
        ).scalar_one()
    assert job.state == "failed" and job.error == "photo_detached"
