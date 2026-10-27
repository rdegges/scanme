"""Attendee consent: notices, event settings, decisions, and processing holds (spec CON-1–CON-6).

Notices are immutable versions; editing one means creating the next version and retiring the
old. `record_decision` is the only writer of a lead's consent evidence besides ingest, and it
applies the CON-4 transition table under the lead's row lock, so a decline wins over a grant in
either commit order. `processing_holds` decides whether a lead may be processed downstream
(the CSV opt-in and the Marketo push) from its own decision, its event's mode, and any decline
in its same-event email group.

Expand/contract: rows written by a build from before migration 0019 can still carry
`explicit_toggle` with the default `not_asked`. Every read here treats that pair exactly like
(`legacy_toggle`, `granted`), which is what the migration's backfill wrote for older rows, and
nothing here writes `explicit_toggle`.
"""

from __future__ import annotations

import re
import unicodedata
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlsplit

from sqlalchemy import any_, delete, func, literal, select, update
from sqlalchemy.dialects.postgresql import ARRAY, UUID, array_agg
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import activity
from app.core import events as event_ops
from app.core import leads as lead_ops
from app.core.security import now
from app.deps import CurrentUser
from app.models import (
    CONSENT_MODES,
    ConsentNotice,
    Event,
    EventConsentNotice,
    Lead,
    MarketoSync,
)

ADMINS = ("admin", "owner")
SCREEN_METHODS = frozenset({"attendee_screen", "attendee_screen_later"})
# The API's `origin` -> the stored method (spec CON-3). Origin is data, never the transport.
ORIGIN_METHODS = {"capture_screen": "attendee_screen", "later_screen": "attendee_screen_later"}
DECLINE_METHODS = frozenset({"admin_declined", "duplicate_capture_declined"})
DECISIONS = ("pending", "granted", "declined")
# Every value `processing_holds` can return besides None (None = processable).
HOLDS = (
    "consent",  # event default with no lawful basis
    "consent_pending",
    "consent_not_asked",  # attendee-opt-in event, no decision yet
    "consent_declined",
    "consent_declined_group",  # another lead with the same email in the event declined
)
EVIDENCE_INCOMPLETE = "consent_evidence_incomplete"
PRIOR_DECLINE = "prior_decline"

NOTICE_LIMITS = {
    "title": 120,
    "body": 4000,
    "agree_label": 200,
    "privacy_url": 2048,
    "version": 40,
    "privacy_notice_version": 40,
}
_REGION = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


class ConsentInvalid(Exception):
    """A refused notice or consent-setting change with a user-facing sentence (422)."""


class NoticeNotFound(Exception):
    pass


class ConsentDeclined(Exception):
    """A grant or pending after a decline (409 `consent_declined`). The decline is terminal:
    the caller returns the current state so the client adopts it and drops its own. `lead` is
    the locked row; read it before the transaction ends (a rollback expires it)."""

    def __init__(self, lead: Lead):
        super().__init__("consent_declined")
        self.lead = lead


def effective(method: str, decision: str) -> tuple[str, str]:
    """(method, decision) as every read path sees them; see the module docstring."""
    if method == "explicit_toggle" and decision == "not_asked":
        return "legacy_toggle", "granted"
    return method, decision


# --- notices (CON-1) ------------------------------------------------------------------------ #


def _clean(value, *, what: str, multiline: bool = False) -> str:
    text = ("" if value is None else str(value)).strip()
    allowed = {"\n"} if multiline else set()
    if any(unicodedata.category(ch) in ("Cc", "Cf") and ch not in allowed for ch in text):
        raise ConsentInvalid(f"The {what} contains unsupported control characters.")
    if not text:
        raise ConsentInvalid(f"Enter the {what}.")
    return text


