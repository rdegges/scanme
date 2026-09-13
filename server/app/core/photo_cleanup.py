"""Explicit archived-event photo cleanup (spec STORE-2).

An admin previews the exact set of server originals that can go, confirms with the event's
name, and the confirmation transaction detaches those references and hands the objects to the
existing deletion worker. The preview is an operation row with a server cutoff, the event
revision, and a digest of the eligible object set; confirmation recomputes the set under the
same cutoff and refuses (`cleanup_changed`) if anything moved. Lead records, answers, and
exports stay; only the originals go. Network calls never run inside the transaction.
"""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import activity
from app.core import events as configuration
from app.core.leads import touch
from app.core.security import now
from app.deps import CurrentUser
from app.models import CaptureImage, Event, ExtractionJob, Lead, PhotoCleanup

PREVIEW_TTL = timedelta(minutes=10)
ERROR_MAX = 200
# Why a photo is left alone. Shown as counts in the preview and the status.
REASONS = (
    "needs_review",
    "extraction_pending",
    "shared_outside_event",
    "shared_with_ineligible",
    "after_cutoff",
    "already_scheduled",
)


class CleanupError(Exception):
    """A refused cleanup step with a user-facing sentence and an HTTP status."""

    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


class CleanupChanged(CleanupError):
    """The eligible set or the event moved since the preview: preview again (409)."""

    def __init__(self, detail: str = "cleanup_changed"):
        super().__init__(409, detail)


@dataclass
class Eligibility:
    keys: list[str]
    known_bytes: int
    unknown: int
    skipped: dict[str, int] = field(default_factory=dict)
    lead_ids: list[uuid.UUID] = field(default_factory=list)

    @property
    def digest(self) -> str:
        return hashlib.sha256("\n".join(sorted(self.keys)).encode()).hexdigest()


async def eligible(db: AsyncSession, event: Event, cutoff: datetime) -> Eligibility:
    """The exact object set a cleanup of `event` may remove as of `cutoff` (server time).

    A photo is eligible when every lead that references it belongs to this event, was recorded
    on the server at or before the cutoff, is not flagged for review, and has no extraction
    job that can run again (no job, or only `done` jobs). Anything else is skipped with a
    reason. Review being clear does not prove a human looked; extraction can clear it."""
    rows = (
        await db.execute(
            select(
                Lead.id, Lead.event_id, Lead.image_object_key, Lead.needs_review, Lead.created_at
            ).where(
                Lead.image_object_key.in_(
                    select(Lead.image_object_key).where(
                        Lead.event_id == event.id, Lead.image_object_key.is_not(None)
                    )
                )
            )
        )
    ).all()
    job_states = dict(
        (
            await db.execute(
                select(ExtractionJob.lead_id, func.string_agg(ExtractionJob.state, ","))
                .where(ExtractionJob.lead_id.in_([r.id for r in rows] or [uuid.uuid4()]))
                .group_by(ExtractionJob.lead_id)
            )
        ).all()
    )
    by_key: dict[str, list] = {}
    for row in rows:
        by_key.setdefault(row.image_object_key, []).append(row)
    images = {
        img.object_key: img
        for img in (
            await db.execute(
                select(CaptureImage).where(CaptureImage.object_key.in_(list(by_key) or [""]))
            )
        ).scalars()
    }
    result = Eligibility(keys=[], known_bytes=0, unknown=0, skipped={r: 0 for r in REASONS})
    for key, refs in by_key.items():
        reason = None
        if any(r.event_id != event.id for r in refs):
            reason = "shared_outside_event"
        else:
            problems = []
            for r in refs:
                if r.created_at > cutoff:
                    problems.append("after_cutoff")
                elif r.needs_review:
                    problems.append("needs_review")
                elif any(s != "done" for s in (job_states.get(r.id) or "").split(",") if s):
                    problems.append("extraction_pending")
            if problems:
                if len(refs) > 1 and len(problems) < len(refs):
                    reason = "shared_with_ineligible"
                else:
                    reason = problems[0]
        image = images.get(key)
        if reason is None and image is not None:
            if image.deleted_at is not None or image.deletion_started_at is not None:
                reason = "already_scheduled"
            elif image.cleanup_id is not None:
                reason = "already_scheduled"
            elif image.created_at > cutoff:
                reason = "after_cutoff"
        if reason is not None:
            result.skipped[reason] += 1
            continue
        result.keys.append(key)
        result.lead_ids.extend(r.id for r in refs)
        if image is None or image.byte_size is None:
            result.unknown += 1
        else:
            result.known_bytes += image.byte_size
    result.keys.sort()
    return result


