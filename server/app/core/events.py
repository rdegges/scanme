"""Event configuration shared by the native API and the portal (spec EVT-2/EVT-3).

Every metadata or question mutation locks the event row and increments its
`configuration_revision`. Portal saves supply the revision they were built from; a mismatch is
`EventChanged` (409 `configuration_changed`) and performs no mutation. Legacy API callers may
omit the precondition — their successful writes still increment the revision, so a portal form
open at the time will notice.

Duplication copies setup only: location, description, time zone, the leaderboard and
auto-enrich switches, and the active custom-question definitions (new UUIDs, same keys). Leads,
photos, retired fields, status, capture attribution, activity, and the campaign name are not
copied; consent settings come from the server defaults, not the source. Everything happens in
one transaction.
"""

import unicodedata
import uuid
from datetime import date, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core import activity
from app.core.security import now
from app.deps import CurrentUser
from app.models import FIELD_SCOPES, FIELD_TYPES, Event, EventCustomField, Lead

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
    "auto_enrich",
)


class EventInvalid(Exception):
    """A refused event change with a user-facing message (422 on the API)."""


class FieldConflict(Exception):
    """A question key already exists, or a restore would change an immutable definition (409)."""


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
CAMPAIGN_FROM_PROGRAM = "The campaign comes from the Marketo program."


def program_campaign(event: Event) -> str | None:
    """The program's name when it is the event's campaign: Marketo is on, a program is set, and
    a passing Check read its name (a new program id clears the name until the next pass)."""
    if settings.marketo_provider == "disabled" or event.marketo_program_id is None:
        return None
    return event.marketo_program_name or None


def campaign_for(event: Event) -> str | None:
    """The event's campaign, for every output that names it (the API, the portal, the export).

    Each Marketo program is one campaign, so with a program set and Checked the campaign is the
    program's name. Until a Check passes for that program there is no name, and the stored text
    stays the campaign. With Marketo disabled the stored text is the campaign, as before."""
    return program_campaign(event) or event.campaign_name


def sfdc_campaign_name(event: Event) -> str | None:
    """The SFDC campaign linked to the program, to show next to the campaign only where its
    name differs. None when no campaign is linked: Marketo often links one only later."""
    program = program_campaign(event)
    if program is None or event.marketo_sfdc_campaign_id is None:
        return None
    name = event.marketo_sfdc_campaign_name
    return name if name and name != program else None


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
    auto_enrich: bool = False,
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
        auto_enrich=auto_enrich,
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
        if auto_enrich:
            changed_fields.append("auto_enrich")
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
    if "campaign_name" in data and (program := program_campaign(event)) is not None:
        # Sending back the campaign the event shows is not an edit (the portal form sends every
        # field). The stored text is kept for when the program goes.
        if (data["campaign_name"] or "").strip() != program.strip():
            raise EventInvalid(CAMPAIGN_FROM_PROGRAM)
        del data["campaign_name"]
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
    auto_enrich: bool | None = None,
) -> tuple[Event, list[EventCustomField]]:
    """Create a new event from `source_id`'s setup in one transaction (spec EVT-2).

    The source is locked and its revision checked so the admin duplicates the setup they
    reviewed. A failure copying any field raises and rolls the whole thing back."""
    source = await lock_event(db, source_id, expected_revision=source_revision)
    # The form pre-fills location, description, and the leaderboard switch from the source and
    # lets the admin change them before creating; an omitted override means "copy". The
    # auto-enrich switch follows the same rule.
    final_location = source.location if location is ... else location
    final_description = source.description if description is ... else description
    final_leaderboard = (
        source.leaderboard_enabled if leaderboard_enabled is None else leaderboard_enabled
    )
    final_auto_enrich = source.auto_enrich if auto_enrich is None else auto_enrich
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
        auto_enrich=final_auto_enrich,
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


# --- questions (spec FORM-1) --------------------------------------------------------------- #

MAX_LABEL = 120
MAX_KEY = 80
MAX_OPTIONS = 50
MAX_OPTION = 120
MAX_ACTIVE_QUESTIONS = 40  # keeps the capture form and the correction form usable

