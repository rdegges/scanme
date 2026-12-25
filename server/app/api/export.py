import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import export
from app.core.request_id import get_request_id
from app.database import DbSession
from app.deps import CurrentUser, require_role
from app.models import Event

router = APIRouter(prefix="/events", tags=["export"])


async def _get_event(db: AsyncSession, event_id: uuid.UUID) -> Event:
    event = (await db.execute(select(Event).where(Event.id == event_id))).scalar_one_or_none()
    if event is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "event not found")
    return event


@router.get("/{event_id}/export")
async def export_leads(
    event_id: uuid.UUID,
    db: DbSession,
    fmt: str = Query(default="csv", alias="format"),
    user: CurrentUser = Depends(require_role("admin", "owner")),
    request_id: str = Depends(get_request_id),
):
    """Export an event's leads (docs/M4_EXPORT.md). `format=csv` → Marketo-template CSV
    (email-gated rows, the booth handoff); `format=json` → the lossless full record of every
    primary lead. Only `dedup_state='primary'` rows export (duplicates are provenance-only).
    Admin/owner only — a bulk PII extract is the event owner's Marketo-handoff action
    (BUILD_PLAN §6.9).

    The generation lives in `core.export.generate_export`, which the portal shares; the response
    carries the actual row count and generation time (`X-Export-Rows`, `X-Export-Generated-At`)
    and the activity history records the same numbers."""
    if fmt not in ("csv", "json"):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "format must be 'csv' or 'json'")
    event = await _get_event(db, event_id)
    result = await export.generate_export(db, event, fmt, actor=user, request_id=request_id)
    return Response(
        content=result.body, media_type=result.media_type, headers=export.export_headers(result)
    )
