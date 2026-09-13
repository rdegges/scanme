"""Every race between an archived-event photo preview and its confirmation, plus the durable
records the worker recovers from (spec STORE-2, acceptance scenarios 16-18).

The maker's `test_photo_cleanup.py` covers the sequential happy paths and the single-refusal
cases. This file attacks the windows between the steps: what a second admin, a late capture,
a re-queued job, a restart, or a concurrent confirmation can do while an operation is open,
and whether the counts an operator reads are true when the registry is incomplete.
"""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete, func, select, update

from app.core import photo_cleanup as cleanup
from app.core import storage
from app.database import SessionLocal
from app.deps import CurrentUser
from app.models import AdminActivity, CaptureImage, Event, ExtractionJob, Lead, PhotoCleanup
from tests.helpers import auth, create_event, otp_login

# --- shared setup (mirrors tests/test_photo_cleanup.py so the two files read alike) --------- #


async def _setup(client, archived=True):
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    o = auth(tok)
    ev = (await create_event(client, tok))["id"]
    me = (await client.get("/v1/me", headers=o)).json()["id"]
    if archived:
        r = await client.patch(f"/v1/events/{ev}", json={"status": "archived"}, headers=o)
        assert r.status_code == 200, r.text
    return o, ev, me


async def _photo_lead(client, o, ev, *, finished=True, **fields):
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
    lead = r.json()
    if finished:
        await _finish(lead["id"])
    return key, lead


async def _finish(lead_id, *, review=False, job_state="done"):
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


async def _event(ev) -> Event:
    async with SessionLocal() as db:
        return (await db.execute(select(Event).where(Event.id == uuid.UUID(ev)))).scalar_one()


def _actor(me):
    return CurrentUser(id=uuid.UUID(me), role="owner")


async def _preview(ev, me) -> uuid.UUID | None:
    async with SessionLocal() as db, db.begin():
        op, _ = await cleanup.preview(
            db, actor=_actor(me), request_id="t", event=await _event(ev)
        )
        return op.id if op else None


async def _confirm(op_id, me, name="RSAC 2026"):
    async with SessionLocal() as db, db.begin():
        return await cleanup.confirm(
            db, actor=_actor(me), request_id="t", op_id=op_id, typed_name=name
        )


async def _op(op_id) -> PhotoCleanup:
    async with SessionLocal() as db:
        return (
            await db.execute(select(PhotoCleanup).where(PhotoCleanup.id == op_id))
        ).scalar_one()


async def _due_now(op_id):
    """Bring the operation's scheduled deletions forward: the signed-PUT window has passed."""
    async with SessionLocal() as db:
        await db.execute(
            update(CaptureImage)
            .where(CaptureImage.cleanup_id == op_id, CaptureImage.deleted_at.is_(None))
            .values(delete_after=datetime.now(UTC) - timedelta(seconds=1))
        )
        await db.commit()


def _result():
    """A successful extraction result, shaped by the provider contract."""
    from app.core.extraction import ExtractionResult

    return ExtractionResult(
        email="raced@example.com",
        first_name="Raced",
        last_name="Result",
        company="Raced Co",
        overall_confidence=0.99,
        model_used="test-model",
    )


class _Provider:
    def extract(self, image_bytes):
        return _result()


# --- races between the preview and the confirmation ----------------------------------------- #



async def test_a_lead_deleted_between_preview_and_confirm_needs_a_new_preview(client):
    """Deleting the lead already schedules its photo through the individual-deletion path. The
    cleanup must not confirm against a set that no longer exists, and must not resurrect or
    double-schedule the object."""
    o, ev, me = await _setup(client)
    key, lead = await _photo_lead(client, o, ev)
    keep_key, keep = await _photo_lead(client, o, ev)
    op_id = await _preview(ev, me)
    assert (await client.delete(f"/v1/leads/{lead['id']}", headers=o)).status_code == 204
    with pytest.raises(cleanup.CleanupChanged):
        await _confirm(op_id, me)
    # Nothing was touched by the refused confirmation.
    assert (await client.get(f"/v1/leads/{keep['id']}", headers=o)).json()["has_capture_image"]
    async with SessionLocal() as db:
        rows = dict(
            (
                await db.execute(
                    select(CaptureImage.object_key, CaptureImage.cleanup_id).where(
                        CaptureImage.object_key.in_([key, keep_key])
                    )
                )
            ).all()
        )
    assert rows[key] is None and rows[keep_key] is None
    assert (await _op(op_id)).state == "previewed"
    # A fresh preview sees only what is left, and confirms.
    op2 = await _preview(ev, me)
    op2 = await _confirm(op2, me)
    assert op2.detached_count == 1