# The same table the ScanmeKit checks assert (ios/ScanmeKit/Sources/ScanmeKitChecks/main.swift), so
# a drift between the two slug rules fails on whichever side changed.
SLUG_EXAMPLES = (
    ("Budget (USD)", "budget_usd"),
    ("Café  Größe?", "cafe_grosse"),
    ("  Interest --- level  ", "interest_level"),
    ("東京 booth #2", "booth_2"),
    ("ﬁne print", "fine_print"),  # case folding expands the ligature on both sides
    ("x" * 90, "x" * 80),
)


def slug(label: str) -> str:
    """The iOS `CustomFieldKey.slug` convention: fold diacritics and case (ß -> ss), keep ASCII
    letters and digits, join words with single underscores, at most 80 characters
    ("Budget (USD)" -> "budget_usd"). Exports and the leaderboard read this key, so the phone
    and the portal must derive the same one from the same label."""
    # NFD, not NFKD: the phone's diacritic folding leaves full-width forms alone (case folding,
    # on both sides, is what expands ligatures such as "ﬁ").
    folded = "".join(
        ch for ch in unicodedata.normalize("NFD", label) if not unicodedata.combining(ch)
    ).casefold()
    out: list[str] = []
    pending = False
    for ch in folded:
        if ch.isascii() and (ch.isalpha() or ch.isdigit()):
            if pending and out:
                out.append("_")
            pending = False
            out.append(ch)
        else:
            pending = True
    return "".join(out)[:MAX_KEY]


def _clean_label(label: str) -> str:
    """Trim, bound, and refuse control characters (a NUL byte would 500 in Postgres)."""
    text_label = (label or "").strip()
    if any(ch < " " or ch == "\x7f" for ch in text_label):
        raise EventInvalid("The question text cannot contain control characters.")
    if not 1 <= len(text_label) <= MAX_LABEL:
        raise EventInvalid(f"Enter a question of 1 to {MAX_LABEL} characters.")
    return text_label


def _clean_options(options: list[str] | None, *, field_type: str) -> list[str] | None:
    if options is None:
        return None
    cleaned = [str(o).strip() for o in options]
    if any(not o for o in cleaned):
        raise EventInvalid("Every option needs some text.")
    if any(unicodedata.category(ch) in ("Cc", "Cf") for o in cleaned for ch in o):
        raise EventInvalid("Options cannot contain control characters.")
    if len(cleaned) > MAX_OPTIONS:
        raise EventInvalid(f"A question can have at most {MAX_OPTIONS} options.")
    if any(len(o) > MAX_OPTION for o in cleaned):
        raise EventInvalid(f"Each option must be at most {MAX_OPTION} characters.")
    if len(set(cleaned)) != len(cleaned):
        raise EventInvalid("Options must be distinct.")
    if field_type == "multi_select" and any("," in o for o in cleaned):
        # The current iOS multi-select encoding joins selections with commas.
        raise EventInvalid(
            "Multiple-choice options cannot contain commas; the phone joins selections with commas."
        )
    return cleaned


