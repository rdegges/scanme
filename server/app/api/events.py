import uuid
from typing import Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import consent, idempotency
from app.core import events as configuration
from app.core.request_id import get_request_id
from app.database import get_db
from app.deps import CurrentUser, get_current_user, require_role
from app.models import Event, EventCustomField
from app.schemas import (
    ConfigurationChanged,
    ConsentNoticeOut,
    CustomFieldCreate,
    CustomFieldOrder,
    CustomFieldOut,
    CustomFieldPatch,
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
            auto_enrich=body.auto_enrich,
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
    # A retired notice stays assigned until an admin changes the list, but no phone shows it.
    detail.consent_notices = [
        ConsentNoticeOut.model_validate(n)
        for n in await consent.event_notices(db, event_id)
        if n.retired_at is None
    ]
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
    mode = data.pop("consent_mode", None)
    notice_ids = data.pop("consent_notice_ids", None)
    try:
        if mode is not None or notice_ids is not None:
            # Consent settings first (spec CON-2): they lock the chosen notices before the
            # event, the order notice retirement uses. The precondition is checked there,
            # before any write, because a returned 409 commits. They never rewrite a lead's
            # evidence, and a refusal below is raised, so it rolls them back too.
            await consent.set_event_consent(
                db,
                actor=user,
                request_id=request_id,
                event_id=event_id,
                mode=mode,
                notice_ids=notice_ids,
                expected_revision=expected,
            )
            expected = None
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
    except (configuration.EventInvalid, consent.ConsentInvalid) as exc:
        raise HTTPException(422, str(exc)) from exc
    return EventOut.model_validate(event)


@router.put(
    "/{event_id}/custom-fields/order", response_model=list[CustomFieldOut], responses=_CONFLICT
)
async def order_custom_fields(
    event_id: uuid.UUID,
    body: CustomFieldOrder,
    user: CurrentUser = Depends(require_role("admin", "owner")),
    db: AsyncSession = Depends(get_db, scope="function"),
    request_id: str = Depends(get_request_id),
):
    """Save the order of every active question at once (spec FORM-1). `field_ids` must list
    each active question exactly once; the revision precondition is required."""
    try:
        fields = await configuration.reorder_fields(
            db,
            actor=user,
            request_id=request_id,
            event_id=event_id,
            expected_revision=body.expected_revision,
            field_ids=body.field_ids,
        )
    except configuration.EventNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "event not found") from exc
    except configuration.EventChanged as exc:
        return _configuration_changed(exc)
    except configuration.EventInvalid as exc:
        raise HTTPException(422, str(exc)) from exc
    return [CustomFieldOut.model_validate(f) for f in fields]


async def _missing(db: AsyncSession, event_id: uuid.UUID) -> str:
    """Both a missing event (from the lock) and a missing field raise EventNotFound; a portal
    error page needs to know which."""
    exists = (await db.execute(select(Event.id).where(Event.id == event_id))).scalar_one_or_none()
    return "custom field not found" if exists else "event not found"


@router.patch(
    "/{event_id}/custom-fields/{field_id}", response_model=CustomFieldOut, responses=_CONFLICT
)
async def patch_custom_field(
    event_id: uuid.UUID,
    field_id: uuid.UUID,
    body: CustomFieldPatch,
    user: CurrentUser = Depends(require_role("admin", "owner")),
    db: AsyncSession = Depends(get_db, scope="function"),
    request_id: str = Depends(get_request_id),
):
    """Edit a question within the immutable-definition rules (spec FORM-1): label and required
    are free; select options may be appended or reordered, never removed or renamed; key, type,
    and scope never change."""
    data = body.model_dump(exclude_unset=True)
    try:
        field = await configuration.update_field(
            db,
            actor=user,
            request_id=request_id,
            event_id=event_id,
            field_id=field_id,
            expected_revision=data.pop("expected_revision", None),
            label=data.get("label"),
            required=data.get("required"),
            options=data.get("options"),
        )
    except configuration.EventNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, await _missing(db, event_id)) from exc
    except configuration.EventChanged as exc:
        return _configuration_changed(exc)
    except configuration.EventInvalid as exc:
        raise HTTPException(422, str(exc)) from exc
    return CustomFieldOut.model_validate(field)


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
    the field leaves the capture form. Answers that queued phone edits still supply explicitly
    are accepted (spec FORM-2)."""
    try:
        await configuration.retire_field(
            db,
            actor=user,
            request_id=request_id,
            event_id=event_id,
            field_id=field_id,
            expected_revision=expected_revision,
        )
    except configuration.EventNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, await _missing(db, event_id)) from exc
    except configuration.EventChanged as exc:
        return _configuration_changed(exc)


@router.get("/{event_id}/custom-fields", response_model=list[CustomFieldOut])
async def list_custom_fields(
    event_id: uuid.UUID,
    include_retired: bool = Query(default=False),
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """The capture form's questions. `include_retired=true` (owner/admin only) also returns
    retired definitions with `deleted_at`, for the question editor; the default is unchanged."""
    await _get_event(db, event_id)
    if include_retired and user.role not in ("admin", "owner"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "insufficient role for this action")
    filters = [EventCustomField.event_id == event_id]
    if not include_retired:
        filters.append(EventCustomField.deleted_at.is_(None))
    rows = (
        (
            await db.execute(
                select(EventCustomField)
                .where(*filters)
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
    """Add a question, or restore a retired one by the same key (spec FORM-1). Removed fields
    keep their identity and historical answers, so a restore must keep type, scope, and every
    existing option; use a new key for a different definition."""
    try:
        field, _ = await configuration.add_field(
            db,
            actor=user,
            request_id=request_id,
            event_id=event_id,
            expected_revision=body.expected_revision,
            key=body.key,
            label=body.label,
            field_type=body.field_type,
            options=body.options,
            required=body.required,
            scope=body.scope,
            sort_order=body.sort_order,
            changed_fields=list(
                body.model_dump(exclude_unset=True, exclude={"expected_revision"}).keys()
            ),
        )
    except configuration.EventNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "event not found") from exc
    except configuration.EventChanged as exc:
        return _configuration_changed(exc)
    except configuration.EventInvalid as exc:
        raise HTTPException(422, str(exc)) from exc
    except configuration.FieldConflict as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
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
    leaderboard and auto-enrich switches, and active questions with new IDs. Leads, photos,
    retired questions, status, and the campaign name are not copied; consent settings are the
    server defaults.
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
