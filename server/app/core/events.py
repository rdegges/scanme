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
from datetime import date, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import activity
from app.deps import CurrentUser
from app.models import Event, EventCustomField, Lead

METADATA_FIELDS = (
    "name",
    "timezone",
    "starts_at",
    "ends_at",
    "location",
    "description",
    "campaign_name",
    "status",
    "leaderboard_enabled",
)


class EventInvalid(Exception):
    """A refused event change with a user-facing message (422 on the API)."""


def check_timezone(name: str) -> None:
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, TypeError) as exc:
        raise EventInvalid("Enter a valid time zone.") from exc


def calendar_day(value: date | datetime | None, timezone: str) -> date | None:
    """Events run on calendar days; a legacy timezone-aware instant is read in the event's zone."""
    if isinstance(value, datetime):
        return value.astimezone(ZoneInfo(timezone)).date()
    return value

# Consent settings a new event gets from the server (never copied from another event).
DEFAULT_CONSENT_BASIS = "legitimate_interest"
DEFAULT_NOTICE_VERSION = "v1"
# The API gets these from its schemas; the portal form goes through the same core, so they
# are enforced here as well (spec EVT-1 "keep the current limits").
LIMITS = {"name": 200, "location": 200, "campaign_name": 200, "description": 4000, "timezone": 64}
# The messages are shown verbatim on the portal forms and in API 422 bodies, so they are
# sentences about the thing the admin typed, not wire field names.
LABELS = {
    "name": "The event name",
    "location": "The location",
    "campaign_name": "The campaign name",
    "description": "The description",
    "timezone": "The time zone",
}
DATE_ORDER = "The end date cannot be before the start date."


