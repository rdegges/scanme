"""Transactional attachment/cleanup bookkeeping. Never delete a referenced photo."""

from datetime import timedelta

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.config import settings
from app.core.security import now
from app.models import CaptureImage, Lead


async def lock_image(db, object_key: str) -> CaptureImage:
    # Legacy presigned uploads may predate this registry. The caller checks key ownership.
    upload_expires = now() + timedelta(seconds=settings.upload_url_ttl_seconds)
    await db.execute(
        insert(CaptureImage)
        .values(
            object_key=object_key,
            upload_expires_at=upload_expires,
            delete_after=max(now() + timedelta(days=1), upload_expires + timedelta(minutes=5)),
        )
        .on_conflict_do_nothing()
    )
    image = (
        await db.execute(
            select(CaptureImage).where(CaptureImage.object_key == object_key).with_for_update()
        )
    ).scalar_one()
    if (
        image.deletion_started_at is not None
        or image.deleted_at is not None
        or image.cleanup_id is not None  # deliberately detached: never attach again
        or image.detached_at is not None
    ):
        raise HTTPException(422, "capture_image_expired")
    return image


async def claim_images(db, *, limit: int = 20) -> list[str]:
    """Commit these tombstones BEFORE any external delete. Locks serialize with attachment.

    Once claimed, a key cannot be attached again, including if an S3 thread finishes after
    cancellation/worker shutdown. An interrupted claim becomes retryable in five minutes.
    No network operation runs while holding database locks.
    """
    rows = (
        (
            await db.execute(
                select(CaptureImage)
                .where(CaptureImage.delete_after <= now(), CaptureImage.deleted_at.is_(None))
                .order_by(CaptureImage.delete_after)
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
        )
        .scalars()
        .all()
    )
    keys = []
    for image in rows:
        referenced = (
            await db.execute(
                select(Lead.id).where(Lead.image_object_key == image.object_key).limit(1)
            )
        ).scalar_one_or_none()
        if referenced is not None:
            image.delete_after = None
            continue
        image.deletion_started_at = image.deletion_started_at or now()
        image.delete_after = now() + timedelta(minutes=5)
        keys.append(image.object_key)
    await db.flush()
    return keys


async def finish_delete(db, object_key: str) -> None:
    image = (
        await db.execute(
            select(CaptureImage).where(CaptureImage.object_key == object_key).with_for_update()
        )
    ).scalar_one()
    image.deleted_at = now()
    image.delete_after = None
    await db.flush()