async def preview(
    db: AsyncSession, *, actor: CurrentUser, request_id: str, event: Event
) -> tuple[PhotoCleanup | None, Eligibility]:
    """Record a preview operation: cutoff now, the event revision, and the digest of the
    eligible set. No attendee data and no photo bytes are copied. An empty set records
    nothing and performs nothing."""
    if event.status != "archived":
        raise CleanupError(422, "Only an archived event's photos can be removed.")
    cutoff = now()
    found = await eligible(db, event, cutoff)
    if not found.keys:
        return None, found
    op = PhotoCleanup(
        event_id=event.id,
        requested_by=actor.id,
        cutoff=cutoff,
        expires_at=cutoff + PREVIEW_TTL,
        event_revision=event.configuration_revision,
        digest=found.digest,
        eligible_count=len(found.keys),
        eligible_bytes=found.known_bytes,
        unknown_count=found.unknown,
        skipped=found.skipped,
        state="previewed",
    )
    db.add(op)
    await db.flush()
    await activity.record(
        db,
        actor_id=actor.id,
        action="photo_cleanup.previewed",
        target_type="event",
        target_id=event.id,
        request_id=request_id,
        counts={"eligible": len(found.keys), "skipped": sum(found.skipped.values())},
    )
    return op, found


async def load(db: AsyncSession, op_id: uuid.UUID, *, for_update: bool = False) -> PhotoCleanup:
    q = select(PhotoCleanup).where(PhotoCleanup.id == op_id)
    if for_update:
        q = q.with_for_update().execution_options(populate_existing=True)
    op = (await db.execute(q)).scalar_one_or_none()
    if op is None:
        raise CleanupError(404, "This cleanup preview no longer exists.")
    return op


