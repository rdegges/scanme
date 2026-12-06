"""Lead review, correction, deletion, listing, and export (spec LEAD-1 / EXP-1).

One set of operations for both transports: `/v1/leads` (phones, any teammate) and the portal
(admins). Corrections lock the lead row, check the caller's `expected_updated_at` when it sends
one, apply the change, and move `updated_at` to a strictly later instant themselves. The column's
`onupdate` cannot be relied on: an answer-only edit touches child rows and would leave the parent
unchanged, so a colleague's stale save would pass its precondition and replace those answers.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
import uuid
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import delete, func, or_, select, tuple_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import activity, consent, marketo_sync
from app.core.capture_images import lock_image
from app.core.extraction import review_reasons
from app.core.lead_views import custom_values_by_lead
from app.core.qualifiers import missing_required
from app.core.security import now
from app.deps import CurrentUser
from app.models import Event, EventCustomField, Lead, LeadCustomValue

ADMINS = ("admin", "owner")

# Core contact fields a correction may change; the API schema and the portal form agree on it.
CORE_FIELDS = (
    "email",
    "first_name",
    "last_name",
    "company",
    "job_title",
    "phone_raw",
    "country",
    "linkedin_url",
    "notes",
    "hot_flag",
    "needs_review",
)
REVIEW_POLICY_FIELDS = frozenset({"email", "last_name", "company"})
# Lead columns the extraction worker writes (app/worker.py _FIELD_MAP); a test keeps them equal.
EXTRACTION_FIELDS = frozenset(
    {
        "email",
        "first_name",
        "last_name",
        "full_name_raw",
        "company",
        "job_title",
        "country",
        "phone_raw",
    }
)
# Column widths (app/models.py Lead); a longer value is a refusal, never a database error.
LIMITS = {
    "email": 320,
    "first_name": 120,
    "last_name": 120,
    "company": 200,
    "job_title": 200,
    "phone_raw": 64,
    "country": 80,
    "linkedin_url": 300,
    "notes": 10_000,
}
LABELS = {
    "email": "The email",
    "first_name": "The first name",
    "last_name": "The last name",
    "company": "The company",
    "job_title": "The job title",
    "phone_raw": "The phone number",
    "country": "The country",
    "linkedin_url": "The LinkedIn URL",
    "notes": "The notes",
}
SOURCES = ("manual", "qr", "photo")
PAGE_DEFAULT = 50
PAGE_MAX = 100
MIN_YEAR, MAX_YEAR = 1970, 2100  # capture dates and cursors outside this are not real inputs
SEARCH_MAX = 200
MAX_ANSWER = 4000


class LeadNotFound(Exception):
    pass


class LeadChanged(Exception):
    """The caller's `expected_updated_at` is not the row's: someone saved since (409)."""

    def __init__(self, current_updated_at: datetime):
        super().__init__("lead_changed")
        self.current_updated_at = current_updated_at


class LeadInvalid(Exception):
    """A refused correction with a user-facing sentence (422)."""


class EmailTaken(LeadInvalid):
    """Another primary lead in the event already uses that email (409)."""


class EmailRace(EmailTaken):
    """The same, discovered by the unique index because two saves crossed: the transaction is
    failed and the caller must not render with this session (409 without a form re-render)."""


def scorable(email, first_name, last_name, full_name_raw, company) -> bool:
    has_name = bool((first_name and last_name) or full_name_raw)
    return bool(email) or (has_name and bool(company))


def needs_review_without_extraction(email, last_name, company) -> bool:
    """The extraction worker's missing-field policy, for a lead with no image (manual or QR).
    No AI confidence exists here, so the threshold check is a no-op."""
    return bool(
        review_reasons(
            email=email, last_name=last_name, company=company, overall_confidence=1.0, threshold=1.0
        )
    )


def answer_fits(value) -> bool:
    """Stored answers are text-sized: a string, or a list of strings, each within MAX_ANSWER."""
    if isinstance(value, str):
        return len(value) <= MAX_ANSWER
    if isinstance(value, list):
        return all(not isinstance(v, str) or len(v) <= MAX_ANSWER for v in value) and len(
            value
        ) <= 200
    return True


def iso(value: datetime) -> str:
    """`updated_at` as the API serializes it (UTC, "Z"), so a form value round-trips exactly."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