async def test_a_requeued_extraction_job_between_preview_and_confirm_is_refused(client):
    """Spec STORE-2: skip references with a job that can run again. A sweep re-enqueue between
    the two steps makes the photo retryable, so the confirmation must stop."""
    o, ev, me = await _setup(client)
    key, lead = await _photo_lead(client, o, ev)
    op_id = await _preview(ev, me)
    await _finish(lead["id"], job_state="queued")
    with pytest.raises(cleanup.CleanupChanged):
        await _confirm(op_id, me)
    assert (await client.get(f"/v1/leads/{lead['id']}", headers=o)).json()["has_capture_image"]
    # A second job in a non-final state also blocks, even when the first one is done.
    await _finish(lead["id"], job_state="done")
    async with SessionLocal() as db, db.begin():
        db.add(
            ExtractionJob(lead_id=uuid.UUID(lead["id"]), image_object_key=key, state="running")
        )
    op_id = await _preview(ev, me)
    assert op_id is None  # nothing eligible while any job can still run


async def test_two_admins_previewing_the_same_event_cannot_both_confirm(client):
    """Overlapping previews: the second holds a digest of a set the first already detached."""
    o, ev, me = await _setup(client)
    key, lead = await _photo_lead(client, o, ev)
    first = await _preview(ev, me)
    second = await _preview(ev, me)
    assert first != second
    op = await _confirm(first, me)
    assert op.detached_count == 1
    with pytest.raises(cleanup.CleanupChanged):
        await _confirm(second, me)
    assert (await _op(second)).state == "previewed"  # refused, not silently advanced
    async with SessionLocal() as db:
        image = (
            await db.execute(select(CaptureImage).where(CaptureImage.object_key == key))
        ).scalar_one()
        confirmations = (
            await db.execute(
                select(func.count())
                .select_from(AdminActivity)
                .where(AdminActivity.action == "photo_cleanup.confirmed")
            )
        ).scalar_one()
    assert image.cleanup_id == first and confirmations == 1


async def test_concurrent_confirmations_of_one_operation_detach_exactly_once(client):
    """Two tabs, one Remove photos button each, submitted together. The row lock has to make
    one of them the no-op: two detach passes would write two activity records and two stamps."""
    o, ev, me = await _setup(client)
    key, lead = await _photo_lead(client, o, ev)
    key2, lead2 = await _photo_lead(client, o, ev)
    op_id = await _preview(ev, me)
    results = await asyncio.gather(
        _confirm(op_id, me), _confirm(op_id, me), return_exceptions=True
    )
    assert all(not isinstance(r, Exception) for r in results), results
    op = await _op(op_id)
    assert op.state == "pending" and op.detached_count == 2 and op.pending_count == 2
    async with SessionLocal() as db:
        confirmations = (
            await db.execute(
                select(func.count())
                .select_from(AdminActivity)
                .where(AdminActivity.action == "photo_cleanup.confirmed")
            )
        ).scalar_one()
        stamps = (
            (
                await db.execute(
                    select(CaptureImage.detached_at).where(CaptureImage.cleanup_id == op_id)
                )
            )
            .scalars()
            .all()
        )
    assert confirmations == 1, "a second confirmation re-ran the destructive work"
    assert len(stamps) == 2 and len(set(stamps)) == 1  # one transaction stamped both


async def test_an_expired_preview_is_refused_even_when_the_set_is_unchanged(client):
    """Expiry is its own gate: an untouched set must not let a stale tab act 10 minutes later."""
    o, ev, me = await _setup(client)
    key, lead = await _photo_lead(client, o, ev)
    op_id = await _preview(ev, me)
    async with SessionLocal() as db:
        await db.execute(
            update(PhotoCleanup)
            .where(PhotoCleanup.id == op_id)
            .values(expires_at=datetime.now(UTC) - timedelta(microseconds=1))
        )
        await db.commit()
    with pytest.raises(cleanup.CleanupError) as exc:
        await _confirm(op_id, me)
    assert exc.value.status_code == 409
    assert (await client.get(f"/v1/leads/{lead['id']}", headers=o)).json()["has_capture_image"]
    assert cleanup.status_label(await _op(op_id)) == "expired"
    async with SessionLocal() as db:
        assert (
            await db.execute(
                select(func.count())
                .select_from(AdminActivity)
                .where(AdminActivity.action == "photo_cleanup.confirmed")
            )
        ).scalar_one() == 0


