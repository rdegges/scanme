import secrets
import uuid
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.deps import CurrentUser, get_tenant_db, require_role, require_tenant
from app.models import FIELD_SCOPES, FIELD_TYPES, Event, EventCustomField, EventMembership
from app.schemas import (
    CustomFieldCreate,
    CustomFieldOut,
    EventCreate,
    EventDetail,
    EventOut,
    JoinResponse,
)

router = APIRouter(prefix="/events", tags=["events"])

_JOIN_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"


def _join_code() -> str:
    return "".join(secrets.choice(_JOIN_ALPHABET) for _ in range(6))


async def _get_event(db: AsyncSession, event_id: uuid.UUID) -> Event:
    event = (await db.execute(select(Event).where(Event.id == event_id))).scalar_one_or_none()
    if event is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "event not found")
    return event


@router.get("", response_model=list[EventOut])
async def list_events(
    user: CurrentUser = Depends(require_tenant), db: AsyncSession = Depends(get_tenant_db)
):
    rows = (await db.execute(select(Event).order_by(Event.starts_at.desc()))).scalars().all()
    return list(rows)


@router.post("", response_model=EventOut, status_code=status.HTTP_201_CREATED)
async def create_event(
    body: EventCreate,
    user: CurrentUser = Depends(require_role("admin", "owner")),
    db: AsyncSession = Depends(get_tenant_db),
):
    try:
        ZoneInfo(body.timezone)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise HTTPException(422, "invalid IANA timezone") from exc

    event = Event(
        tenant_id=user.tenant_id,
        name=body.name,
        timezone=body.timezone,
        starts_at=body.starts_at,
        ends_at=body.ends_at or body.starts_at,
        location=body.location,
        join_code=_join_code(),
        consent_basis=body.consent_basis or "legitimate_interest",
        notice_version=body.notice_version or "v1",
        created_by=user.id,
    )
    db.add(event)
    await db.flush()
    db.add(EventMembership(tenant_id=user.tenant_id, event_id=event.id, user_id=user.id))
    await db.flush()
    await db.refresh(event)
    return EventOut.model_validate(event)


@router.get("/{event_id}", response_model=EventDetail)
async def get_event(
    event_id: uuid.UUID,
    user: CurrentUser = Depends(require_tenant),
    db: AsyncSession = Depends(get_tenant_db),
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


@router.post("/{event_id}/join", response_model=JoinResponse)
async def join_event(
    event_id: uuid.UUID,
    user: CurrentUser = Depends(require_tenant),
    db: AsyncSession = Depends(get_tenant_db),
):
    await _get_event(db, event_id)  # 404 if not in tenant (RLS)
    existing = (
        await db.execute(
            select(EventMembership).where(
                EventMembership.event_id == event_id, EventMembership.user_id == user.id
            )
        )
    ).scalar_one_or_none()
    if existing is None:
        db.add(EventMembership(tenant_id=user.tenant_id, event_id=event_id, user_id=user.id))
        await db.flush()
    return JoinResponse(event_id=event_id, joined=True)


@router.get("/{event_id}/custom-fields", response_model=list[CustomFieldOut])
async def list_custom_fields(
    event_id: uuid.UUID,
    user: CurrentUser = Depends(require_tenant),
    db: AsyncSession = Depends(get_tenant_db),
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
    db: AsyncSession = Depends(get_tenant_db),
):
    await _get_event(db, event_id)
    if body.field_type not in FIELD_TYPES:
        raise HTTPException(422, "invalid field_type")
    if body.scope not in FIELD_SCOPES:
        raise HTTPException(422, "invalid scope")
    if body.field_type in ("single_select", "multi_select") and not body.options:
        raise HTTPException(422, "select fields require options")

    field = EventCustomField(
        tenant_id=user.tenant_id,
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