async def add_field(
    db: AsyncSession,
    *,
    actor: CurrentUser,
    request_id: str,
    event_id: uuid.UUID,
    expected_revision: int | None,
    key: str,
    label: str,
    field_type: str,
    options: list[str] | None,
    required: bool,
    scope: str,
    sort_order: int,
    changed_fields: list[str] | None = None,
) -> tuple[EventCustomField, bool]:
    """Add a question, or restore a retired one by the same key (spec FORM-1).

    Locks the event first, so two admins adding the same key serialize and the second sees a
    conflict, not a 500. A restore keeps the retired definition's identity: same UUID, key,
    type, and scope, and it must preserve every old select option, so historical answers keep
    their meaning. Returns (field, restored)."""
    event = await lock_event(db, event_id, expected_revision=expected_revision)
    if field_type not in FIELD_TYPES:
        raise EventInvalid("Choose a valid answer type.")
    if scope not in FIELD_SCOPES:
        raise EventInvalid("Choose a valid scope.")
    is_select = field_type in ("single_select", "multi_select")
    if is_select and not options:
        raise EventInvalid("Choice questions need at least one option.")
    options = _clean_options(options or None, field_type=field_type) if is_select else options
    label = _clean_label(label)
    field = (
        await db.execute(
            select(EventCustomField).where(
                EventCustomField.event_id == event_id, EventCustomField.key == key
            )
        )
    ).scalar_one_or_none()
    if field is not None and field.deleted_at is None:
        raise FieldConflict(f"A question with the key {key} already exists.")
    if field is not None and (
        field.field_type != field_type
        or field.scope != scope
        or not {o.strip() for o in field.options or []}.issubset(options or [])
    ):
        raise FieldConflict(
            "This wording matches a retired question with a different type, scope, or options; "
            "use different wording, or restore it from the Retired list."
        )
    if not is_select and options:
        # Options on a text, number, or boolean question would be stored but never shown, and
        # the editor could never change them ("only select questions have options"). Checked
        # after the restore rules so a type change on a retired key reports the real conflict.
        raise EventInvalid("Only choice questions have options.")
    if not is_select:
        options = None
    restored = field is not None
    active_count = (
        await db.execute(
            select(func.count()).where(
                EventCustomField.event_id == event_id, EventCustomField.deleted_at.is_(None)
            )
        )
    ).scalar_one()
    if active_count >= MAX_ACTIVE_QUESTIONS:
        raise EventInvalid(
            f"An event can have at most {MAX_ACTIVE_QUESTIONS} active questions; retire one first."
        )
    if field is None:
        field = EventCustomField(event_id=event_id, key=key)
        db.add(field)
    field.label = label
    field.field_type = field_type
    field.options = options
    field.required = required
    field.scope = scope
    field.sort_order = sort_order
    field.deleted_at = None
    bump(event)
    await db.flush()
    await db.refresh(field)
    await activity.record(
        db,
        actor_id=actor.id,
        action="custom_field.restored" if restored else "custom_field.created",
        target_type="custom_field",
        target_id=field.id,
        request_id=request_id,
        changed_fields=changed_fields
        if changed_fields is not None
        else ["key", "label", "field_type", "required", "scope", "sort_order"]
        + (["options"] if options is not None else []),
    )
    return field, restored


def next_sort_order(fields) -> int:
    """Append after the last question even when phones left gaps in the sort orders."""
    return max((f.sort_order for f in fields), default=-1) + 1


async def restore_field(
    db: AsyncSession,
    *,
    actor: CurrentUser,
    request_id: str,
    event_id: uuid.UUID,
    field_id: uuid.UUID,
    expected_revision: int | None,
) -> EventCustomField:
    """Bring a retired question back onto the form, last in the order, with the definition it
    had (spec FORM-1 "Restore": same UUID, key, type, scope, and options). An active or unknown
    id is not found."""
    await lock_event(db, event_id, expected_revision=expected_revision)
    retired = (
        await db.execute(
            select(EventCustomField).where(
                EventCustomField.id == field_id,
                EventCustomField.event_id == event_id,
                EventCustomField.deleted_at.is_not(None),
            )
        )
    ).scalar_one_or_none()
    if retired is None:
        raise EventNotFound()
    field, _ = await add_field(
        db,
        actor=actor,
        request_id=request_id,
        event_id=event_id,
        expected_revision=expected_revision,
        key=retired.key,
        label=retired.label,
        field_type=retired.field_type,
        options=retired.options,
        required=retired.required,
        scope=retired.scope,
        sort_order=next_sort_order(await active_fields(db, event_id)),
        changed_fields=["deleted_at"],
    )
    return field