# --- the digest ----------------------------------------------------------------------------- #


async def test_the_digest_identifies_the_exact_key_set_and_nothing_else(client):
    """The digest is the whole recheck of *which* objects go. It must be insensitive to the
    order rows come back in, and sensitive to any addition or removal."""
    o, ev, me = await _setup(client)
    keys = [(await _photo_lead(client, o, ev))[0] for _ in range(3)]
    event = await _event(ev)
    async with SessionLocal() as db:
        one = await cleanup.eligible(db, event, datetime.now(UTC))
        two = await cleanup.eligible(db, event, datetime.now(UTC))
    assert sorted(one.keys) == sorted(keys)
    assert one.digest == two.digest  # stable across reads
    shuffled = cleanup.Eligibility(keys=list(reversed(one.keys)), known_bytes=0, unknown=0)
    assert shuffled.digest == one.digest  # order-independent
    for subset in (one.keys[:2], one.keys + ["another/key"], []):
        assert (
            cleanup.Eligibility(keys=list(subset), known_bytes=0, unknown=0).digest != one.digest
        ), subset
    # The digest never carries the keys themselves.
    op_id = await _preview(ev, me)
    op = await _op(op_id)
    assert all(key not in op.digest for key in keys) and len(op.digest) == 64


async def test_a_set_that_grows_after_the_preview_is_refused_not_silently_widened(client):
    """The digest covers eligible keys, not skipped counts. A photo that becomes *more* eligible
    between the two steps (a queued extraction finishes) is not in the set the admin read, so
    the confirmation has to stop rather than take it. Spec STORE-2: "the operation must never
    expand to include a late upload that the admin did not see"."""
    o, ev, me = await _setup(client)
    stay_key, stay = await _photo_lead(client, o, ev)
    flip_key, flip = await _photo_lead(client, o, ev, finished=False)  # skipped at preview
    op_id = await _preview(ev, me)
    op = await _op(op_id)
    assert op.eligible_count == 1 and op.skipped["extraction_pending"] == 1
    await _finish(flip["id"])  # its extraction finishes before the admin confirms
    with pytest.raises(cleanup.CleanupChanged):
        await _confirm(op_id, me)
    for lead in (stay, flip):
        assert (await client.get(f"/v1/leads/{lead['id']}", headers=o)).json()["has_capture_image"]
    async with SessionLocal() as db:
        fences = (
            (await db.execute(select(CaptureImage.cleanup_id))).scalars().all()
        )
    assert fences == [None, None]
    # The admin previews again and now sees, and removes, both.
    op = await _confirm(await _preview(ev, me), me)
    assert op.detached_count == 2


# --- the server cutoff ---------------------------------------------------------------------- #


async def test_the_cutoff_uses_server_time_not_the_phone_clock(client):
    """Spec STORE-2: apply the cutoff to server-recorded times, never `captured_at`. A phone
    with a wrong clock must not pull a late capture into, or push an old one out of, the set."""
    o, ev, me = await _setup(client)
    old_clock_key, old_clock = await _photo_lead(
        client, o, ev, captured_at="2001-01-01T10:00:00-07:00"
    )
    future_clock_key, future_clock = await _photo_lead(
        client, o, ev, captured_at="2099-01-01T10:00:00-07:00"
    )
    event = await _event(ev)
    async with SessionLocal() as db:
        found = await cleanup.eligible(db, event, datetime.now(UTC))
    assert sorted(found.keys) == sorted([old_clock_key, future_clock_key])
    # And a cutoff before the rows were recorded excludes both, whatever the phone said.
    async with SessionLocal() as db:
        none = await cleanup.eligible(db, event, datetime.now(UTC) - timedelta(days=1))
    assert none.keys == [] and none.skipped["after_cutoff"] == 2
    # The stored cutoff is the preview's, so a capture recorded afterwards stays outside it.
    op_id = await _preview(ev, me)
    late_key, late = await _photo_lead(client, o, ev)
    event = await _event(ev)
    op = await _op(op_id)
    async with SessionLocal() as db:
        under_cutoff = await cleanup.eligible(db, event, op.cutoff)
    assert late_key not in under_cutoff.keys
    assert under_cutoff.skipped["after_cutoff"] == 1