async def create_notice(
    db: AsyncSession,
    *,
    actor: CurrentUser,
    request_id: str,
    region_key: str,
    title: str,
    body: str,
    agree_label: str,
    privacy_url: str,
    version: str,
    privacy_notice_version: str,
) -> ConsentNotice:
    """Store one notice version. `privacy_url` is the resolved URL the attendee will see (the
    portal pre-fills the company's), so a later company edit cannot change a stored notice."""
    region = (region_key or "").strip()
    if not (1 <= len(region) <= 24 and _REGION.fullmatch(region)):
        raise ConsentInvalid(
            "The region key must be 1-24 lowercase letters, digits, or single hyphens."
        )
    values = {
        "title": _clean(title, what="title"),
        "body": _clean((body or "").replace("\r\n", "\n"), what="notice text", multiline=True),
        "agree_label": _clean(agree_label, what="agree button label"),
        "privacy_url": _clean(privacy_url, what="privacy notice URL"),
        "version": _clean(version, what="notice version"),
        "privacy_notice_version": _clean(privacy_notice_version, what="privacy notice version"),
    }
    for name, limit in NOTICE_LIMITS.items():
        if len(values[name]) > limit:
            label = name.replace("_", " ")
            raise ConsentInvalid(f"The {label} must be at most {limit} characters.")
    url = values["privacy_url"]
    parts = urlsplit(url)
    # Exact-prefix check, case-sensitive like the DB CHECK (urlsplit lowercases the scheme).
    if not url.startswith("https://") or not parts.netloc or any(c.isspace() for c in url):
        raise ConsentInvalid("The privacy notice URL must be an https URL.")
    taken = (
        await db.execute(
            select(ConsentNotice.id).where(
                ConsentNotice.region_key == region, ConsentNotice.version == values["version"]
            )
        )
    ).first()
    if taken is not None:
        raise ConsentInvalid("This region already has a notice with that version.")
    notice = ConsentNotice(region_key=region, created_by=actor.id, **values)
    db.add(notice)
    try:
        await db.flush()
    except IntegrityError as exc:
        if "consent_notice_region_version" in str(exc.orig):
            raise ConsentInvalid("This region already has a notice with that version.") from exc
        raise
    await db.refresh(notice)
    await activity.record(
        db,
        actor_id=actor.id,
        action="consent_notice.created",
        target_type="consent_notice",
        target_id=notice.id,
        request_id=request_id,
        changed_fields=["region_key", *values],
    )
    return notice


