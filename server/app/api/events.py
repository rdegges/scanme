import uuid
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.deps import CurrentUser, get_current_user, require_role
from app.models import FIELD_SCOPES, FIELD_TYPES, Event, EventCustomField
from app.schemas import (
    CustomFieldCreate,
    CustomFieldOut,
    EventCreate,
    EventDetail,
    EventOut,
)

router = APIRouter(prefix="/events", tags=["events"])


async def _get_event(db: AsyncSession, event_id: uuid.UUID) -> Event:
    event = (await db.execute(select(Event).where(Event.id == event_id))).scalar_one_or_none()
    if event is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "event not found")
    return event


@router.get("", response_model=list[EventOut])
async def list_events(
    user: CurrentUser = Depends(get_current_user), db: AsyncSession = Depends(get_db)
):
    rows = (await db.execute(select(Event).order_by(Event.starts_at.desc()))).scalars().all()
    return list(rows)


@router.post("", response_model=EventOut, status_code=status.HTTP_201_CREATED)
async def create_event(
    body: EventCreate,
    user: CurrentUser = Depends(require_role("admin", "owner")),
    db: AsyncSession = Depends(get_db),
):
    try:
        ZoneInfo(body.timezone)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise HTTPException(422, "invalid IANA timezone") from exc

    event = Event(
        name=body.name,
        timezone=body.timezone,
        starts_at=body.starts_at,
        ends_at=body.ends_at or body.starts_at,
        location=body.location,
        consent_basis=body.consent_basis or "legitimate_interest",
        notice_version=body.notice_version or "v1",
        leaderboard_enabled=body.leaderboard_enabled,
        created_by=user.id,
    )
    db.add(event)
    await db.flush()
    await db.refresh(event)
    return EventOut.model_validate(event)


@router.get("/{event_id}", response_model=EventDetail)
async def get_event(
    event_id: uuid.UUID,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    event = await _get_event(db, event_id)
    fields = (
        (
            await db.execute(
                select(EventCustomField)
                .where(EventCustomField.event_id == event_id, EventCustomField.deleted_at.is_(None))
                .order_by(EventCustomField.sort_order.asc())
            )
        )
        .scalars()
        .all()
    )
    detail = EventDetail.model_validate(event)
    detail.custom_fields = [CustomFieldOut.model_validate(f) for f in fields]
    return detail


@router.get("/{event_id}/custom-fields", response_model=list[CustomFieldOut])
async def list_custom_fields(
    event_id: uuid.UUID,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await _get_event(db, event_id)
    rows = (
        (
            await db.execute(
                select(EventCustomField)
                .where(EventCustomField.event_id == event_id, EventCustomField.deleted_at.is_(None))
                .order_by(EventCustomField.sort_order.asc())
            )
        )
        .scalars()
        .all()
    )
    return list(rows)


@router.post(
    "/{event_id}/custom-fields", response_model=CustomFieldOut, status_code=status.HTTP_201_CREATED
)
async def add_custom_field(
    event_id: uuid.UUID,
    body: CustomFieldCreate,
    user: CurrentUser = Depends(require_role("admin", "owner")),
    db: AsyncSession = Depends(get_db),
):
    await _get_event(db, event_id)
    if body.field_type not in FIELD_TYPES:
        raise HTTPException(422, "invalid field_type")
    if body.scope not in FIELD_SCOPES:
        raise HTTPException(422, "invalid scope")
    if body.field_type in ("single_select", "multi_select") and not body.options:
        raise HTTPException(422, "select fields require options")

    field = EventCustomField(
        event_id=event_id,
        key=body.key,
        label=body.label,
        field_type=body.field_type,
        options=body.options,
        required=body.required,
        scope=body.scope,
        sort_order=body.sort_order,
    )
    db.add(field)
    await db.flush()
    await db.refresh(field)
    return CustomFieldOut.model_validate(field)