# --- legacy attachments with no registry row ------------------------------------------------ #


async def test_a_legacy_attachment_is_fenced_and_deleted_or_never_offered(client, monkeypatch):
    """A photo attached before the `capture_image` registry existed has no row to carry the
    fence or the deletion claim. Either the preview must not offer it, or — having offered and
    taken it — the fence must refuse a replaying client and the sweep must delete the object.
    Detaching it and walking away removes the admin's only route to the bytes while leaving
    them in the bucket. Spec STORE-2: the fence "prevents any future attachment"; final
    deletion goes through "the existing worker's deletion/retry path"."""
    from app.worker import sweep_capture_images

    o, ev, me = await _setup(client)
    key, lead = await _photo_lead(client, o, ev)
    async with SessionLocal() as db:  # the object predates the registry
        await db.execute(delete(CaptureImage).where(CaptureImage.object_key == key))
        await db.commit()
    event = await _event(ev)
    async with SessionLocal() as db:
        found = await cleanup.eligible(db, event, datetime.now(UTC))
    if key not in found.keys:
        # A valid alternative: never offer what the registry cannot fence or delete.
        assert (await client.get(f"/v1/leads/{lead['id']}", headers=o)).json()["has_capture_image"]
        assert sum(found.skipped.values()) == 1
        return
    op = await _confirm(await _preview(ev, me), me)
    assert op.detached_count == 1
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
    assert r.status_code == 422, "a detached legacy object was attached to a new lead"
    deletes = []
    monkeypatch.setattr(storage, "delete_object", lambda k: deletes.append(k))
    await _due_now(op.id)
    await sweep_capture_images({})
    assert key in deletes, "the detached legacy object was never handed to storage for deletion"


async def test_complete_is_never_claimed_while_a_selected_object_remains(client, monkeypatch):
    """The page states: "Complete means storage confirmed deletion or absence for every
    selected object." With one legacy key among the selection, the sweep finishes the rows it
    can see and the operation declares itself complete with fewer deletions than detachments."""
    o, ev, me = await _setup(client)
    legacy_key, legacy = await _photo_lead(client, o, ev)
    normal_key, normal = await _photo_lead(client, o, ev)
    async with SessionLocal() as db:
        await db.execute(delete(CaptureImage).where(CaptureImage.object_key == legacy_key))
        await db.commit()
    op_id = await _preview(ev, me)
    op = await _confirm(op_id, me)
    assert op.detached_count == 2
    from app.worker import sweep_capture_images

    monkeypatch.setattr(storage, "delete_object", lambda k: None)
    await _due_now(op_id)
    assert await sweep_capture_images({}) == 2  # the legacy key got a registry row at confirm
    op = await _op(op_id)
    assert op.state != "complete" or op.deleted_count == op.detached_count, (
        f"complete claimed with {op.deleted_count} of {op.detached_count} objects deleted"
    )


# --- extraction racing the confirmation ----------------------------------------------------- #


async def test_a_confirmation_racing_a_running_extraction_is_refused(client, monkeypatch):
    """The window where `extract_vision` holds the bytes is closed from the other side: while a
    job is claimed (`running`), its photo is not eligible, so the confirmation cannot detach a
    lead the worker is about to write to. The extraction then finishes untouched."""
    from app import worker as worker_module
    from app.worker import extract_vision

    o, ev, me = await _setup(client)
    key, lead = await _photo_lead(client, o, ev)
    op_id = await _preview(ev, me)  # previewed while the job said done
    async with SessionLocal() as db:  # a stale delivery / stuck-job re-queue lands afterwards
        job_id = (
            await db.execute(
                select(ExtractionJob.id).where(ExtractionJob.lead_id == uuid.UUID(lead["id"]))
            )
        ).scalar_one()
        await db.execute(
            update(ExtractionJob).where(ExtractionJob.id == job_id).values(state="queued")
        )
        await db.commit()
    monkeypatch.setattr(worker_module, "get_extraction_provider", lambda: _Provider())
    raced: list = []

    def fetch(object_key, **kwargs):
        # The admin presses Remove photos while the worker is holding the bytes.
        try:
            raced.append(asyncio.run(_confirm(op_id, me)))
        except cleanup.CleanupError as exc:
            raced.append(exc)
        return b"bytes"

    monkeypatch.setattr(storage, "get_object", fetch)
    state = await extract_vision({}, job_id=str(job_id), lead_id=lead["id"], object_key=key)
    assert len(raced) == 1 and isinstance(raced[0], cleanup.CleanupChanged), raced
    assert state == "done"
    after = (await client.get(f"/v1/leads/{lead['id']}", headers=o)).json()
    assert after["has_capture_image"] is True  # the running extraction kept its original
    async with SessionLocal() as db:
        assert (
            await db.execute(select(CaptureImage.cleanup_id).where(CaptureImage.object_key == key))
        ).scalar_one() is None
        job = (
            await db.execute(select(ExtractionJob).where(ExtractionJob.id == job_id))
        ).scalar_one()
    assert job.state == "done" and job.error is None
    assert (await _op(op_id)).state == "previewed"  # the refused preview is still unconfirmed