async def retire_notice(
    db: AsyncSession, *, actor: CurrentUser, request_id: str, notice_id: uuid.UUID
) -> ConsentNotice:
    """Retire a notice; it still resolves for the leads and exports that name it. Retiring a
    retired notice changes nothing. The last active notice of an attendee consent event cannot
    be retired: that event would have nothing to show."""
    notice = (
        await db.execute(
            select(ConsentNotice)
            .where(ConsentNotice.id == notice_id)
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if notice is None:
        raise NoticeNotFound()
    if notice.retired_at is not None:
        return notice
    # Holding the notice, lock every event that uses it (notice before event, as in
    # set_event_consent), then count with a fresh read, so neither a concurrent assignment nor
    # a second retirement can leave an attendee consent event without an active notice.
    events = (
        await db.execute(
            select(Event)
            .where(
                Event.id.in_(
                    select(EventConsentNotice.event_id).where(
                        EventConsentNotice.notice_id == notice.id
                    )
                )
            )
            .order_by(Event.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalars().all()
    for event in events:
        if event.consent_mode != "attendee_opt_in":
            continue
        others = [
            n for n in await event_notices(db, event.id)
            if n.id != notice.id and n.retired_at is None
        ]
        if not others:
            raise ConsentInvalid(
                "This notice is the last active notice of an attendee consent event. "
                "Assign another notice to that event first."
            )
    notice.retired_at = now()
    await db.flush()
    await activity.record(
        db,
        actor_id=actor.id,
        action="consent_notice.retired",
        target_type="consent_notice",
        target_id=notice.id,
        request_id=request_id,
        changed_fields=["retired_at"],
    )
    return notice


async def event_notices(db: AsyncSession, event_id: uuid.UUID) -> list[ConsentNotice]:
    """The notices assigned to an event, in display order (the first is the default region)."""
    rows = await db.execute(
        select(ConsentNotice)
        .join(EventConsentNotice, EventConsentNotice.notice_id == ConsentNotice.id)
        .where(EventConsentNotice.event_id == event_id)
        .order_by(EventConsentNotice.sort_order)
    )
    return list(rows.scalars().all())


# --- event settings (CON-2) ----------------------------------------------------------------- #


async def _notice_states(
    db: AsyncSession, ids: Sequence[uuid.UUID], *, lock: bool
) -> dict[uuid.UUID, datetime | None]:
    """{notice id: retired_at} for the ids that exist, row-locked in id order when `lock`."""
    q = select(ConsentNotice.id, ConsentNotice.retired_at).where(ConsentNotice.id.in_(ids))
    if lock:
        # FOR NO KEY UPDATE still serializes notice lockers, but it does not block the FK KEY
        # SHARE lock a lead insert takes on its notice, so a batch flush cannot deadlock here.
        q = q.order_by(ConsentNotice.id).with_for_update(key_share=True)
    return dict((await db.execute(q)).all())


async def set_event_consent(
    db: AsyncSession,
    *,
    actor: CurrentUser,
    request_id: str,
    event_id: uuid.UUID,
    mode: str | None,
    notice_ids: Sequence[uuid.UUID] | None,
    expected_revision: int | None = None,
) -> Event:
    """Set an event's consent mode and its ordered notices. Never touches a lead's evidence.
    None keeps the current mode or notice list.

    Lock order is the chosen notices, then the event, as in retire_notice, so the two never
    deadlock and a retirement and an assignment of one notice serialize. Raises
    events.EventNotFound / events.EventChanged like every event configuration write."""
    if mode is not None and mode not in CONSENT_MODES:
        raise ConsentInvalid("Choose a consent mode.")
    ordered = list(dict.fromkeys(notice_ids)) if notice_ids is not None else None
    found = await _notice_states(db, ordered, lock=True) if ordered else {}
    event = await event_ops.lock_event(db, event_id, expected_revision=expected_revision)
    current = [n.id for n in await event_notices(db, event.id)]
    if mode is None:
        mode = event.consent_mode
    if ordered is None:
        # Keeping the list takes no notice lock. A retirement running now holds its notice and
        # waits for this event, then counts the event's active notices again.
        ordered = current
        found = await _notice_states(db, ordered, lock=False) if ordered else {}
    elif ordered:
        if set(ordered) - set(found):
            raise ConsentInvalid("A selected notice does not exist.")
        # Keeping a notice that was retired while assigned is not assigning it.
        if any(found[nid] is not None for nid in ordered if nid not in current):
            raise ConsentInvalid("A retired notice cannot be assigned to an event.")
    if mode == "attendee_opt_in" and all(found[nid] is not None for nid in ordered):
        raise ConsentInvalid("An attendee consent event needs at least one active notice.")
    changed = []
    if event.consent_mode != mode:
        changed.append("consent_mode")
    if current != ordered:
        changed.append("consent_notices")
    if not changed:
        return event
    event.consent_mode = mode
    if "consent_notices" in changed:
        await db.execute(delete(EventConsentNotice).where(EventConsentNotice.event_id == event.id))
        db.add_all(
            EventConsentNotice(event_id=event.id, notice_id=nid, sort_order=index)
            for index, nid in enumerate(ordered)
        )
    event_ops.bump(event)
    await db.flush()
    if "consent_mode" in changed:
        # The mode decides the hold of every not-asked lead in the event (CON-6).
        await _mark_reevaluate(db, MarketoSync.event_id == event.id)
    await activity.record(
        db,
        actor_id=actor.id,
        action="event.consent_changed",
        target_type="event",
        target_id=event.id,
        request_id=request_id,
        changed_fields=changed,
        counts={"notices": len(ordered)},
    )
    return event


# --- decisions (CON-3, CON-4) --------------------------------------------------------------- #


@dataclass(frozen=True)
class Decision:
    lead: Lead
    changed: bool  # False: a replay or a no-op transition; the lead is returned as stored
    warnings: tuple[str, ...] = ()


async def record_decision(
    db: AsyncSession,
    *,
    actor: CurrentUser,
    request_id: str,
    lead_id: uuid.UUID,
    decision: str,
    method: str,
    notice_id: uuid.UUID | None,
    decided_at: datetime | None,
) -> Decision:
    """Apply one consent decision under the lead's row lock (spec CON-4).

    not_asked -> pending | granted | declined; pending -> granted | declined (pending again is
    a no-op); granted -> declined, and any other decision on a granted lead keeps the first
    evidence; declined -> declined is a no-op and anything else raises ConsentDeclined.
    A screen grant without an existing notice and a decision time is stored as pending with
    `consent_evidence_incomplete`; a decline is always stored, with the same warning when its
    evidence is incomplete. Raises leads.LeadNotFound."""
    if decision not in DECISIONS:
        raise ValueError(f"unknown consent decision {decision!r}")
    if method not in SCREEN_METHODS | DECLINE_METHODS:
        raise ValueError(f"record_decision does not write method {method!r}")
    if method in DECLINE_METHODS and decision != "declined":
        raise ValueError(f"{method} records declines only")
    if method == "admin_declined" and actor.role not in ADMINS:
        raise ValueError("admin_declined is recorded by an admin only")
    lead = await lead_ops.lock_lead(db, lead_id)
    notice = await db.get(ConsentNotice, notice_id) if notice_id is not None else None
    warnings: tuple[str, ...] = ()
    if method in SCREEN_METHODS:
        decision, warnings = _screen_outcome(decision, notice, decided_at)
    _, current = effective(lead.consent_method, lead.consent_decision)
    if current == "declined":
        if decision == "declined":
            return Decision(lead, False, warnings)
        raise ConsentDeclined(lead)
    if (current == "granted" and decision != "declined") or (
        current == "pending" and decision == "pending"
    ):
        return Decision(lead, False, warnings)
    lead.consent_decision = decision
    lead.consent_method = method
    lead.consent_notice_id = notice.id if notice is not None else None
    lead.consent_timestamp = decided_at
    lead.consent_decided_by = actor.id
    lead.consent_recorded_at = now()
    lead.consent_basis = "consent" if decision == "granted" else "none"
    await lead_ops.touch(db, lead)
    if lead.email:
        await mark_group_reevaluate(db, lead.event_id, lead.email)
    if decision == "declined" and actor.role in ADMINS:
        await activity.record(
            db,
            actor_id=actor.id,
            action="lead.consent_declined",
            target_type="lead",
            target_id=lead.id,
            request_id=request_id,
        )
    return Decision(lead, True, warnings)


def _screen_outcome(
    decision: str, notice: ConsentNotice | None, decided_at: datetime | None
) -> tuple[str, tuple[str, ...]]:
    """The CON-3 evidence invariants for an attendee-screen decision: a grant needs an existing
    notice and a decision time or it is stored as pending; a decline is always stored. Either
    one with incomplete evidence carries the warning."""
    if decision in ("granted", "declined") and (notice is None or decided_at is None):
        return ("pending" if decision == "granted" else decision), (EVIDENCE_INCOMPLETE,)
    return decision, ()


async def ingest_evidence(
    db: AsyncSession,
    *,
    actor: CurrentUser,
    decision: str,
    origin: str,
    notice_id: uuid.UUID | None,
    decided_at: datetime | None,
) -> dict:
    """Lead column values for a decision that arrives with the capture (spec CON-3): the same
    invariants as `record_decision`, for a row that does not exist yet. Any existing notice is
    accepted, retired or unassigned, because an offline phone may still show it."""
    method = ORIGIN_METHODS[origin]
    notice = await db.get(ConsentNotice, notice_id) if notice_id is not None else None
    stored, _ = _screen_outcome(decision, notice, decided_at)
    return {
        "consent_decision": stored,
        "consent_method": method,
        "consent_notice_id": notice.id if notice is not None else None,
        "consent_timestamp": decided_at,
        "consent_decided_by": actor.id,
        "consent_recorded_at": now(),
        "consent_basis": "consent" if stored == "granted" else "none",
    }


async def apply_duplicate_submission(
    db: AsyncSession,
    *,
    actor: CurrentUser,
    request_id: str,
    primary_id: uuid.UUID,
    decision: str | None,
    notice_id: uuid.UUID | None = None,
    decided_at: datetime | None = None,
) -> Decision | None:
    """A capture that business dedup folded into an existing primary (spec CON-4 Duplicates):
    its decline lands on the primary as `duplicate_capture_declined` by the submitter; a grant
    or pending never upgrades the primary. Returns None when nothing was recorded."""
    if decision != "declined":
        return None
    return await record_decision(
        db,
        actor=actor,
        request_id=request_id,
        lead_id=primary_id,
        decision="declined",
        method="duplicate_capture_declined",
        notice_id=notice_id,
        decided_at=decided_at,
    )


async def mark_group_reevaluate(db: AsyncSession, event_id: uuid.UUID, *emails: str) -> None:
    """Ask the Marketo sweep to re-check every sync row of the same-event email groups named
    (all dedup states). Postgres folds the case of both the column and the emails, as the hold
    query does, so pass emails as stored. The caller holds the lead lock it changed. All the
    rows are locked in one statement in lead id order, the one order every multi-row sync lock
    uses, so pass both groups of an email change in one call: two calls could deadlock with
    another mark. clock_timestamp(), not now(): the mark is as late as the statement."""
    if emails:
        await _mark_reevaluate(
            db,
            MarketoSync.event_id == event_id,
            func.lower(Lead.email).in_(
                [func.lower(literal(e, type_=Lead.email.type)) for e in sorted(set(emails))]
            ),
        )


async def _mark_reevaluate(db: AsyncSession, *where) -> None:
    ids = (
        (
            await db.execute(
                select(MarketoSync.lead_id)
                .join(Lead, Lead.id == MarketoSync.lead_id)
                .where(*where)
                .order_by(MarketoSync.lead_id)
                .with_for_update(of=MarketoSync)
            )
        )
        .scalars()
        .all()
    )
    if ids:
        await db.execute(
            update(MarketoSync)
            .where(MarketoSync.lead_id == any_(_uuid_array(ids)))
            .values(reevaluate_at=func.clock_timestamp())
        )


# --- processing holds (CON-6) --------------------------------------------------------------- #


def _uuid_array(ids: Iterable[uuid.UUID]):
    return literal(list(ids), type_=ARRAY(UUID(as_uuid=True)))


def _hold(lead: Lead, mode: str | None, declined_ids: set[uuid.UUID]) -> str | None:
    _, decision = effective(lead.consent_method, lead.consent_decision)
    # The grouped query can be newer than the loaded row: a decline it sees always wins.
    if decision == "declined" or lead.id in declined_ids:
        return "consent_declined"
    if declined_ids - {lead.id}:
        return "consent_declined_group"
    if decision == "pending":
        return "consent_pending"
    if decision == "granted":
        # A grant is processable only with a basis to process on; a granted row without one
        # (possible for legacy rows) stays held, so the gate fails closed.
        return None if lead.consent_basis in ("consent", "legitimate_interest") else "consent"
    if mode == "attendee_opt_in":
        return "consent_not_asked"
    # not_asked on an event-default event keeps the rule from before attendee consent.
    return None if lead.consent_basis in ("consent", "legitimate_interest") else "consent"


async def processing_holds(db: AsyncSession, leads: Sequence[Lead]) -> dict[uuid.UUID, str | None]:
    """{lead id: hold or None} for a batch, from one grouped query: each event's current mode
    plus the declined leads of every same-event email group in the batch. A declined lead
    anywhere in the group (primary or duplicate) holds the others. Postgres `lower()` folds
    every email on both sides of the join, so one engine decides who shares a group."""
    if not leads:
        return {}
    batch = (
        select(
            func.unnest(_uuid_array(lead.id for lead in leads)).label("lead_id"),
            func.unnest(_uuid_array(lead.event_id for lead in leads)).label("event_id"),
            func.unnest(literal([lead.email for lead in leads], type_=ARRAY(Lead.email.type)))
            .label("email"),
        )
    ).subquery()
    declined = (
        select(Lead.id, Lead.event_id, Lead.email)
        .where(Lead.consent_decision == "declined")
        .subquery()
    )
    rows = await db.execute(
        select(
            batch.c.lead_id,
            Event.consent_mode,
            array_agg(declined.c.id).filter(declined.c.id.is_not(None)),
        )
        .select_from(batch)
        .join(Event, Event.id == batch.c.event_id)
        .outerjoin(
            declined,
            (declined.c.event_id == batch.c.event_id)
            & (func.lower(declined.c.email) == func.lower(batch.c.email)),
        )
        .group_by(batch.c.lead_id, Event.consent_mode)
    )
    found = {lead_id: (mode, set(ids or ())) for lead_id, mode, ids in rows.all()}
    return {
        lead.id: _hold(lead, *found.get(lead.id, (None, set())))
        for lead in leads
    }


async def processing_hold(db: AsyncSession, lead: Lead) -> str | None:
    return (await processing_holds(db, [lead]))[lead.id]


def marketing_opt_in(lead: Lead) -> bool:
    """Whether the Marketo push may send List Upload Opt-In (MKT-2 amendment): a grant on a
    consent basis, nothing weaker. Writing that field runs Marketo's opt-in logic, so a lead
    that is processable on legitimate interest, or was never asked, is pushed without it."""
    _, decision = effective(lead.consent_method, lead.consent_decision)
    return decision == "granted" and lead.consent_basis == "consent"


# --- warnings (CON-6) ----------------------------------------------------------------------- #


def evidence_incomplete(lead: Lead) -> bool:
    """A screen decision stored without an existing notice or a decision time. This is what a
    grant with incomplete evidence becomes (pending) and how an incomplete decline is kept."""
    return (
        lead.consent_method in SCREEN_METHODS
        and lead.consent_decision in DECISIONS
        and (lead.consent_notice_id is None or lead.consent_timestamp is None)
    )


async def lead_warnings(
    db: AsyncSession, leads: Sequence[Lead]
) -> dict[uuid.UUID, list[tuple[str, datetime]]]:
    """{lead id: [(warning code, as_of)]} for a batch, from one query.

    `prior_decline` comes from the retained declined leads with the same email, in any event,
    other than the lead itself; `as_of` is the latest of their decisions. Deleting those leads
    removes it: scanme keeps no suppression list. Postgres `lower()` folds both sides of the
    match, the same engine `processing_holds` uses, so both agree on who shares an email."""
    if not leads:
        return {}
    batch = (
        select(
            func.unnest(_uuid_array(lead.id for lead in leads)).label("lead_id"),
            func.unnest(literal([lead.email for lead in leads], type_=ARRAY(Lead.email.type)))
            .label("email"),
        )
    ).subquery()
    rows = await db.execute(
        select(
            batch.c.lead_id,
            func.max(func.coalesce(Lead.consent_recorded_at, Lead.updated_at)),
        )
        .select_from(batch)
        .join(
            Lead,
            (Lead.consent_decision == "declined")
            & (func.lower(Lead.email) == func.lower(batch.c.email))
            & (Lead.id != batch.c.lead_id),
        )
        .group_by(batch.c.lead_id)
    )
    prior = dict(rows.all())
    out: dict[uuid.UUID, list[tuple[str, datetime]]] = {}
    for lead in leads:
        found: list[tuple[str, datetime]] = []
        if lead.id in prior:
            found.append((PRIOR_DECLINE, prior[lead.id]))
        if evidence_incomplete(lead):
            found.append((EVIDENCE_INCOMPLETE, lead.consent_recorded_at or lead.updated_at))
        out[lead.id] = found
    return out
