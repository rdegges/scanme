"""Measured photo storage (spec STORE-1).

The registry (`capture_image`) knows every application-managed object; this module measures
their sizes against the configured storage from the worker, in bounded batches, and rolls the
registry up for the Storage page. Unknown is shown as unknown, never as zero; a failed provider
call keeps the last measurement and surfaces the failure. Object keys and credentials never
leave the server.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import now
from app.models import CaptureImage, Event, Lead

MEASURE_BATCH = 50  # default for settings.storage_measure_batch
REMEASURE_AFTER = timedelta(days=7)
RETRY_FAILED_AFTER = timedelta(hours=1)  # a failing key waits its turn instead of starving others
# One HEAD fits inside the worker job timeout (EXTRACTION_JOB_TIMEOUT_SECONDS, 120 s by default).
# A slow provider truncates the batch when the run hits that timeout; the measurements and
# timeouts already recorded (one transaction per object) stay visible.
HEAD_TIMEOUT = 45
ERROR_MAX = 200
NOT_FOUND = "not_found"


def sanitize_error(exc: BaseException) -> str:
    """A short, provider-neutral reason for the page: the class name and the provider's error
    code when it has one, never the message (which can carry keys, hosts, or request ids)."""
    code = None
    response = getattr(exc, "response", None)
    if isinstance(response, Mapping):
        error = response.get("Error")
        if isinstance(error, Mapping):
            code = error.get("Code")
    text = type(exc).__name__ + (f" ({code})" if isinstance(code, str) and code else "")
    return text[:ERROR_MAX]


def batch_size() -> int:
    from app.config import settings

    return max(1, int(getattr(settings, "storage_measure_batch", MEASURE_BATCH)))


async def register_legacy_attachments(db: AsyncSession, *, limit: int | None = None) -> int:
    """Leads attached before the registry existed have no row; give them one (referenced, so no
    deletion schedule) so they can be measured and shown. Bounded per run."""
    missing = (
        (
            await db.execute(
                select(Lead.image_object_key)
                .where(
                    Lead.image_object_key.is_not(None),
                    ~select(CaptureImage.object_key)
                    .where(CaptureImage.object_key == Lead.image_object_key)
                    .exists(),
                )
                .distinct()
                .limit(batch_size() if limit is None else limit)
            )
        )
        .scalars()
        .all()
    )
    if not missing:
        return 0
    stamp = now()
    await db.execute(
        insert(CaptureImage)
        .values(
            [
                {"object_key": key, "upload_expires_at": stamp, "delete_after": None}
                for key in missing
            ]
        )
        .on_conflict_do_nothing()
    )
    return len(missing)


async def keys_to_measure(
    db: AsyncSession,
    *,
    limit: int | None = None,
    remeasure_after: timedelta = REMEASURE_AFTER,
) -> list[str]:
    """Unmeasured objects first, then the stalest measurements; an object last seen absent stays
    due until it is found or deleted (its upload may land later). No network under any lock."""
    stamp = now()
    cutoff = stamp - remeasure_after
    rows = await db.execute(
        select(CaptureImage.object_key)
        .where(
            CaptureImage.deleted_at.is_(None),
            (CaptureImage.size_checked_at.is_(None))
            | (CaptureImage.size_checked_at < cutoff)
            | (CaptureImage.last_error == NOT_FOUND),
            (CaptureImage.error_at.is_(None))
            | (CaptureImage.error_at < stamp - RETRY_FAILED_AFTER)
            | (CaptureImage.last_error == NOT_FOUND),
        )
        .order_by(CaptureImage.size_checked_at.asc().nulls_first(), CaptureImage.created_at.asc())
        .limit(batch_size() if limit is None else limit)
    )
    return list(rows.scalars().all())


async def record_measurement(
    db: AsyncSession, object_key: str, *, size: int | None, error: str | None
) -> None:
    """Store one HEAD result. `size` None with no error means the object is absent (0 bytes,
    flagged); an error keeps the previous size and time as a stale measurement."""
    image = (
        await db.execute(
            select(CaptureImage).where(CaptureImage.object_key == object_key).with_for_update()
        )
    ).scalar_one_or_none()
    if image is None:
        return
    stamp = now()
    if error is not None:
        if image.last_error != NOT_FOUND:
            image.last_error = error[:ERROR_MAX]  # a confirmed absence outranks a new failure
        image.error_at = stamp
        return
    image.byte_size = size if size is not None else 0
    image.size_checked_at = stamp
    image.last_error = NOT_FOUND if size is None else None
    image.error_at = stamp if size is None else None


@dataclass
class Bucket:
    """Counts and known bytes for one class of objects."""

    objects: int = 0
    known_bytes: int = 0
    unknown: int = 0

    def add(self, size: int | None) -> None:
        self.objects += 1
        if size is None:
            self.unknown += 1
        else:
            self.known_bytes += size


@dataclass
class EventUsage:
    event: Event
    attached: Bucket = field(default_factory=Bucket)
    duplicates: Bucket = field(default_factory=Bucket)
    pending_deletion: Bucket = field(default_factory=Bucket)
    shared: int = 0  # keys this event shares with another event or lead (not additive)
    missing: int = 0  # registry rows whose object is absent from storage


@dataclass
class Usage:
    events: list[EventUsage]
    company_photos: Bucket
    abandoned: Bucket
    pending_deletion: Bucket
    shared_keys: int
    missing: int
    measured_at: datetime | None
    last_error: str | None
    last_error_at: datetime | None
    unmeasured: int


async def summary(db: AsyncSession) -> Usage:
    """Roll the registry up: each object key counted once in company totals, classified by how
    it is referenced; per-event numbers list every key the event's leads reference and flag
    the ones shared with another event, so the columns are not falsely additive."""
    rows = (
        await db.execute(
            select(
                CaptureImage.object_key,
                CaptureImage.byte_size,
                CaptureImage.size_checked_at,
                CaptureImage.delete_after,
                CaptureImage.deletion_started_at,
                CaptureImage.last_error,
                CaptureImage.error_at,
                Lead.event_id,
                Lead.dedup_state,
            )
            .select_from(CaptureImage)
            .outerjoin(Lead, Lead.image_object_key == CaptureImage.object_key)
            .where(CaptureImage.deleted_at.is_(None))
        )
    ).all()
    stamp = now()
    events = {
        e.id: e
        for e in (await db.execute(select(Event).order_by(Event.starts_at.desc()))).scalars()
    }
    per_key: dict[str, dict] = {}
    for key, size, checked, delete_after, started, error, error_at, event_id, dedup in rows:
        entry = per_key.setdefault(
            key,
            {
                "size": size,
                "checked": checked,
                # Due or in progress. An unreferenced upload still inside its window is an
                # abandoned upload, not yet pending.
                "pending": started is not None
                or (delete_after is not None and delete_after <= stamp),
                "error": error,
                "error_at": error_at,
                "refs": [],
            },
        )
        if event_id is not None:
            entry["refs"].append((event_id, dedup))
    usage = Usage(
        events=[EventUsage(event=e) for e in events.values()],
        company_photos=Bucket(),
        abandoned=Bucket(),
        pending_deletion=Bucket(),
        shared_keys=0,
        missing=0,
        measured_at=None,
        last_error=None,
        last_error_at=None,
        unmeasured=0,
    )
    by_event = {eu.event.id: eu for eu in usage.events}
    for entry in per_key.values():
        size = entry["size"]
        missing = entry["error"] == NOT_FOUND
        if entry["checked"] is not None:
            usage.measured_at = (
                entry["checked"]
                if usage.measured_at is None
                else max(usage.measured_at, entry["checked"])
            )
        if size is None:
            usage.unmeasured += 1
        if entry["error"] and entry["error"] != NOT_FOUND and entry["error_at"] is not None:
            if usage.last_error_at is None or entry["error_at"] > usage.last_error_at:
                usage.last_error, usage.last_error_at = entry["error"], entry["error_at"]
        refs = entry["refs"]
        if missing and refs:
            usage.missing += 1
        if entry["pending"]:
            usage.pending_deletion.add(size)
        elif not refs:
            usage.abandoned.add(size)
        else:
            usage.company_photos.add(size)
        event_ids = {eid for eid, _ in refs}
        if len(refs) > 1:
            usage.shared_keys += 1
        for event_id in event_ids:
            eu = by_event.get(event_id)
            if eu is None:
                continue
            if entry["pending"]:
                eu.pending_deletion.add(size)
            elif any(d == "primary" for eid, d in refs if eid == event_id):
                eu.attached.add(size)
            else:
                eu.duplicates.add(size)
            if len(refs) > 1:
                eu.shared += 1
            if missing:
                eu.missing += 1
    return usage


def human_bytes(value: int | None) -> str:
    if value is None:
        return "Unknown"
    size = float(value)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    raise AssertionError("unreachable: the loop returns on TB")


def bucket_bytes(bucket: Bucket) -> str:
    """Known bytes, marked when some objects are still unmeasured (never a false total)."""
    if bucket.objects == 0:
        return "—"
    if bucket.unknown == bucket.objects:
        return "Unknown"
    text = human_bytes(bucket.known_bytes)
    return f"{text} + {bucket.unknown} unmeasured" if bucket.unknown else text