async def test_a_worker_writeback_after_a_confirmation_never_reattaches_the_photo(
    client, monkeypatch
):
    """The last step of `extract_vision` (`_apply_result`) runs in its own transaction with no
    fence of its own. Whatever else a late result does, it must not put the removed original
    back on the lead or unfence the object.

    PROPOSED CONTRACT (reported, deliberately not asserted here): the writeback should also
    refuse to write extracted contact fields into a lead whose photo was deliberately detached.
    Today it writes them; fixing that is a design choice for the maker."""
    from app import worker as worker_module

    o, ev, me = await _setup(client)
    key, lead = await _photo_lead(client, o, ev)
    async with SessionLocal() as db:
        job_id = (
            await db.execute(
                select(ExtractionJob.id).where(ExtractionJob.lead_id == uuid.UUID(lead["id"]))
            )
        ).scalar_one()
    op_id = await _preview(ev, me)
    await _confirm(op_id, me)
    await worker_module._apply_result(job_id, uuid.UUID(lead["id"]), _result())
    after = (await client.get(f"/v1/leads/{lead['id']}", headers=o)).json()
    assert after["has_capture_image"] is False, "a late writeback reattached a removed photo"
    assert (await client.get(f"/v1/leads/{lead['id']}/image", headers=o)).status_code == 404
    async with SessionLocal() as db:
        image = (
            await db.execute(select(CaptureImage).where(CaptureImage.object_key == key))
        ).scalar_one()
    assert image.cleanup_id == op_id and image.detached_at is not None


# --- the deletion window and worker restarts ------------------------------------------------ #


async def test_deletion_waits_for_the_outstanding_signed_put(client, monkeypatch):
    """Spec STORE-2: final deletion waits until `upload_expires_at + 5 minutes`, so a PUT still
    in flight cannot recreate the object after the cleanup."""
    from app.worker import sweep_capture_images

    o, ev, me = await _setup(client)
    key, lead = await _photo_lead(client, o, ev)
    far = datetime.now(UTC) + timedelta(hours=3)
    async with SessionLocal() as db:
        await db.execute(
            update(CaptureImage)
            .where(CaptureImage.object_key == key)
            .values(upload_expires_at=far)
        )
        await db.commit()
    op_id = await _preview(ev, me)
    await _confirm(op_id, me)
    async with SessionLocal() as db:
        image = (
            await db.execute(select(CaptureImage).where(CaptureImage.object_key == key))
        ).scalar_one()
    assert image.delete_after >= far + timedelta(minutes=5)
    deleted = []
    monkeypatch.setattr(storage, "delete_object", lambda k: deleted.append(k))
    assert await sweep_capture_images({}) == 0 and deleted == []
    assert (await _op(op_id)).state == "pending"


async def test_a_restart_after_the_provider_delete_but_before_the_status_write_recovers(
    client, monkeypatch
):
    """Acceptance scenario 18. The object is gone from storage but the row still says pending;
    the next sweep must delete idempotently and finish the operation, not stall it."""
    from app import worker as worker_module
    from app.worker import sweep_capture_images

    o, ev, me = await _setup(client)
    key, lead = await _photo_lead(client, o, ev)
    op_id = await _preview(ev, me)
    await _confirm(op_id, me)
    await _due_now(op_id)
    deletes = []
    monkeypatch.setattr(storage, "delete_object", lambda k: deletes.append(k))
    real_finish = worker_module.finish_delete

    async def crash(db, object_key):
        raise RuntimeError("worker killed before the status write")

    monkeypatch.setattr(worker_module, "finish_delete", crash)
    with pytest.raises(RuntimeError):
        await sweep_capture_images({})
    assert deletes == [key]
    op = await _op(op_id)
    assert op.state == "pending" and op.deleted_count == 0
    # Restart: the claim is still durable and comes due again.
    monkeypatch.setattr(worker_module, "finish_delete", real_finish)
    await _due_now(op_id)
    assert await sweep_capture_images({}) == 1
    assert deletes == [key, key]  # deleting an absent object again is safe
    op = await _op(op_id)
    assert op.state == "complete" and op.deleted_count == 1 and op.pending_count == 0


