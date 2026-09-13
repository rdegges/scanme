import uuid
from typing import Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import activity, idempotency
from app.core import events as configuration
from app.core.request_id import get_request_id
from app.core.security import now
from app.database import get_db
from app.deps import CurrentUser, get_current_user, require_role
from app.models import FIELD_SCOPES, FIELD_TYPES, Event, EventCustomField
from app.schemas import (
    ConfigurationChanged,
    CustomFieldCreate,
    CustomFieldOut,
    EventCreate,
    EventDetail,
    EventDuplicate,
    EventOut,
    EventPatch,
)

router = APIRouter(prefix="/events", tags=["events"])

# Every configuration writer can answer this when a caller's expected_revision is stale.
_CONFLICT = {409: {"model": ConfigurationChanged, "description": "configuration_changed"}}


async def _get_event(db: AsyncSession, event_id: uuid.UUID) -> Event:
    event = (await db.execute(select(Event).where(Event.id == event_id))).scalar_one_or_none()
    if event is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "event not found")
    return event


def _configuration_changed(exc: configuration.EventChanged) -> JSONResponse:
    """Spec EVT-3: a stale precondition performs no mutation and reports the current revision."""
    return JSONResponse(
        {"detail": "configuration_changed", "current_revision": exc.current_revision},
        status_code=status.HTTP_409_CONFLICT,
    )


async def _lock_for_change(db: AsyncSession, event_id: uuid.UUID, expected: int | None) -> Event:
    try:
        return await configuration.lock_event(db, event_id, expected_revision=expected)
    except configuration.EventNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "event not found") from exc


