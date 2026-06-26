import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import export
from app.database import get_db
from app.deps import CurrentUser, require_role
from app.models import Event, Lead, LeadCustomValue

router = APIRouter(prefix="/events", tags=["export"])


async def _get_event(db: AsyncSession, event_id: uuid.UUID) -> Event:
    event = (await db.execute(select(Event).where(Event.id == event_id))).scalar_one_or_none()
    if event is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "event not found")
    return event


async def _custom_values_by_lead(db: AsyncSession, event_id: uuid.UUID) -> dict[uuid.UUID, dict]:
    # Collapsing to {key: value} is lossless: event_custom_field has UNIQUE(event_id, key),
    # so a lead can't hold two custom values with the same key.
    rows = (
        await db.execute(
            select(LeadCustomValue.lead_id, LeadCustomValue.key, LeadCustomValue.value)
            .join(Lead, Lead.id == LeadCustomValue.lead_id)
            .where(Lead.event_id == event_id, Lead.dedup_state == "primary")
        )
    ).all()
    out: dict[uuid.UUID, dict] = {}
    for lead_id, key, value in rows:
        out.setdefault(lead_id, {})[key] = value
    return out


@router.get("/{event_id}/export")
async def export_leads(
    event_id: uuid.UUID,
    fmt: str = Query(default="csv", alias="format"),
    user: CurrentUser = Depends(require_role("admin", "owner")),
    db: AsyncSession = Depends(get_db),
):
    """Export an event's leads (BUILD_PLAN §19/§20). `format=csv` → Marketo-template CSV
    (email-gated rows, the booth handoff); `format=json` → the lossless full record of every
    primary lead. Only `dedup_state='primary'` rows export (duplicates are provenance-only).
    Admin/owner only — a bulk PII extract is the event owner's Marketo-handoff action (§19).

    Materializes all rows in memory; fine at booth scale (thousands of leads/event, §12.3).
    Revisit with streaming only if a very large event makes it hot."""
    if fmt not in ("csv", "json"):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "format must be 'csv' or 'json'")
    await _get_event(db, event_id)

    leads = list(
        (
            await db.execute(
                select(Lead)
                .where(Lead.event_id == event_id, Lead.dedup_state == "primary")
                .order_by(Lead.captured_at.asc())
            )
        )
        .scalars()
        .all()
    )
    custom = await _custom_values_by_lead(db, event_id)

    if fmt == "json":
        return {
            "event_id": str(event_id),
            "count": len(leads),
            "leads": [export.lead_to_json(lead, custom.get(lead.id, {})) for lead in leads],
        }

    body = export.to_csv(leads, custom, only_with_email=True)
    return Response(
        content=body,
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="scanme-{event_id}.csv"'},
    )