async def test_a_restart_between_detach_and_deletion_keeps_the_lead_detached(client, monkeypatch):
    """Nothing about the confirmed detachment depends on the worker running: a process that
    never comes back leaves the leads detached, the object fenced, and the status honest."""
    from app.worker import sweep_capture_images

    o, ev, me = await _setup(client)
    key, lead = await _photo_lead(client, o, ev)
    op_id = await _preview(ev, me)
    await _confirm(op_id, me)
    assert (await client.get(f"/v1/leads/{lead['id']}", headers=o)).json()["has_capture_image"] \
        is False
    assert (await client.get(f"/v1/leads/{lead['id']}/image", headers=o)).status_code == 404
    op = await _op(op_id)
    assert op.state == "pending" and op.deleted_count == 0 and op.pending_count == 1
    assert op.completed_at is None
    # Whenever the worker returns, it picks the claim up from the row alone.
    monkeypatch.setattr(storage, "delete_object", lambda k: None)
    await _due_now(op_id)
    assert await sweep_capture_images({}) == 1
    assert (await _op(op_id)).state == "complete"


# --- shared objects, refresh, and note_failure ---------------------------------------------- #


async def test_a_photo_shared_inside_the_event_detaches_every_lead_and_completes_once(
    client, monkeypatch
):
    """Two leads in the same event can reference one object (a repeated badge). Both references
    must go, and the one object must be counted once, or the operation can never complete."""
    o, ev, me = await _setup(client)
    key, first = await _photo_lead(client, o, ev)
    async with SessionLocal() as db, db.begin():
        second = Lead(
            event_id=uuid.UUID(ev),
            captured_by=uuid.UUID(me),
            client_uuid=uuid.uuid4(),
            captured_at=datetime(2026, 5, 4, 12, tzinfo=UTC),
            source_type="photo",
            dedup_state="duplicate",
            image_object_key=key,
            needs_review=False,
        )
        db.add(second)
        await db.flush()
        second_id = second.id
    op_id = await _preview(ev, me)
    op = await _confirm(op_id, me)
    assert op.detached_count == 1 and op.pending_count == 1
    assert (await client.get(f"/v1/leads/{first['id']}", headers=o)).json()["has_capture_image"] \
        is False
    async with SessionLocal() as db:
        assert (
            await db.execute(select(Lead.image_object_key).where(Lead.id == second_id))
        ).scalar_one() is None
    from app.worker import sweep_capture_images

    async with SessionLocal() as db:
        await db.execute(
            update(CaptureImage)
            .where(CaptureImage.cleanup_id == op_id)
            .values(delete_after=datetime.now(UTC) - timedelta(seconds=1))
        )
        await db.commit()
    monkeypatch.setattr(storage, "delete_object", lambda k: None)
    assert await sweep_capture_images({}) == 1
    op = await _op(op_id)
    assert op.state == "complete" and op.deleted_count == 1