def _check_lengths(values: dict) -> None:
    for field, limit in LIMITS.items():
        value = values.get(field)
        if isinstance(value, str) and len(value) > limit:
            raise EventInvalid(f"{LABELS[field]} must be at most {limit} characters.")
    if "name" in values and not (values["name"] or "").strip():
        raise EventInvalid("Enter an event name.")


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
    """Lock the event row for a configuration change and check the caller's precondition.

    The portal handlers load the event before they lock it (for the 404 and the form), so the
    locked read must refresh that instance: without `populate_existing` SQLAlchemy hands back
    the already-loaded object with a revision a colleague may have moved since."""
    event = (
        await db.execute(
            select(Event)
            .where(Event.id == event_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if event is None:
        raise EventNotFound()
    if expected_revision is not None and expected_revision != event.configuration_revision:
        raise EventChanged(event.configuration_revision)
    return event


def bump(event: Event) -> None:
    """Every successful configuration write moves the revision, precondition or not."""
    event.configuration_revision += 1


async def create(
    db: AsyncSession,
    *,
    actor: CurrentUser,
    request_id: str,
    name: str,
    timezone: str,
    starts_at: date | datetime,
    ends_at: date | datetime | None,
    location: str | None = None,
    description: str | None = None,
    campaign_name: str | None = None,
    leaderboard_enabled: bool = True,
    consent_basis: str | None = None,
    notice_version: str | None = None,
    changed_fields: list[str] | None = None,
) -> Event:
    """Create an event (spec EVT-1); the API and the portal both call this."""
    _check_lengths(
        {
            "name": name,
            "timezone": timezone,
            "location": location,
            "description": description,
            "campaign_name": campaign_name,
        }
    )
    check_timezone(timezone)
    starts = calendar_day(starts_at, timezone)
    ends = calendar_day(ends_at, timezone)
    if ends is not None and ends < starts:
        raise EventInvalid(DATE_ORDER)
    event = Event(
        name=name,
        timezone=timezone,
        starts_at=starts,
        ends_at=ends,
        location=location,
        description=description,
        campaign_name=campaign_name,
        consent_basis=consent_basis or DEFAULT_CONSENT_BASIS,
        notice_version=notice_version or DEFAULT_NOTICE_VERSION,
        leaderboard_enabled=leaderboard_enabled,
        created_by=actor.id,
    )
    db.add(event)
    await db.flush()
    await db.refresh(event)
    # Field names only. The API passes exactly the keys the client sent; the portal passes the
    # form's fields. Without either, record the required three plus whatever was given.
    if changed_fields is None:
        changed_fields = ["name", "timezone", "starts_at"] + [
            key
            for key, value in (
                ("ends_at", ends_at),
                ("location", location),
                ("description", description),
                ("campaign_name", campaign_name),
            )
            if value is not None
        ]
        if not leaderboard_enabled:
            changed_fields.append("leaderboard_enabled")
    await activity.record(
        db,
        actor_id=actor.id,
        action="event.created",
        target_type="event",
        target_id=event.id,
        request_id=request_id,
        changed_fields=changed_fields,
    )
    return event


async def update(
    db: AsyncSession,
    *,
    actor: CurrentUser,
    request_id: str,
    event_id: uuid.UUID,
    expected_revision: int | None,
    changes: dict,
) -> Event:
    """Apply metadata changes under the event lock (spec EVT-1/EVT-3). `changes` holds only
    the fields to set; a null clears an optional field. Raises EventNotFound, EventChanged,
    or EventInvalid. An empty change set changes nothing and records nothing."""
    event = await lock_event(db, event_id, expected_revision=expected_revision)
    data = {k: v for k, v in changes.items() if k in METADATA_FIELDS}
    _check_lengths(data)
    if "timezone" in data:
        check_timezone(data["timezone"])
    for field in ("starts_at", "ends_at"):
        if field in data:
            data[field] = calendar_day(data[field], data.get("timezone", event.timezone))
    starts = data.get("starts_at", event.starts_at)
    ends = data.get("ends_at", event.ends_at)
    if ends is not None and ends < starts:
        raise EventInvalid(DATE_ORDER)
    if "status" in data and data["status"] not in ("active", "archived"):
        raise EventInvalid("Status must be active or archived.")
    for field, value in data.items():
        setattr(event, field, value)
    if data:
        bump(event)
    await db.flush()
    await db.refresh(event)
    if data:
        await activity.record(
            db,
            actor_id=actor.id,
            action="event.updated",
            target_type="event",
            target_id=event.id,
            request_id=request_id,
            changed_fields=data.keys(),
        )
    return event


async def review_counts(db: AsyncSession) -> dict[uuid.UUID, int]:
    """Outstanding review per event in one query, for the events list."""
    rows = await db.execute(
        select(Lead.event_id, func.count())
        .where(Lead.dedup_state == "primary", Lead.needs_review.is_(True))
        .group_by(Lead.event_id)
    )
    return {event_id: count for event_id, count in rows.all()}


async def review_count(db: AsyncSession, event_id: uuid.UUID) -> int:
    """Primary leads still flagged for review: the portal's shortcut into outstanding work."""
    return (
        await db.execute(
            select(func.count()).where(
                Lead.event_id == event_id,
                Lead.dedup_state == "primary",
                Lead.needs_review.is_(True),
            )
        )
    ).scalar_one()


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
    starts_at: date | datetime,
    ends_at: date | datetime | None,
    timezone: str | None,
    campaign_name: str | None,
    consent_basis: str,
    notice_version: str,
    request_id: str,
    changed_fields: list[str] | None = None,
    location: str | None = ...,
    description: str | None = ...,
    leaderboard_enabled: bool | None = None,
) -> tuple[Event, list[EventCustomField]]:
    """Create a new event from `source_id`'s setup in one transaction (spec EVT-2).

    The source is locked and its revision checked so the admin duplicates the setup they
    reviewed. A failure copying any field raises and rolls the whole thing back."""
    source = await lock_event(db, source_id, expected_revision=source_revision)
    # The form pre-fills location, description, and the leaderboard switch from the source and
    # lets the admin change them before creating; an omitted override means "copy".
    final_location = source.location if location is ... else location
    final_description = source.description if description is ... else description
    final_leaderboard = (
        source.leaderboard_enabled if leaderboard_enabled is None else leaderboard_enabled
    )
    zone = timezone or source.timezone
    _check_lengths(
        {
            "name": name,
            "timezone": zone,
            "location": final_location,
            "description": final_description,
            "campaign_name": campaign_name,
        }
    )
    check_timezone(zone)
    starts = calendar_day(starts_at, zone)
    ends = calendar_day(ends_at, zone)
    if ends is not None and ends < starts:
        raise EventInvalid(DATE_ORDER)
    event = Event(
        name=name,
        timezone=zone,
        starts_at=starts,
        ends_at=ends,
        location=final_location,
        description=final_description,
        campaign_name=campaign_name,
        consent_basis=consent_basis,
        notice_version=notice_version,
        leaderboard_enabled=final_leaderboard,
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
