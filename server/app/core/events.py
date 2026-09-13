"""Event configuration shared by the native API and the portal (spec EVT-2/EVT-3).

Every metadata or question mutation locks the event row and increments its
`configuration_revision`. Portal saves supply the revision they were built from; a mismatch is
`EventChanged` (409 `configuration_changed`) and performs no mutation. Legacy API callers may
omit the precondition — their successful writes still increment the revision, so a portal form
open at the time will notice.

Duplication copies setup only: location, description, time zone, leaderboard switch, and the
active custom-question definitions (new UUIDs, same keys). Leads, photos, retired fields,
status, capture attribution, activity, and the campaign name are not copied; consent settings
come from the server defaults, not the source. Everything happens in one transaction.
"""

import uuid
from datetime import date

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import activity
from app.deps import CurrentUser
from app.models import Event, EventCustomField

# Consent settings a new event gets from the server (never copied from another event).
DEFAULT_CONSENT_BASIS = "legitimate_interest"
DEFAULT_NOTICE_VERSION = "v1"


class EventChanged(Exception):
    """The caller's expected_revision is stale; carries the current one."""

    def __init__(self, current_revision: int):
        super().__init__(f"event configuration changed (revision {current_revision})")
        self.current_revision = current_revision


class EventNotFound(Exception):
    pass


async def lock_event(
    db: AsyncSession, event_id: uuid.UUID, *, expected_revision: int | None = None
) -> Event:
    """Lock the event row for a configuration change and check the caller's precondition."""
    event = (
        await db.execute(select(Event).where(Event.id == event_id).with_for_update())
    ).scalar_one_or_none()
    if event is None:
        raise EventNotFound()
    if expected_revision is not None and expected_revision != event.configuration_revision:
        raise EventChanged(event.configuration_revision)
    return event


def bump(event: Event) -> None:
    """Every successful configuration write moves the revision, precondition or not."""
    event.configuration_revision += 1


async def active_fields(db: AsyncSession, event_id: uuid.UUID) -> list[EventCustomField]:
    return list(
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


async def duplicate(
    db: AsyncSession,
    *,
    actor: CurrentUser,
    source_id: uuid.UUID,
    source_revision: int,
    name: str,
    starts_at: date,
    ends_at: date | None,
    timezone: str | None,
    campaign_name: str | None,
    consent_basis: str,
    notice_version: str,
    request_id: str,
    changed_fields: list[str] | None = None,
) -> tuple[Event, list[EventCustomField]]:
    """Create a new event from `source_id`'s setup in one transaction (spec EVT-2).

    The source is locked and its revision checked so the admin duplicates the setup they
    reviewed. A failure copying any field raises and rolls the whole thing back."""
    source = await lock_event(db, source_id, expected_revision=source_revision)
    event = Event(
        name=name,
        timezone=timezone or source.timezone,
        starts_at=starts_at,
        ends_at=ends_at,
        location=source.location,
        description=source.description,
        campaign_name=campaign_name,
        consent_basis=consent_basis,
        notice_version=notice_version,
        leaderboard_enabled=source.leaderboard_enabled,
        created_by=actor.id,
    )
    db.add(event)
    await db.flush()
    copies: list[EventCustomField] = []
    for field in await active_fields(db, source.id):
        copy = EventCustomField(
            event_id=event.id,
            key=field.key,
            label=field.label,
            field_type=field.field_type,
            options=list(field.options) if field.options is not None else None,
            required=field.required,
            scope=field.scope,
            sort_order=field.sort_order,
        )
        db.add(copy)
        copies.append(copy)
    await db.flush()
    await db.refresh(event)
    await activity.record(
        db,
        actor_id=actor.id,
        action="event.duplicated",
        target_type="event",
        target_id=event.id,
        request_id=request_id,
        changed_fields=changed_fields if changed_fields is not None else ["name", "starts_at"],
        counts={"custom_fields": len(copies)},
    )
    return event, copies