async def confirm(
    db: AsyncSession,
    *,
    actor: CurrentUser,
    request_id: str,
    op_id: uuid.UUID,
    typed_name: str,
) -> PhotoCleanup:
    """Detach the exact previewed set and schedule the objects for deletion, in one
    transaction, after rechecking everything the preview relied on. Idempotent: a second
    confirmation of a confirmed operation changes nothing and returns it."""
    op = await load(db, op_id, for_update=True)
    if op.state != "previewed":
        return op  # already confirmed (or beyond); confirming again is a no-op
    if op.expires_at <= now():
        raise CleanupError(409, "This preview has expired. Preview again to see the current set.")
    current_event = await db.get(Event, op.event_id)
    if current_event is None:
        raise CleanupError(404, "This event no longer exists.")
    if current_event.status != "archived":
        # Named before the revision check: a restore also moves the revision, and the admin
        # deserves the specific reason.
        raise CleanupChanged("The event was restored since the preview.")
    # Lock order: event, then leads (by id), then registry rows (by key); the same order
    # individual lead deletion and attachment use.
    try:
        event = await configuration.lock_event(
            db, op.event_id, expected_revision=op.event_revision
        )
    except configuration.EventChanged as exc:
        raise CleanupChanged("The event's setup changed since the preview.") from exc
    except configuration.EventNotFound as exc:
        raise CleanupError(404, "This event no longer exists.") from exc
    if typed_name.strip() != event.name:
        raise CleanupError(422, "Type the event's name exactly to confirm.")
    current = await eligible(db, event, op.cutoff)
    if current.digest != op.digest:
        raise CleanupChanged("The set of eligible photos changed since the preview.")
    leads = (
        (
            await db.execute(
                select(Lead)
                .where(Lead.id.in_(current.lead_ids or [uuid.uuid4()]))
                .order_by(Lead.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    stamp = now()
    # Legacy attachments predate the registry: give them a row now so they get the same fence
    # and the same deletion schedule as every other selected object.
    if current.keys:
        await db.execute(
            insert(CaptureImage)
            .values(
                [
                    # Recorded at the cutoff: the object was attached before the preview.
                    {
                        "object_key": key,
                        "created_at": op.cutoff,
                        "upload_expires_at": stamp,
                        "delete_after": None,
                    }
                    for key in current.keys
                ]
            )
            .on_conflict_do_nothing()
        )
    images = (
        (
            await db.execute(
                select(CaptureImage)
                .where(CaptureImage.object_key.in_(current.keys or [""]))
                .order_by(CaptureImage.object_key)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    # Under the locks, check the set once more: the rows are now exactly what the recheck
    # read, so a lead re-flagged or a job re-queued in the meantime is a conflict, not a loss.
    locked = await eligible(db, event, op.cutoff)
    if locked.digest != op.digest or {lead.image_object_key for lead in leads} != set(
        current.keys
    ):
        raise CleanupChanged("A photo moved while the confirmation was being checked.")
    if len(images) != len(current.keys):
        raise CleanupChanged("A photo's registry row moved while the confirmation was checked.")
    for lead in leads:
        lead.image_object_key = None
        await touch(db, lead)
    for image in images:
        image.cleanup_id = op.id
        image.detached_at = stamp
        image.delete_after = max(stamp, image.upload_expires_at + timedelta(minutes=5))
    op.state = "pending"
    op.confirmed_at = stamp
    op.confirmed_by = actor.id
    op.detached_count = len(current.keys)
    op.pending_count = len(images)
    await db.flush()
    await activity.record(
        db,
        actor_id=actor.id,
        action="photo_cleanup.confirmed",
        target_type="event",
        target_id=event.id,
        request_id=request_id,
        counts={"detached": len(current.keys), "leads": len(leads), "scheduled": len(images)},
    )
    return op


async def refresh(db: AsyncSession, op_id: uuid.UUID) -> PhotoCleanup | None:
    """Recompute the operation's counters from its registry rows (called by the worker after
    each confirmed deletion or failure). Complete only when every selected object is deleted."""
    op = (
        await db.execute(select(PhotoCleanup).where(PhotoCleanup.id == op_id).with_for_update())
    ).scalar_one_or_none()
    if op is None or op.state in ("previewed", "complete"):
        return op
    deleted, pending = (
        await db.execute(
            select(
                func.count().filter(CaptureImage.deleted_at.is_not(None)),
                func.count().filter(CaptureImage.deleted_at.is_(None)),
            ).where(CaptureImage.cleanup_id == op.id)
        )
    ).one()
    op.deleted_count = deleted
    op.pending_count = pending
    if pending == 0:
        op.state = "complete"
        op.completed_at = now()
        op.last_error = None
        await activity.record(
            db,
            actor_id=None,
            action="photo_cleanup.completed",
            target_type="event",
            target_id=op.event_id,
            request_id=None,
            counts={"deleted": deleted},
        )
    elif op.last_error:
        op.state = "retrying"
    else:
        op.state = "deleting"
    return op


async def note_failure(db: AsyncSession, object_key: str, error: str) -> None:
    """A provider failure while deleting one of the operation's objects: keep it visible and
    let the durable claim retry."""
    op_id = (
        await db.execute(
            select(CaptureImage.cleanup_id).where(CaptureImage.object_key == object_key)
        )
    ).scalar_one_or_none()
    if op_id is None:
        return
    op = (
        await db.execute(select(PhotoCleanup).where(PhotoCleanup.id == op_id).with_for_update())
    ).scalar_one_or_none()
    if op is None or op.state in ("previewed", "complete"):
        return
    op.last_error = error[:ERROR_MAX]
    op.error_at = now()
    op.state = "retrying"


async def operations(
    db: AsyncSession, event_id: uuid.UUID, *, limit: int = 10
) -> list[PhotoCleanup]:
    return list(
        (
            await db.execute(
                select(PhotoCleanup)
                .where(PhotoCleanup.event_id == event_id)
                .order_by(PhotoCleanup.created_at.desc())
                .limit(limit)
            )
        ).scalars()
    )


def status_label(op: PhotoCleanup, at: datetime | None = None) -> str:
    """The state as the page words it; an unconfirmed preview past its window is expired."""
    at = at or now()
    if op.state == "previewed":
        return "expired" if op.expires_at <= at else "previewed"
    return op.state