async def touch(db: AsyncSession, lead: Lead) -> None:
    """Move `updated_at` to a strictly later instant than the row holds, so a precondition read
    before this write can never match after it, even when two clocks agree to the microsecond.

    Flushes first and re-reads the column: an autoflush earlier in the transaction may already
    have run the column's `onupdate` and expired the attribute, and an expired read would be a
    lazy load (not possible on an async session)."""
    await db.flush()
    await db.refresh(lead, attribute_names=["updated_at"])
    current = lead.updated_at
    later = now()
    if current is not None:
        if current.tzinfo is None:
            current = current.replace(tzinfo=UTC)
        if later <= current:
            later = current + timedelta(microseconds=1)
    lead.updated_at = later
    await db.flush()


async def lock_lead(
    db: AsyncSession, lead_id: uuid.UUID, *, expected_updated_at: datetime | None = None
) -> Lead:
    """Lock the lead row for a change and check the caller's precondition (full precision)."""
    lead = (
        await db.execute(
            select(Lead)
            .where(Lead.id == lead_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if lead is None:
        raise LeadNotFound()
    if expected_updated_at is not None:
        expected = expected_updated_at
        if expected.tzinfo is None:
            expected = expected.replace(tzinfo=UTC)
        if expected != lead.updated_at:
            raise LeadChanged(lead.updated_at)
    return lead


async def custom_field_keys(
    db: AsyncSession,
    event_id: uuid.UUID,
    field_ids: set[uuid.UUID],
    *,
    include_deleted: bool = False,
) -> dict[uuid.UUID, str]:
    """Server-side key lookup for the supplied field ids; unknown or cross-event ids refuse."""
    if not field_ids:
        return {}
    q = select(EventCustomField.id, EventCustomField.key).where(
        EventCustomField.event_id == event_id, EventCustomField.id.in_(list(field_ids))
    )
    if not include_deleted:
        q = q.where(EventCustomField.deleted_at.is_(None))
    rows = dict((await db.execute(q)).all())
    unknown = field_ids - set(rows)
    if unknown:
        raise LeadInvalid(
            "unknown custom field id(s) for this event: "
            + ", ".join(sorted(str(u) for u in unknown))
        )
    return rows


async def correct(
    db: AsyncSession,
    *,
    actor: CurrentUser,
    request_id: str,
    lead_id: uuid.UUID,
    expected_updated_at: datetime | None,
    changes: dict[str, Any],
    custom_values: list[dict] | None,
) -> Lead:
    """Apply a field-level correction (spec LEAD-1). `changes` holds only the core fields the
    caller means to change (an explicit None clears); `custom_values` replaces the active answer
    set wholesale and updates any retired answers it names explicitly (spec FORM-2)."""
    lead = await lock_lead(db, lead_id, expected_updated_at=expected_updated_at)
    unknown = set(changes) - set(CORE_FIELDS)
    if unknown:
        raise LeadInvalid("unknown field(s): " + ", ".join(sorted(unknown)))
    for flag in ("hot_flag", "needs_review"):
        if flag in changes and changes[flag] is None:
            raise LeadInvalid(f"{flag} cannot be null")
    for name, limit in LIMITS.items():
        value = changes.get(name)
        if isinstance(value, str) and len(value) > limit:
            raise LeadInvalid(f"{LABELS[name]} must be at most {limit} characters.")
    for cv in custom_values or ():
        if not answer_fits(cv.get("value")):
            raise LeadInvalid(f"An answer must be at most {MAX_ANSWER} characters.")
    missing_answers = await missing_required(
        db,
        lead.event_id,
        lead_id=lead.id,
        values=(
            {cv["field_id"]: cv["value"] for cv in custom_values}
            if custom_values is not None
            else None
        ),
    )
    if changes.get("email"):
        changes["email"] = str(changes["email"]).lower()
        taken = (
            await db.execute(
                select(Lead.id).where(
                    Lead.event_id == lead.event_id,
                    Lead.id != lead.id,
                    Lead.dedup_state == "primary",
                    func.lower(Lead.email) == changes["email"],
                )
            )
        ).first()
        if taken is not None:
            raise EmailTaken("Another lead in this event already uses that email.")
    # Every read happens before the first assignment: a dirty email must not be autoflushed
    # into a unique-index failure by a later SELECT.
    deduped: dict = {}
    keys: dict = {}
    if custom_values is not None:
        # Last-wins de-dupe by field_id so a repeated id cannot violate the unique constraint;
        # the key is looked up server-side, never taken from the client.
        deduped = {cv["field_id"]: cv for cv in custom_values}
        # Known same-event fields only, retired ones included: a queued edit from a phone that
        # still shows a since-retired question may update that answer explicitly (spec FORM-2).
        keys = await custom_field_keys(db, lead.event_id, set(deduped), include_deleted=True)
    # A save that changes nothing is not a correction: no new updated_at (which would invalidate
    # every other open form), no stolen last-editor attribution, no activity row. The one
    # exception covers only the fields the extraction worker writes: an explicit clear of such a
    # field on a photo lead, when the rep does not own it yet. Its stored value may be empty only
    # because extraction has not landed, so the clear must claim the field to keep the worker's
    # merge from filling it. Clearing any other field (notes, linkedin_url) stays a no-op.
    claims_clear = lead.image_object_key is not None and any(
        value is None and name in EXTRACTION_FIELDS and name not in (lead.edited_fields or [])
        for name, value in changes.items()
    )
    unchanged_fields = not claims_clear and all(
        getattr(lead, name) == value for name, value in changes.items()
    )
    if unchanged_fields and (custom_values is None or await _same_answers(db, lead, deduped)):
        return lead
    # A queued edit that clears review without the (possibly newly) required answers still
    # saves its other changes; review simply stays on and the response says so (spec FORM-2).
    lead.edited_fields = sorted(set(lead.edited_fields or []) | set(changes))
    old_email = lead.email
    for name, value in changes.items():
        setattr(lead, name, value)
    lead.updated_by = actor.id
    lead.scorable = scorable(
        lead.email, lead.first_name, lead.last_name, lead.full_name_raw, lead.company
    )
    # A manual/QR lead has no extraction job to maintain its flag, so re-derive it when one of
    # the fields the policy reads changes. An explicit needs_review in the same request wins,
    # and an edit that touches none of those fields (notes, hot flag) leaves a rep's deliberate
    # clear alone instead of silently re-flagging the lead.
    if (
        lead.image_object_key is None
        and "needs_review" not in changes
        and set(changes) & REVIEW_POLICY_FIELDS
    ):
        lead.needs_review = needs_review_without_extraction(
            lead.email, lead.last_name, lead.company
        )
    if missing_answers:
        lead.needs_review = True
    custom_count: int | None = None
    try:
        if custom_values is not None:
            custom_count = len(deduped)
            # The active lead-scope answer set is replaced wholesale; retired answers and
            # event-scope answers that were not supplied stay (the phone and the portal form
            # only ever show lead-scope questions).
            live_ids = select(EventCustomField.id).where(
                EventCustomField.event_id == lead.event_id,
                EventCustomField.deleted_at.is_(None),
                EventCustomField.scope == "lead",
            )
            await db.execute(
                delete(LeadCustomValue).where(
                    LeadCustomValue.lead_id == lead.id,
                    LeadCustomValue.event_custom_field_id.in_(live_ids),
                )
            )
            await db.execute(
                delete(LeadCustomValue).where(
                    LeadCustomValue.lead_id == lead.id,
                    LeadCustomValue.event_custom_field_id.in_(list(deduped)),
                )
            )
            for field_id, cv in deduped.items():
                db.add(
                    LeadCustomValue(
                        lead_id=lead.id,
                        event_custom_field_id=field_id,
                        key=keys[field_id],
                        value=cv["value"],
                    )
                )
        # Every material change moves the parent, answer-only edits included.
        await touch(db, lead)
        # An email change moves the lead between consent groups (spec CON-6): both re-check.
        # Any difference marks both: Postgres, not Python, decides which emails share a group.
        if "email" in changes and old_email != lead.email:
            await consent.mark_group_reevaluate(
                db, lead.event_id, *(e for e in (old_email, lead.email) if e)
            )
    except IntegrityError as exc:
        if "uq_lead_event_email" in str(exc.orig):
            raise EmailRace("Another lead in this event already uses that email.") from exc
        raise
    await db.refresh(lead)
    # An administrator's correction is administration history; a rep's booth edit is capture
    # and stays out of it. Field names and a count only: the values are attendee data.
    if actor.role in ADMINS and (changes or custom_values is not None):
        await activity.record(
            db,
            actor_id=actor.id,
            action="lead.corrected",
            target_type="lead",
            target_id=lead.id,
            request_id=request_id,
            changed_fields=set(changes)
            | ({"custom_values"} if custom_values is not None else set()),
            counts={"custom_values": custom_count} if custom_count is not None else None,
        )
    return lead


async def _same_answers(db: AsyncSession, lead: Lead, deduped: dict) -> bool:
    """Whether the supplied answer set equals what the lead already holds for the active
    lead-scope questions (the set a save replaces) plus any retired answers it names."""
    live_ids = set(
        (
            await db.execute(
                select(EventCustomField.id).where(
                    EventCustomField.event_id == lead.event_id,
                    EventCustomField.deleted_at.is_(None),
                    EventCustomField.scope == "lead",
                )
            )
        ).scalars()
    )
    stored = {
        cv.event_custom_field_id: cv.value
        for cv in (await custom_values_by_lead(db, [lead.id])).get(lead.id, [])
    }
    current = {fid: v for fid, v in stored.items() if fid in live_ids or fid in deduped}
    supplied = {fid: cv["value"] for fid, cv in deduped.items()}
    return current == supplied


async def remove(db: AsyncSession, *, actor: CurrentUser, request_id: str, lead: Lead) -> None:
    """Delete one lead (the capturer or an admin). Its original photo, if any, is fenced so a
    still-valid signed PUT cannot recreate the object after the final delete, unless another
    lead still references the same object (a duplicate record): then it stays attached.

    Locks in the total order (spec MKT-4): the lead (re-read; the caller's copy only passed
    the permission check), its photo, then its Marketo sync row and person, which go with it.
    Raises LeadNotFound when a concurrent delete got there first."""
    lead = await lock_lead(db, lead.id)
    if lead.image_object_key:
        image = await lock_image(db, lead.image_object_key)
        still_referenced = (
            await db.execute(
                select(Lead.id).where(
                    Lead.image_object_key == lead.image_object_key, Lead.id != lead.id
                ).limit(1)
            )
        ).scalar_one_or_none()
        if still_referenced is None:
            image.delete_after = max(now(), image.upload_expires_at + timedelta(minutes=5))
    await marketo_sync.forget_lead(db, lead)
    if actor.role in ADMINS:
        await activity.record(
            db,
            actor_id=actor.id,
            action="lead.deleted",
            target_type="lead",
            target_id=lead.id,
            request_id=request_id,
            counts={"photos_scheduled_for_deletion": 1 if lead.image_object_key else 0},
        )
    await db.delete(lead)


# --- listing (spec LEAD-1, §4 paging) ------------------------------------------------------ #


@dataclass(frozen=True)
class Filters:
    q: str = ""
    review: str = "all"  # all | open | done
    captured_by: uuid.UUID | None = None
    hot: bool = False
    source: str | None = None
    date_from: date | None = None
    date_to: date | None = None
    duplicates: bool = False  # False: primary leads (the default); True: duplicate records


@dataclass
class Page:
    rows: list[Lead]
    next_cursor: str | None
    matching: int
    total_primary: int
    refreshed_at: datetime
    filters: Filters = field(default_factory=Filters)


_CURSOR_CHARS = re.compile(r"[A-Za-z0-9_-]+")


def encode_cursor(lead: Lead) -> str:
    raw = json.dumps([lead.captured_at.isoformat(), str(lead.id)]).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor(value: str | None) -> tuple[datetime, uuid.UUID] | None:
    if not value:
        return None
    try:
        # Same guard as activity.decode_cursor: encode_cursor emits only the URL-safe alphabet.
        if not _CURSOR_CHARS.fullmatch(value):
            raise ValueError("cursor outside the URL-safe alphabet")
        padded = value + "=" * (-len(value) % 4)
        captured, lead_id = json.loads(base64.urlsafe_b64decode(padded))
        when = datetime.fromisoformat(captured)
        if when.tzinfo is None or not (MIN_YEAR <= when.year <= MAX_YEAR):
            raise ValueError("cursor timestamp out of range")
        return when, uuid.UUID(str(lead_id))
    except (ValueError, TypeError, AttributeError, binascii.Error) as exc:
        raise LeadInvalid("The page marker is not valid; start from the first page.") from exc


def _apply_filters(q, event: Event, filters: Filters):
    q = q.where(Lead.event_id == event.id)
    q = q.where(Lead.dedup_state == ("duplicate" if filters.duplicates else "primary"))
    if filters.q:
        term = filters.q.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        needle = f"%{term}%"
        q = q.where(
            or_(
                Lead.email.ilike(needle, escape="\\"),
                Lead.first_name.ilike(needle, escape="\\"),
                Lead.last_name.ilike(needle, escape="\\"),
                Lead.full_name_raw.ilike(needle, escape="\\"),
                Lead.company.ilike(needle, escape="\\"),
                Lead.company_raw.ilike(needle, escape="\\"),
            )
        )
    if filters.review == "open":
        q = q.where(Lead.needs_review.is_(True))
    elif filters.review == "done":
        q = q.where(Lead.needs_review.is_(False))
    if filters.captured_by is not None:
        q = q.where(Lead.captured_by == filters.captured_by)
    if filters.hot:
        q = q.where(Lead.hot_flag.is_(True))
    if filters.source in SOURCES:
        q = q.where(Lead.source_type == filters.source)
    # Capture dates are read in the event's time zone (spec LEAD-1).
    for bound in (filters.date_from, filters.date_to):
        if bound is not None and not (MIN_YEAR <= bound.year <= MAX_YEAR):
            raise LeadInvalid(f"Enter capture dates between {MIN_YEAR} and {MAX_YEAR}.")
    zone = ZoneInfo(event.timezone)
    if filters.date_from is not None:
        start = datetime.combine(filters.date_from, datetime.min.time(), zone)
        q = q.where(Lead.captured_at >= start)
    if filters.date_to is not None:
        end = datetime.combine(filters.date_to + timedelta(days=1), datetime.min.time(), zone)
        q = q.where(Lead.captured_at < end)
    return q


async def list_page(
    db: AsyncSession,
    event: Event,
    filters: Filters,
    *,
    cursor: str | None = None,
    limit: int = PAGE_DEFAULT,
) -> Page:
    """Stable keyset paging by (captured_at desc, id desc): equal timestamps never repeat or
    skip a row across pages (spec §4). Counts come from the same filter in the same
    transaction as the rows."""
    limit = max(1, min(limit, PAGE_MAX))
    q = _apply_filters(select(Lead), event, filters)
    after = decode_cursor(cursor)
    if after is not None:
        q = q.where(tuple_(Lead.captured_at, Lead.id) < tuple_(after[0], after[1]))
    rows = list(
        (
            await db.execute(
                q.order_by(Lead.captured_at.desc(), Lead.id.desc()).limit(limit + 1)
            )
        )
        .scalars()
        .all()
    )
    next_cursor = encode_cursor(rows[limit - 1]) if len(rows) > limit else None
    rows = rows[:limit]
    matching = (
        await db.execute(_apply_filters(select(func.count()).select_from(Lead), event, filters))
    ).scalar_one()
    total_primary = (
        await db.execute(
            select(func.count())
            .select_from(Lead)
            .where(Lead.event_id == event.id, Lead.dedup_state == "primary")
        )
    ).scalar_one()
    return Page(
        rows=rows,
        next_cursor=next_cursor,
        matching=matching,
        total_primary=total_primary,
        refreshed_at=now(),
        filters=filters,
    )


async def capturers(db: AsyncSession, event: Event) -> list[uuid.UUID]:
    """Who captured into this event, for the capturer filter."""
    rows = await db.execute(
        select(Lead.captured_by).where(Lead.event_id == event.id).distinct()
    )
    return [r for (r,) in rows.all()]


def as_text(value) -> str:
    """Render a stored custom value for a read-only cell."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, list):
        return ", ".join(str(v) for v in value)
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False)
    return str(value)