async def retire_field(
    db: AsyncSession,
    *,
    actor: CurrentUser,
    request_id: str,
    event_id: uuid.UUID,
    field_id: uuid.UUID,
    expected_revision: int | None,
) -> EventCustomField:
    """Soft-retire a question: existing answers keep their history and the export keeps its
    column; the question stops appearing on the capture form (spec FORM-1 "Retire"). Answers
    that queued phone edits still supply explicitly are accepted (spec FORM-2)."""
    event = await lock_event(db, event_id, expected_revision=expected_revision)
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
        raise EventNotFound()
    field.deleted_at = now()
    bump(event)
    await db.flush()
    await activity.record(
        db,
        actor_id=actor.id,
        action="custom_field.retired",
        target_type="custom_field",
        target_id=field.id,
        request_id=request_id,
        changed_fields=["deleted_at"],
    )
    return field


async def update_field(
    db: AsyncSession,
    *,
    actor: CurrentUser,
    request_id: str,
    event_id: uuid.UUID,
    field_id: uuid.UUID,
    expected_revision: int | None,
    label: str | None = None,
    required: bool | None = None,
    options: list[str] | None = None,
) -> EventCustomField:
    """Edit a question within the immutable-definition rules: label and required are free;
    options may be appended or reordered, never removed or renamed; key, type, and scope never
    change (use a new key for a different meaning). Locks the event and moves its revision."""
    event = await lock_event(db, event_id, expected_revision=expected_revision)
    field = (
        await db.execute(
            select(EventCustomField).where(
                EventCustomField.id == field_id,
                EventCustomField.event_id == event_id,
                EventCustomField.deleted_at.is_(None),  # retired: restore first, then edit
            )
        )
    ).scalar_one_or_none()
    if field is None:
        raise EventNotFound()
    # Validate the whole edit before touching the row: a portal handler renders a refused edit
    # as a normal 422 page, so anything assigned before the refusal would still be committed.
    text_label = _clean_label(label) if label is not None else None
    new_options: list[str] | None = None
    if options is not None:
        if field.field_type not in ("single_select", "multi_select"):
            raise EventInvalid("Only choice questions have options.")
        new_options = _clean_options(options, field_type=field.field_type) or []
        if not new_options:
            raise EventInvalid("Choice questions need at least one option.")
        old = list(field.options or [])
        # Compare trimmed: a legacy option stored with stray spaces is the same option.
        missing = [o for o in old if o.strip() not in new_options]
        if missing:
            raise EventInvalid(
                "Existing options cannot be removed or renamed (missing: "
                + ", ".join(repr(o) for o in missing)
                + "). Add or reorder options only."
            )
    changed: list[str] = []
    if text_label is not None and text_label != field.label:
        field.label = text_label
        changed.append("label")
    if required is not None and required != field.required:
        field.required = required
        changed.append("required")
    if new_options is not None and new_options != list(field.options or []):
        field.options = new_options
        changed.append("options")
    if changed:
        bump(event)
        await db.flush()
        await db.refresh(field)
        await activity.record(
            db,
            actor_id=actor.id,
            action="custom_field.updated",
            target_type="custom_field",
            target_id=field.id,
            request_id=request_id,
            changed_fields=changed,
        )
    return field


async def reorder_fields(
    db: AsyncSession,
    *,
    actor: CurrentUser,
    request_id: str,
    event_id: uuid.UUID,
    expected_revision: int,
    field_ids: list[uuid.UUID],
) -> list[EventCustomField]:
    """Save the complete order of active questions atomically under the event revision."""
    event = await lock_event(db, event_id, expected_revision=expected_revision)
    fields = await active_fields(db, event_id)
    current = {f.id for f in fields}
    if len(field_ids) != len(set(field_ids)) or set(field_ids) != current:
        raise EventInvalid("The new order must list every active question exactly once.")
    by_id = {f.id: f for f in fields}
    changed = False
    for position, fid in enumerate(field_ids):
        if by_id[fid].sort_order != position:
            by_id[fid].sort_order = position
            changed = True
    if changed:
        bump(event)
        await db.flush()
        await activity.record(
            db,
            actor_id=actor.id,
            action="custom_field.reordered",
            target_type="event",
            target_id=event.id,
            request_id=request_id,
            changed_fields=["sort_order"],
            counts={"custom_fields": len(field_ids)},
        )
    return [by_id[fid] for fid in field_ids]