@router.get("", response_model=list[EventOut])
async def list_events(
    status_filter: Literal["active", "archived"] | None = Query(default=None, alias="status"),
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """All events, newest first. `?status=active` (the booth list) or `?status=archived` (Past)."""
    q = select(Event).order_by(Event.starts_at.desc())
    if status_filter is not None:
        q = q.where(Event.status == status_filter)
    return list((await db.execute(q)).scalars().all())


@router.post("", response_model=EventOut, status_code=status.HTTP_201_CREATED)
async def create_event(
    body: EventCreate,
    user: CurrentUser = Depends(require_role("admin", "owner")),
    db: AsyncSession = Depends(get_db, scope="function"),
    request_id: str = Depends(get_request_id),
):
    try:
        event = await configuration.create(
            db,
            actor=user,
            request_id=request_id,
            name=body.name,
            timezone=body.timezone,
            starts_at=body.starts_at,
            ends_at=body.ends_at,
            location=body.location,
            description=body.description,
            campaign_name=body.campaign_name,
            leaderboard_enabled=body.leaderboard_enabled,
            consent_basis=body.consent_basis,
            notice_version=body.notice_version,
            changed_fields=list(body.model_dump(exclude_unset=True).keys()),
        )
    except configuration.EventInvalid as exc:
        raise HTTPException(422, str(exc)) from exc
    return EventOut.model_validate(event)


@router.get("/{event_id}", response_model=EventDetail)
async def get_event(
    event_id: uuid.UUID,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    event = await _get_event(db, event_id)
    fields = (
        (
            await db.execute(
                select(EventCustomField)
                .where(EventCustomField.event_id == event_id, EventCustomField.deleted_at.is_(None))
                .order_by(EventCustomField.sort_order.asc(), EventCustomField.key.asc())
            )
        )
        .scalars()
        .all()
    )
    detail = EventDetail.model_validate(event)
    detail.custom_fields = [CustomFieldOut.model_validate(f) for f in fields]
    return detail


@router.patch("/{event_id}", response_model=EventOut, responses=_CONFLICT)
async def patch_event(
    event_id: uuid.UUID,
    body: EventPatch,
    user: CurrentUser = Depends(require_role("admin", "owner")),
    db: AsyncSession = Depends(get_db, scope="function"),
    request_id: str = Depends(get_request_id),
):
    data = body.model_dump(exclude_unset=True)
    expected = data.pop("expected_revision", None)
    try:
        event = await configuration.update(
            db,
            actor=user,
            request_id=request_id,
            event_id=event_id,
            expected_revision=expected,
            changes=data,
        )
    except configuration.EventNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "event not found") from exc
    except configuration.EventChanged as exc:
        return _configuration_changed(exc)
    except configuration.EventInvalid as exc:
        raise HTTPException(422, str(exc)) from exc
    return EventOut.model_validate(event)


@router.delete(
    "/{event_id}/custom-fields/{field_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=_CONFLICT,
)
async def delete_custom_field(
    event_id: uuid.UUID,
    field_id: uuid.UUID,
    expected_revision: int | None = Query(default=None, ge=1),
    user: CurrentUser = Depends(require_role("admin", "owner")),
    db: AsyncSession = Depends(get_db, scope="function"),
    request_id: str = Depends(get_request_id),
):
    """Soft delete: existing lead values keep their history and the export keeps its column;
    the field stops appearing on the capture form and is rejected on new writes."""
    try:
        event = await _lock_for_change(db, event_id, expected_revision)
    except configuration.EventChanged as exc:
        return _configuration_changed(exc)
    field = (
        await db.execute(
            select(EventCustomField).where(
                EventCustomField.id == field_id,
                EventCustomField.event_id == event_id,
                EventCustomField.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if field is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "custom field not found")
    field.deleted_at = now()
    configuration.bump(event)
    await db.flush()
    await activity.record(
        db,
        actor_id=user.id,
        action="custom_field.retired",
        target_type="custom_field",
        target_id=field.id,
        request_id=request_id,
        changed_fields=["deleted_at"],
    )


@router.get("/{event_id}/custom-fields", response_model=list[CustomFieldOut])
async def list_custom_fields(
    event_id: uuid.UUID,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    await _get_event(db, event_id)
    rows = (
        (
            await db.execute(
                select(EventCustomField)
                .where(EventCustomField.event_id == event_id, EventCustomField.deleted_at.is_(None))
                .order_by(EventCustomField.sort_order.asc(), EventCustomField.key.asc())
            )
        )
        .scalars()
        .all()
    )
    # Build the response inside the handler like every other route: with function-scoped
    # sessions the rows are detached by the time FastAPI would serialize them itself.
    return [CustomFieldOut.model_validate(r) for r in rows]


@router.post(
    "/{event_id}/custom-fields",
    response_model=CustomFieldOut,
    status_code=status.HTTP_201_CREATED,
    responses=_CONFLICT,
)
async def add_custom_field(
    event_id: uuid.UUID,
    body: CustomFieldCreate,
    user: CurrentUser = Depends(require_role("admin", "owner")),
    db: AsyncSession = Depends(get_db, scope="function"),
    request_id: str = Depends(get_request_id),
):
    # Lock first (404 for a missing event beats 422 for a bad body), and serialize additions
    # for an event, including keys without a row to lock yet: a double tap or two admins
    # adding the same key must produce a conflict, not a 500.
    try:
        event = await _lock_for_change(db, event_id, body.expected_revision)
    except configuration.EventChanged as exc:
        return _configuration_changed(exc)
    if body.field_type not in FIELD_TYPES:
        raise HTTPException(422, "invalid field_type")
    if body.scope not in FIELD_SCOPES:
        raise HTTPException(422, "invalid scope")
    if body.field_type in ("single_select", "multi_select") and not body.options:
        raise HTTPException(422, "select fields require options")
    # Removed fields keep their identity and historical answers. Restoring a key must not
    # reinterpret those answers or the values still queued on offline phones.
    field = (
        await db.execute(
            select(EventCustomField).where(
                EventCustomField.event_id == event_id, EventCustomField.key == body.key
            )
        )
    ).scalar_one_or_none()
    if field is not None and field.deleted_at is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "a custom field with this key already exists")
    if field is not None and (
        field.field_type != body.field_type
        or field.scope != body.scope
        or not set(field.options or []).issubset(body.options or [])
    ):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "restoring a custom field must keep its type, scope, and existing options; "
            "use a new key for a different definition",
        )
    restored = field is not None
    if field is None:
        field = EventCustomField(event_id=event_id, key=body.key)
        db.add(field)
    field.label = body.label
    field.field_type = body.field_type
    field.options = body.options
    field.required = body.required
    field.scope = body.scope
    field.sort_order = body.sort_order
    field.deleted_at = None
    configuration.bump(event)
    await db.flush()
    await db.refresh(field)
    await activity.record(
        db,
        actor_id=user.id,
        action="custom_field.restored" if restored else "custom_field.created",
        target_type="custom_field",
        target_id=field.id,
        request_id=request_id,
        changed_fields=body.model_dump(exclude_unset=True, exclude={"expected_revision"}).keys(),
    )
    return CustomFieldOut.model_validate(field)


@router.post(
    "/{event_id}/duplicate",
    response_model=EventDetail,
    status_code=status.HTTP_201_CREATED,
    responses=_CONFLICT,
)
async def duplicate_event(
    event_id: uuid.UUID,
    body: EventDuplicate,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user: CurrentUser = Depends(require_role("admin", "owner")),
    db: AsyncSession = Depends(get_db, scope="function"),
    request_id: str = Depends(get_request_id),
):
    """New event from this one's setup (spec EVT-2): location, description, time zone,
    leaderboard switch, and active questions with new IDs. Leads, photos, retired questions,
    status, and the campaign name are not copied; consent settings are the server defaults.
    All-or-nothing in one transaction. An optional UUID `Idempotency-Key` makes a retried or
    double-submitted request return the first result instead of a second event."""
    receipt = None
    if idempotency_key is not None:
        try:
            key = uuid.UUID(idempotency_key)
        except ValueError as exc:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, "Idempotency-Key must be a UUID"
            ) from exc
        try:
            claimed = await idempotency.claim(db, key, f"{event_id}:{body.model_dump_json()}")
        except idempotency.IdempotencyConflict as exc:
            raise HTTPException(exc.status_code, exc.detail) from exc
        if claimed.is_replay:
            return JSONResponse(claimed.replay_body, status_code=claimed.replay_status)
        receipt = claimed.receipt_id
    try:
        event, fields = await configuration.duplicate(
            db,
            actor=user,
            source_id=event_id,
            source_revision=body.source_revision,
            name=body.name,
            starts_at=body.starts_at,
            ends_at=body.ends_at,
            timezone=body.timezone,
            campaign_name=body.campaign_name,
            consent_basis=configuration.DEFAULT_CONSENT_BASIS,
            notice_version=configuration.DEFAULT_NOTICE_VERSION,
            request_id=request_id,
            changed_fields=[
                k for k in body.model_dump(exclude_unset=True) if k != "source_revision"
            ],
        )
    except configuration.EventNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "event not found") from exc
    except configuration.EventChanged as exc:
        if receipt is not None:
            # The 409 is returned, not raised, so the transaction commits: drop the claim so a
            # retry (or the corrected revision) under the same key is not "in flight" forever.
            await idempotency.release(db, receipt)
        return _configuration_changed(exc)
    except configuration.EventInvalid as exc:
        raise HTTPException(422, str(exc)) from exc
    detail = EventDetail.model_validate(event)
    detail.custom_fields = [CustomFieldOut.model_validate(f) for f in fields]
    if receipt is not None:
        await idempotency.finish(
            db, receipt, status.HTTP_201_CREATED, detail.model_dump(mode="json")
        )
    return detail