async def test_refresh_and_note_failure_leave_finished_and_unknown_operations_alone(client):
    """Both helpers run from the worker against whatever the database holds. An unknown key, a
    key with no operation, and an operation already complete must not be rewritten."""
    o, ev, me = await _setup(client)
    key, lead = await _photo_lead(client, o, ev)
    op_id = await _preview(ev, me)
    await _confirm(op_id, me)
    async with SessionLocal() as db, db.begin():
        await cleanup.note_failure(db, "no/such/key", "RuntimeError")
        await cleanup.note_failure(db, key, "RuntimeError")
    op = await _op(op_id)
    assert op.state == "retrying" and op.last_error == "RuntimeError"
    # A long provider message is truncated, never stored whole.
    async with SessionLocal() as db, db.begin():
        await cleanup.note_failure(db, key, "E" * 500)
    assert len((await _op(op_id)).last_error or "") <= cleanup.ERROR_MAX
    # Completion clears the error and later calls cannot reopen a finished operation.
    async with SessionLocal() as db, db.begin():
        await db.execute(
            update(CaptureImage)
            .where(CaptureImage.cleanup_id == op_id)
            .values(deleted_at=datetime.now(UTC))
        )
        await cleanup.refresh(db, op_id)
    op = await _op(op_id)
    assert op.state == "complete" and op.last_error is None and op.completed_at is not None
    completed_at = op.completed_at
    async with SessionLocal() as db, db.begin():
        await cleanup.note_failure(db, key, "RuntimeError")
        await cleanup.refresh(db, op_id)
        await cleanup.refresh(db, uuid.uuid4())  # an operation that does not exist
    op = await _op(op_id)
    assert op.state == "complete" and op.completed_at == completed_at and op.last_error is None
    async with SessionLocal() as db:
        completions = (
            await db.execute(
                select(func.count())
                .select_from(AdminActivity)
                .where(AdminActivity.action == "photo_cleanup.completed")
            )
        ).scalar_one()
    assert completions == 1  # completion is announced once, not on every later refresh


async def test_a_deactivated_actor_does_not_stop_the_committed_cleanup(client, monkeypatch):
    """Spec STORE-2: durable cleanup continues after actor logout or deactivation, because the
    destructive operation was committed while the actor was authorized."""
    from app.worker import sweep_capture_images

    o, ev, me = await _setup(client)
    key, lead = await _photo_lead(client, o, ev)
    op_id = await _preview(ev, me)
    await _confirm(op_id, me)
    async with SessionLocal() as db:
        from app.models import User

        await db.execute(
            update(User).where(User.id == uuid.UUID(me)).values(disabled_at=datetime.now(UTC))
        )
        await db.commit()
    monkeypatch.setattr(storage, "delete_object", lambda k: None)
    await _due_now(op_id)
    assert await sweep_capture_images({}) == 1
    op = await _op(op_id)
    assert op.state == "complete" and op.deleted_count == 1
    assert op.confirmed_by == uuid.UUID(me)  # the record still names who authorized it


# --- eligibility corners the preview counts but no test had reached ------------------------- #


async def test_a_photo_shared_with_an_ineligible_lead_in_the_same_event_is_skipped(client):
    """`shared_with_ineligible` is one of the six reasons the page can show. One object, two
    leads in this event, one of them still flagged: the object must stay."""
    o, ev, me = await _setup(client)
    key, first = await _photo_lead(client, o, ev)
    async with SessionLocal() as db, db.begin():
        db.add(
            Lead(
                event_id=uuid.UUID(ev),
                captured_by=uuid.UUID(me),
                client_uuid=uuid.uuid4(),
                captured_at=datetime(2026, 5, 4, 12, tzinfo=UTC),
                source_type="photo",
                dedup_state="duplicate",
                image_object_key=key,
                needs_review=True,  # the second reference is not finished
            )
        )
    event = await _event(ev)
    async with SessionLocal() as db:
        found = await cleanup.eligible(db, event, datetime.now(UTC))
    assert found.keys == []
    assert found.skipped["shared_with_ineligible"] == 1
    assert found.skipped["needs_review"] == 0  # reported as shared, not as a plain review flag
    assert await _preview(ev, me) is None
    assert (await client.get(f"/v1/leads/{first['id']}", headers=o)).json()["has_capture_image"]


async def test_a_second_preview_counts_the_first_operation_s_objects_as_scheduled(client):
    """After a confirmation the same photos must never be offered again: the fence makes them
    `already_scheduled` while the worker still has them."""
    o, ev, me = await _setup(client)
    key, lead = await _photo_lead(client, o, ev)
    other_key, other = await _photo_lead(client, o, ev)
    op = await _confirm(await _preview(ev, me), me)
    assert op.detached_count == 2
    # A new lead arrives with a fresh photo; the previous operation's objects stay out of it.
    late_key, late = await _photo_lead(client, o, ev)
    async with SessionLocal() as db, db.begin():
        db.add(
            Lead(
                event_id=uuid.UUID(ev),
                captured_by=uuid.UUID(me),
                client_uuid=uuid.uuid4(),
                captured_at=datetime(2026, 5, 4, 12, tzinfo=UTC),
                source_type="photo",
                image_object_key=key,  # a replaying client re-presents a detached object
                needs_review=False,
            )
        )
    event = await _event(ev)
    async with SessionLocal() as db:
        found = await cleanup.eligible(db, event, datetime.now(UTC))
    assert key not in found.keys and found.skipped["already_scheduled"] == 1
    assert found.keys == [late_key]


async def test_a_registry_row_created_after_the_cutoff_is_outside_the_selection(client):
    """The cutoff applies to `capture_image.created_at` as well as `lead.created_at`: a photo
    registered after the preview must not join it, even on a lead recorded before it."""
    o, ev, me = await _setup(client)
    key, lead = await _photo_lead(client, o, ev)
    async with SessionLocal() as db:
        await db.execute(
            update(CaptureImage)
            .where(CaptureImage.object_key == key)
            .values(created_at=datetime.now(UTC) + timedelta(minutes=5))
        )
        await db.commit()
    event = await _event(ev)
    async with SessionLocal() as db:
        found = await cleanup.eligible(db, event, datetime.now(UTC))
    assert found.keys == [] and found.skipped["after_cutoff"] == 1
    assert await _preview(ev, me) is None


async def test_measured_and_unmeasured_sizes_are_reported_apart(client):
    """Known bytes are summed from measured rows only; an unmeasured photo is counted as
    unknown, never as zero (spec STORE-1's honesty rule carried into the preview)."""
    o, ev, me = await _setup(client)
    measured_key, measured = await _photo_lead(client, o, ev)
    unmeasured_key, unmeasured = await _photo_lead(client, o, ev)
    async with SessionLocal() as db:
        await db.execute(
            update(CaptureImage)
            .where(CaptureImage.object_key == measured_key)
            .values(byte_size=4096)
        )
        await db.commit()
    event = await _event(ev)
    async with SessionLocal() as db:
        found = await cleanup.eligible(db, event, datetime.now(UTC))
    assert found.known_bytes == 4096 and found.unknown == 1
    op_id = await _preview(ev, me)
    op = await _op(op_id)
    assert op.eligible_bytes == 4096 and op.unknown_count == 1 and op.eligible_count == 2


async def test_loading_an_operation_that_does_not_exist_is_a_refusal_not_a_crash(client):
    async with SessionLocal() as db:
        with pytest.raises(cleanup.CleanupError) as exc:
            await cleanup.load(db, uuid.uuid4())
    assert exc.value.status_code == 404 and "no longer exists" in exc.value.detail


@pytest.mark.parametrize("failing_position", [0, 2])
async def test_a_partly_deleted_operation_after_a_failure_reads_as_retrying(
    client, monkeypatch, failing_position
):
    """Three objects and one provider failure, whether it comes first or last in the claim
    order: the status must end as `retrying` with the reason and the real counts — never
    `deleting` (which hides the failure) and never `complete` while an object is left."""
    from app.worker import sweep_capture_images

    o, ev, me = await _setup(client)
    keys = sorted([(await _photo_lead(client, o, ev))[0] for _ in range(3)])
    op_id = await _preview(ev, me)
    await _confirm(op_id, me)
    # A deterministic claim order, so both refresh branches are exercised by the two cases.
    async with SessionLocal() as db:
        for position, key in enumerate(keys):
            await db.execute(
                update(CaptureImage)
                .where(CaptureImage.object_key == key)
                .values(delete_after=datetime.now(UTC) - timedelta(minutes=10 - position))
            )
        await db.commit()
    failing = keys[failing_position]
    seen: list[str] = []

    def flaky(key):
        seen.append(key)
        if key == failing:
            raise RuntimeError("boom")

    monkeypatch.setattr(storage, "delete_object", flaky)
    assert await sweep_capture_images({}) == 2
    assert seen == keys  # claimed oldest first
    op = await _op(op_id)
    assert op.state == "retrying" and op.last_error == "RuntimeError"
    assert op.deleted_count == 2 and op.pending_count == 1 and op.completed_at is None
    assert cleanup.status_label(op) == "retrying"
    # The claim comes due again and the operation finishes, clearing the error.
    monkeypatch.setattr(storage, "delete_object", lambda k: None)
    await _due_now(op_id)
    assert await sweep_capture_images({}) == 1
    op = await _op(op_id)
    assert op.state == "complete" and op.deleted_count == 3 and op.last_error is None
