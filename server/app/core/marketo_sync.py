"""Marketo sync rows, the connection registry, the eligibility sweep, the admin controls, the
claim, the dry run, and the sync worker (spec MKT-1–MKT-5).

Only `check_event` and the sync worker (`sync_marketo_leads`) reach Marketo, through the client
they are given, and neither holds a database transaction while it waits. The sweep decides,
from scanme's own data, which primary leads of an enabled event may be pushed (`queued`) and
which wait with a reason (`held`). The claim
hands queued rows to a worker under a token, and every later write names that token, so a
worker whose claim was taken over writes nothing. The dry run records what a push would have
been, never its values. With `MARKETO_PROVIDER=disabled` the registry and the sweep write
nothing at all.

Locks: the sweep and the claim never wait on a lock. They take events (key share), then leads
(share), then sync rows (update), each with SKIP LOCKED, so a row someone else is changing is
simply left for the next run. Everyone else follows the total order lead -> capture_image ->
marketo_sync -> marketo_person, and several sync rows are always locked in lead id order.

Holds the sweep derives: disabled, connection_changed, marketo_config, duplicate, no_email, the
consent holds, review, extraction_pending. Holds only the worker can decide (it needs a Marketo
lookup or the person bindings it maintains) stay until the lead or its group changes:
`WORKER_HOLDS`. The worker also pauses an event on a config error (`marketo_config`), which the
sweep then derives until a passing Check.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import random
import time
import uuid
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from sqlalchemy import (
    String,
    and_,
    any_,
    case,
    delete,
    exists,
    func,
    literal,
    not_,
    or_,
    select,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import ARRAY, UUID, insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core import activity, consent, export, marketo_budget
from app.core import events as event_ops
from app.core.extraction import valid_email
from app.core.lead_views import custom_values_by_lead
from app.core.marketo import (
    CHECK_TIMEOUT,
    MAX_BATCH_RECORDS,
    ChannelInfo,
    ChannelStatus,
    FieldInfo,
    MarketoClient,
    MarketoError,
    ProgramInfo,
    chunk_records,
    connection_fingerprint,
)
from app.core.security import now
from app.database import SessionLocal, engine
from app.deps import CurrentUser
from app.models import (
    MARKETO_SYNC_STATES,
    AdminActivity,
    Event,
    ExtractionJob,
    Lead,
    MarketoConnection,
    MarketoPerson,
    MarketoSync,
)

logger = logging.getLogger(__name__)

STATES = MARKETO_SYNC_STATES
HOLD_REASONS = (
    "no_email",
    "consent",
    "consent_pending",
    "consent_not_asked",
    "consent_declined",
    "consent_declined_group",
    "review",
    "extraction_pending",
    "duplicate",
    "marketo_suppressed",
    "marketo_ambiguous",
    "marketo_person_collision",
    "marketo_email_conflict",
    "connection_changed",
    "marketo_config",
    "disabled",
)
WORKER_HOLDS = frozenset(
    {
        "marketo_suppressed",
        "marketo_ambiguous",
        "marketo_person_collision",
        "marketo_email_conflict",
    }
)
_GATE_HOLDS = ("disabled", "connection_changed", "marketo_config")
# Template column -> standard Marketo REST field (MKT-1). Campaign Member Status is not a lead
# field: it is the membership call. The two custom fields come from settings.
_REST_FIELDS = {
    "First Name": "firstName",
    "Last Name": "lastName",
    "Email": "email",
    "Job Title": "title",
    "Company": "company",
    "Phone": "phone",
    "Mobile": "mobilePhone",
    "Country": "country",
    "State": "state",
}
# The data types that take scanme's text values (BDFL M15). A standard field may also have the
# type Marketo gives it.
_TEXT_TYPES = frozenset({"string", "text", "textarea"})
_STANDARD_TYPES = {"email": "email", "phone": "phone", "mobilePhone": "phone"}
SWEEP_BATCH = 200


def _uuid_array(ids):
    return literal(list(ids), type_=ARRAY(UUID(as_uuid=True)))


# --- digests and the payload (MKT-2, MKT-5) ------------------------------------------------- #


def custom_fields() -> tuple[str | None, str | None]:
    """The API names of the Conference Notes and the List Upload Opt-In fields in settings. None:
    the field is not sent, and Check does not check it."""
    return (
        settings.marketo_field_conference_notes.strip() or None,
        settings.marketo_field_list_upload_opt_in.strip() or None,
    )


def written_fields() -> list[str]:
    """Every lead field a push can write, by API name: the standard ones, then the custom ones
    that settings name."""
    return list(dict.fromkeys([*_REST_FIELDS.values(), *filter(None, custom_fields())]))


def check_digest(
    connection_fp: str, program_id: int, member_status: str, hot_status: str | None = None
) -> str:
    """What a passing Check stores (MKT-5): it binds the connection, the program, the statuses,
    and the custom field names in settings, which the Check validated (the standard ones are
    fixed in code), so a change to any of them makes the stored Check stale. The field names
    are always in the text, blank ones too, so no Check from before the field rule matches:
    none of them ran it. With no hot status the hot status adds nothing to the text."""
    text = f"{connection_fp}\n{program_id}\n{member_status}"
    if hot_status is not None:
        text += f"\n{hot_status}"
    text += f"\nfields{json.dumps(custom_fields())}"
    return hashlib.sha256(text.encode()).hexdigest()


def _event_digest(event: Event, connection_fp: str) -> str:
    return check_digest(
        connection_fp,
        event.marketo_program_id,
        event.marketo_member_status,
        event.marketo_hot_member_status,
    )


def event_live(event: Event, connection_fp: str) -> bool:
    """Enabled, and the stored Check is for this connection, program, and statuses."""
    return bool(
        event.marketo_enabled
        and event.marketo_checked_at is not None
        and event.marketo_program_id is not None
        and event.marketo_member_status is not None
        and event.marketo_check_digest == _event_digest(event, connection_fp)
    )


def marketo_payload(lead: Lead, custom: dict[str, Any]) -> dict[str, str]:
    """The upsert record for one eligible lead: the CSV's values, raw (no spreadsheet
    neutralizing), under Marketo's REST names. A field with no configured API name is not
    sent, and neither is an empty value, so a push never blanks what Marketo already holds.
    The opt-in is Yes for a lead `consent.marketing_opt_in` accepts and omitted for every
    other eligible lead: never No, never blank (MKT-2 amendment). Conference Notes are cut to
    `MARKETO_CONFERENCE_NOTES_MAX_BYTES`; the CSV keeps them whole."""
    names = dict(_REST_FIELDS)
    if settings.marketo_field_conference_notes.strip():
        names["Conference Notes"] = settings.marketo_field_conference_notes.strip()
    if settings.marketo_field_list_upload_opt_in.strip():
        names["List Upload Opt-In"] = settings.marketo_field_list_upload_opt_in.strip()
    values = export.marketo_values(lead, custom, "Yes" if consent.marketing_opt_in(lead) else "")
    values["Conference Notes"] = export.cap_conference_notes(
        export.conference_note_segments(lead, custom), settings.marketo_conference_notes_max_bytes
    )
    return {names[column]: value for column, value in values.items() if column in names and value}


def notes_cut(lead: Lead, custom: dict[str, Any], payload: Mapping[str, str]) -> bool:
    """The payload sends shorter Conference Notes than the lead has: derived on demand from
    the payload, never stored."""
    field = settings.marketo_field_conference_notes.strip()
    return bool(field) and payload.get(field, "") != export.conference_notes(lead, custom)


def payload_digest(payload: dict[str, str]) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


# --- what an eligible row still needs (MKT-4 rules a-d) ------------------------------------- #


def target_status(lead: Lead, event: Event) -> str | None:
    """The member status the lead should have: the hot status for a hot lead when the event
    has one, else the event's member status."""
    hot = event.marketo_hot_member_status
    return hot if lead.hot_flag and hot else event.marketo_member_status


def member_status(row: MarketoSync, lead: Lead, event: Event) -> str | None:
    """The lead's target status, or None when the row is kept: the target is not the event's
    hot status, and Marketo applied a hot status (`kept_member_status`) in the event's program,
    so the row never goes below it, whatever the hot status is now. Status names are compared,
    never steps: two statuses may share a step."""
    target = target_status(lead, event)
    if (
        target != event.marketo_hot_member_status
        and row.kept_member_status is not None
        and row.sent_program_id == event.marketo_program_id
    ):
        return None
    return target


def call_status(row: MarketoSync, lead: Lead, event: Event) -> str | None:
    """The status a membership call carries for the row: its target, or for a kept row the
    status it keeps (Marketo answers 1037 when it has it)."""
    return member_status(row, lead, event) or row.kept_member_status


def run_kind(row: MarketoSync, event: Event, digest: str) -> Literal["full", "membership"] | None:
    """The run an eligible row needs, from its own facts: "full" (upsert, then membership),
    "membership" (the upsert for this payload already happened), or None (nothing to send).
    A dry run records `phase='complete'`, `sent_mode='dry_run'`, and its payload digest."""
    dry = event.marketo_dry_run
    if row.phase is None:
        return "full"  # (a) never synced
    if not dry and row.sent_mode == "dry_run":
        return "full"  # (c) a dry run sent nothing, so going live starts from the beginning
    if digest != row.sent_payload_digest:
        return "full"  # (b) the payload changed since it was sent
    if row.phase == "upserted":
        # (d) the upsert happened and the membership did not: resume, never repeat it
        return "membership" if row.person_id is not None else "full"
    if row.target_generation != event.marketo_config_generation:
        if dry and row.sent_mode == "live":
            return None  # live -> dry run: rows already synced stay synced
        if dry:
            return "full"  # a dry run is always redone whole
        # (c) the program or status changed: the person exists, only membership is stale
        return "membership" if row.person_id is not None else "full"
    return None


def lead_run_kind(
    row: MarketoSync, lead: Lead, event: Event, digest: str
) -> Literal["full", "membership", "record"] | None:
    """`run_kind`, then the lead's own status for a live row whose membership finished in the
    event's program: the status sent decides, not the config generation. A status other than
    the one sent needs a membership call; the one sent, or a kept row, needs none, and
    "record" writes that at the event's generation (with the outcome `kept`) with no call. A
    run that upserts, or resumes after an upsert, keeps `run_kind`'s answer, and so always
    sends membership; so does a row with no call on record."""
    kind = run_kind(row, event, digest)
    if (
        kind == "full"
        or event.marketo_dry_run
        or row.phase != "complete"
        or row.sent_mode != "live"
        or row.sent_member_status is None
        or row.sent_program_id != event.marketo_program_id
    ):
        return kind
    status = member_status(row, lead, event)
    if status is not None and status != row.sent_member_status:
        return "membership" if row.person_id is not None else "full"
    current = row.target_generation == event.marketo_config_generation
    if current and (status is not None or row.membership_outcome == "kept"):
        return None
    return "record"


def _gate(event: Event, connection_id: uuid.UUID, connection: Connection) -> str | None:
    if not event.marketo_enabled:
        return "disabled"
    if connection_id != connection.id:
        return "connection_changed"  # until a Check adopts the event's rows
    if not event_live(event, connection.fp):
        return "disabled"  # unchecked, or checked for another connection/program/status
    if event.marketo_config_failed_at is not None:
        return "marketo_config"  # Marketo refused the program or status: until a Check passes
    return None


def _hold(lead: Lead, consent_hold: str | None, open_job: bool) -> str | None:
    """The lead's own eligibility (MKT-2), in a fixed order: the first reason wins."""
    if lead.dedup_state != "primary":
        return "duplicate"
    if not valid_email(lead.email):
        return "no_email"
    if consent_hold is not None:
        return consent_hold
    if lead.needs_review:
        return "review"
    if lead.extraction_state not in (None, "done", "needs_review") or open_job:
        return "extraction_pending"
    return None


def _next(
    row: MarketoSync,
    hold: str | None,
    kind: str | None,
    *,
    lead_changed: bool,
    changed_since_attempt: bool,
    reevaluate: bool,
) -> tuple[str, str | None]:
    if hold is not None:
        return "held", hold
    if row.state == "held" and row.hold_reason in WORKER_HOLDS and not (lead_changed or reevaluate):
        return "held", row.hold_reason  # only a new lookup can lift it
    # A failure survives a hold that comes and goes (an event switched off and on): only an
    # admin Retry, or a lead changed since the failed attempt, sends it again. The outcome
    # columns remember the failure and `claim_at` dates the attempt; the sweep writes neither,
    # so an edit made during the hold still counts.
    failed = row.state == "failed" or (
        row.state == "held" and "failed" in (row.upsert_outcome, row.membership_outcome)
    )
    if failed and not changed_since_attempt:
        return "failed", None
    if kind is None:
        return ("dry_run" if row.sent_mode == "dry_run" else "synced"), None  # (d) restored
    if row.attempts >= settings.marketo_max_tries:
        return "failed", None
    return "queued", None


@dataclass(frozen=True)
class _Facts:
    """What eligibility needs beyond the lead rows, loaded once for a batch."""

    holds: dict[uuid.UUID, str | None]
    open_jobs: set[uuid.UUID]
    custom: dict[uuid.UUID, dict[str, Any]]


async def _lead_facts(db: AsyncSession, leads: Sequence[Lead]) -> _Facts:
    lead_ids = [lead.id for lead in leads]
    open_jobs = set(
        (
            await db.execute(
                select(ExtractionJob.lead_id).where(
                    ExtractionJob.lead_id == any_(_uuid_array(lead_ids)),
                    ExtractionJob.state.in_(("queued", "running")),
                )
            )
        ).scalars()
    )
    custom = {
        lead_id: {cv.key: cv.value for cv in cvs}
        for lead_id, cvs in (await custom_values_by_lead(db, lead_ids)).items()
    }
    return _Facts(await consent.processing_holds(db, leads), open_jobs, custom)


def _lead_hold(row: MarketoSync, lead: Lead, event: Event, connection: Connection, facts: _Facts):
    return _gate(event, row.connection_id, connection) or _hold(
        lead, facts.holds[lead.id], lead.id in facts.open_jobs
    )


def _decide(
    row: MarketoSync, lead: Lead, event: Event, connection: Connection, facts: _Facts
) -> tuple[str, str | None]:
    """The state and hold an existing row should have now (the sweep's per-row decision)."""
    hold = _lead_hold(row, lead, event, connection, facts)
    kind = None
    if hold is None:
        digest = payload_digest(marketo_payload(lead, facts.custom.get(lead.id, {})))
        kind = lead_run_kind(row, lead, event, digest)
    changed = row.snapshot_lead_updated_at is None or lead.updated_at > (
        row.snapshot_lead_updated_at
    )
    return _next(
        row,
        hold,
        kind,
        lead_changed=changed,
        changed_since_attempt=row.claim_at is None or lead.updated_at > row.claim_at,
        reevaluate=row.reevaluate_at is not None,
    )


def _apply(
    row: MarketoSync,
    decision: tuple[str, str | None],
    lead: Lead,
    stamp: datetime,
    before: tuple[str, str | None] | None = None,
) -> None:
    """Write a decision. `updated_at` (and a queued row's `next_attempt_at` and `queued_at`)
    move only when the state or the hold differs from `before`, the row's state as others last
    saw it."""
    if before is None:
        before = (row.state, row.hold_reason)
    if decision != before:
        if decision[0] == "queued":
            row.next_attempt_at = row.queued_at = stamp
        row.updated_at = stamp
    row.state, row.hold_reason = decision
    row.reevaluate_at = None
    row.snapshot_lead_updated_at = lead.updated_at


# --- the connection registry (MKT-3) -------------------------------------------------------- #


@dataclass(frozen=True)
class Connection:
    id: uuid.UUID
    fp: str


async def register_connection(db: AsyncSession) -> Connection | None:
    """Record the configured connection as current and every other one as retired; None,
    with no write, when Marketo is disabled. Switching back to an earlier connection makes it
    current again: the same instance, so its bindings are still true.

    A change of the current connection (another one was current until now) disables every
    event and clears its Check (MKT-5): a new instance is a new destination for attendee
    data, and a Check only tests credentials, so an admin must Check and then enable again.
    The first registration ever, and a repeat of the same one, change nothing."""
    fp = connection_fingerprint(settings)
    if fp is None:
        return None
    await db.execute(
        insert(MarketoConnection)
        .values(id=uuid.uuid4(), connection_fp=fp)
        .on_conflict_do_nothing(index_elements=["connection_fp"])
    )
    await db.execute(
        update(MarketoConnection)
        .where(MarketoConnection.connection_fp == fp, MarketoConnection.retired_at.is_not(None))
        .values(retired_at=None)
    )
    retired = await db.execute(
        update(MarketoConnection)
        .where(MarketoConnection.connection_fp != fp, MarketoConnection.retired_at.is_(None))
        .values(retired_at=func.now())
    )
    if retired.rowcount > 0:
        await _disable_for_new_connection(db)
    connection_id = (
        await db.execute(
            select(MarketoConnection.id).where(MarketoConnection.connection_fp == fp)
        )
    ).scalar_one()
    return Connection(id=connection_id, fp=fp)


async def _disable_for_new_connection(db: AsyncSession) -> None:
    events = (
        await db.execute(
            select(Event)
            .where(
                or_(
                    Event.marketo_enabled.is_(True),
                    Event.marketo_checked_at.is_not(None),
                    Event.marketo_check_digest.is_not(None),
                    Event.marketo_program_name.is_not(None),
                )
            )
            .order_by(Event.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalars()
    for event in events:
        changed = [
            name
            for name, was_set in (
                ("marketo_enabled", event.marketo_enabled),
                ("marketo_checked_at", event.marketo_checked_at is not None),
                ("marketo_check_digest", event.marketo_check_digest is not None),
                # What the old instance's Check read is not this instance's program.
                ("marketo_program_snapshot", event.marketo_program_name is not None),
            )
            if was_set
        ]
        event.marketo_enabled = False
        event.marketo_checked_at = event.marketo_check_digest = None
        _set_snapshot(event, None)
        event.marketo_config_generation += 1
        event_ops.bump(event)
        await db.flush()
        await _mark_event(db, event.id)
        await activity.record(
            db,
            actor_id=None,
            action="event.marketo_settings_changed",
            target_type="event",
            target_id=event.id,
            request_id=None,
            changed_fields=changed,
        )


# --- the sweep (MKT-4) ---------------------------------------------------------------------- #


@dataclass(frozen=True)
class SweepBatch:
    candidates: int  # rows looked at; fewer than the limit means this was the last batch
    evaluated: int  # rows created or re-evaluated (locked ones are left for the next run)
    created: int
    last: uuid.UUID | None  # resume after this lead id


async def sweep_marketo_eligibility(
    db: AsyncSession,
    connection: Connection,
    *,
    backstop: bool = False,
    after: uuid.UUID | None = None,
    limit: int = SWEEP_BATCH,
) -> SweepBatch:
    """One batch, in lead id order after `after`: create rows for new primaries of live events
    and re-evaluate rows that may have changed (reevaluate_at set, the lead edited since the
    last look, an event or connection gate that moved, a generation or mode change on a
    synced row, exhausted attempts). The hourly backstop also re-evaluates every synced and
    held row, so a missed `mark_group_reevaluate` delays a hold instead of leaving a stale
    green. Running rows belong to the worker and are never touched."""
    events = {
        e.id: e
        for e in (
            await db.execute(
                select(Event)
                .where(
                    or_(
                        Event.marketo_enabled.is_(True),
                        Event.id.in_(select(MarketoSync.event_id).distinct()),
                    )
                )
                .with_for_update(read=True, key_share=True, skip_locked=True)
                .execution_options(populate_existing=True)
            )
        ).scalars()
    }
    empty = SweepBatch(candidates=0, evaluated=0, created=0, last=None)
    if not events:
        return empty
    live = [e.id for e in events.values() if event_live(e, connection.fp)]
    s = MarketoSync
    gate = case(
        (Event.marketo_enabled.is_(False), "disabled"),
        (s.connection_id != connection.id, "connection_changed"),
        (not_(Lead.event_id == any_(_uuid_array(live))), "disabled"),
        (Event.marketo_config_failed_at.is_not(None), "marketo_config"),
        else_=None,
    )
    gate_held = and_(s.state == "held", s.hold_reason.in_(_GATE_HOLDS))
    triggers = [
        s.reevaluate_at.is_not(None),
        s.snapshot_lead_updated_at.is_(None),
        Lead.updated_at > s.snapshot_lead_updated_at,
        and_(s.state == "queued", s.attempts >= settings.marketo_max_tries),
        and_(gate.is_not(None), or_(s.state != "held", s.hold_reason.is_distinct_from(gate))),
        and_(gate.is_(None), gate_held),
        and_(
            s.state.in_(("synced", "dry_run")),
            s.target_generation.is_distinct_from(Event.marketo_config_generation),
            not_(and_(Event.marketo_dry_run.is_(True), s.sent_mode == "live")),
        ),
        and_(s.state == "dry_run", Event.marketo_dry_run.is_(False)),
    ]
    if backstop:
        triggers.append(s.state.in_(("synced", "held")))
    query = (
        select(Lead.id)
        .select_from(Lead)
        .join(Event, Event.id == Lead.event_id)
        .outerjoin(s, s.lead_id == Lead.id)
        .where(
            Lead.event_id == any_(_uuid_array(events)),
            or_(
                and_(
                    s.lead_id.is_(None),
                    Lead.dedup_state == "primary",
                    Lead.event_id == any_(_uuid_array(live)),
                ),
                and_(s.lead_id.is_not(None), s.state != "running", or_(*triggers)),
            ),
        )
        .order_by(Lead.id)
        .limit(limit)
    )
    if after is not None:
        query = query.where(Lead.id > after)
    ids = list((await db.execute(query)).scalars())
    if not ids:
        return empty
    leads = list(
        (
            await db.execute(
                select(Lead)
                .where(Lead.id == any_(_uuid_array(ids)))
                .order_by(Lead.id)
                .with_for_update(read=True, skip_locked=True)
                .execution_options(populate_existing=True)
            )
        ).scalars()
    )
    locked = [lead.id for lead in leads]
    existing = set(
        (
            await db.execute(select(s.lead_id).where(s.lead_id == any_(_uuid_array(locked))))
        ).scalars()
    )
    rows = {
        row.lead_id: row
        for row in (
            await db.execute(
                select(s)
                .where(s.lead_id == any_(_uuid_array(existing)))
                .order_by(s.lead_id)
                .with_for_update(skip_locked=True)
                .execution_options(populate_existing=True)
            )
        ).scalars()
    }
    # A row locked elsewhere, or claimed since the candidate query, waits for the next run;
    # a lead with no row gets one only while it is a primary of a live event.
    leads = [
        lead
        for lead in leads
        if (lead.id in rows and rows[lead.id].state != "running")
        or (lead.id not in existing and lead.dedup_state == "primary" and lead.event_id in live)
    ]
    facts = await _lead_facts(db, leads)
    stamp = now()
    evaluated = created = 0
    for lead in leads:
        event = events[lead.event_id]
        row = rows.get(lead.id)
        if row is None:
            hold = _gate(event, connection.id, connection) or _hold(
                lead, facts.holds[lead.id], lead.id in facts.open_jobs
            )
            state = "held" if hold else "queued"
            inserted = await db.execute(
                insert(MarketoSync)
                .values(
                    lead_id=lead.id,
                    event_id=lead.event_id,
                    connection_id=connection.id,
                    state=state,
                    hold_reason=hold,
                    next_attempt_at=stamp if state == "queued" else None,
                    snapshot_lead_updated_at=lead.updated_at,
                )
                .on_conflict_do_nothing(index_elements=["lead_id"])
                .returning(MarketoSync.lead_id)
            )
            if inserted.scalar_one_or_none() is not None:  # else a concurrent sweep made it
                created += 1
                evaluated += 1
            continue
        _apply(row, _decide(row, lead, event, connection, facts), lead, stamp)
        evaluated += 1
    await db.flush()
    return SweepBatch(candidates=len(ids), evaluated=evaluated, created=created, last=ids[-1])


# --- lead deletion (MKT-3, MKT-4) ----------------------------------------------------------- #


async def forget_lead(db: AsyncSession, lead: Lead) -> None:
    """Delete a lead's sync row, and its Marketo person when no other row is bound to it: the
    last lead takes the binding with it (MKT-3). The caller holds the lead lock and, for a
    photo, the image lock; this takes the sync rows and then the person, in the total lock
    order. The email group is marked first, because this lead's decline may be what holds the
    others."""
    if lead.email:
        await consent.mark_group_reevaluate(db, lead.event_id, lead.email)
    row = (
        await db.execute(
            select(MarketoSync.person_id).where(MarketoSync.lead_id == lead.id).with_for_update()
        )
    ).first()
    if row is None:
        return
    person_id = row.person_id
    if person_id is not None:
        await db.execute(
            select(MarketoPerson.id).where(MarketoPerson.id == person_id).with_for_update()
        )
    await db.execute(delete(MarketoSync).where(MarketoSync.lead_id == lead.id))
    if person_id is not None:
        await db.execute(
            delete(MarketoPerson).where(
                MarketoPerson.id == person_id,
                ~exists().where(MarketoSync.person_id == person_id),
            )
        )


# --- the enable gate and the settings (MKT-5) ----------------------------------------------- #


class MarketoSettingsInvalid(Exception):
    """A refused Marketo setting with a user-facing sentence (422)."""


class MarketoCheckRequired(Exception):
    """Enabling needs a passing Check for the current connection, program, and status."""


class MarketoCheckStale(Exception):
    """The settings or the connection changed while Marketo answered: nothing was stored."""


class MarketoUnavailable(Exception):
    """Marketo is disabled in this deployment (`MARKETO_PROVIDER=disabled`)."""


class ProgramLinked(MarketoSettingsInvalid):
    """The program belongs to another event (one program, one event): names that event."""

    def __init__(self, program_id: int, event_id: uuid.UUID | None, event_name: str | None):
        other = f"the event “{event_name}”" if event_name is not None else "another event"
        super().__init__(
            f"Program {program_id} is already linked to {other}. One Marketo program belongs "
            "to one event."
        )
        self.program_id, self.event_id, self.event_name = program_id, event_id, event_name


_MAX_PROGRAM_ID = 2**31 - 1  # INTEGER
# The partial unique index on event.marketo_program_id (migration 0028): every event, archived
# ones included, whatever the connection.
PROGRAM_INDEX = "uq_event_marketo_program_id"


async def linked_event(
    db: AsyncSession, program_id: int, *, other_than: uuid.UUID | None = None
) -> tuple[uuid.UUID, str] | None:
    """The event that has the program, as (id, name), or None."""
    query = select(Event.id, Event.name).where(Event.marketo_program_id == program_id)
    if other_than is not None:
        query = query.where(Event.id != other_than)
    row = (await db.execute(query.order_by(Event.created_at).limit(1))).first()
    return None if row is None else (row.id, row.name)


def _clean(
    program_id: int | None, member_status: str | None, hot_status: str | None
) -> tuple[int | None, str | None, str | None]:
    if program_id is not None and (
        isinstance(program_id, bool)
        or not isinstance(program_id, int)
        or not 1 <= program_id <= _MAX_PROGRAM_ID
    ):
        raise MarketoSettingsInvalid("Enter the Marketo program id as a positive whole number.")
    if member_status is not None:
        member_status = member_status.strip() or None
    if member_status is not None and len(member_status) > 80:
        raise MarketoSettingsInvalid("Enter a member status of 80 characters or fewer.")
    if hot_status is not None:
        hot_status = hot_status.strip() or None
    if hot_status is not None and len(hot_status) > 80:
        raise MarketoSettingsInvalid("Enter a hot-lead status of 80 characters or fewer.")
    # Whichever field changed. Check does not repeat this rule.
    if hot_status is not None and hot_status == member_status:
        raise MarketoSettingsInvalid(
            "Pick a hot-lead status that differs from the member status, or pick No hot-lead "
            "status."
        )
    return program_id, member_status, hot_status


def _set_snapshot(event: Event, program: ProgramInfo | None) -> None:
    """The program as a passing Check saw it, or nothing (None)."""
    event.marketo_program_name = program and program.name
    event.marketo_program_type = program and program.type
    event.marketo_program_channel = program and program.channel
    event.marketo_program_url = program and program.url
    event.marketo_sfdc_campaign_id = program and program.sfdc_id
    event.marketo_sfdc_campaign_name = program and program.sfdc_name


async def _mark_event(db: AsyncSession, event_id: uuid.UUID) -> None:
    """Ask the sweep to re-check every sync row of the event, in the one multi-row lock order."""
    await consent._mark_reevaluate(db, MarketoSync.event_id == event_id)


async def set_marketo_settings(
    db: AsyncSession,
    *,
    actor: CurrentUser,
    request_id: str,
    event_id: uuid.UUID,
    program_id: int | None,
    member_status: str | None,
    hot_member_status: str | None,
    dry_run: bool,
    enabled: bool,
    expected_revision: int | None = None,
) -> Event:
    """Save an event's Marketo settings: the whole form, like every event configuration write.
    `hot_member_status` None is "No hot-lead status".

    A new program, member status, or hot status (set, changed, or cleared) is a retarget: it
    clears the stored Check and disables the event, whatever the form asked, because the Check
    proved the old target only. `enabled` can become true only with a stored Check for this
    connection, program, and statuses. A new program id clears what the last Check saw of the
    old one, and is refused while another event has it: a read names that event, and when two
    saves race, the unique index refuses the second, which then names the first. A hot status
    equal to the member status is refused. Every change bumps `marketo_config_generation` and
    marks the event's sync rows for the sweep, in the same transaction.

    Raises MarketoSettingsInvalid (ProgramLinked), MarketoCheckRequired,
    events.EventNotFound / EventChanged."""
    program_id, member_status, hot_status = _clean(program_id, member_status, hot_member_status)
    if enabled and (program_id is None or member_status is None):
        raise MarketoSettingsInvalid("Set the program and the member status first.")
    event = await event_ops.lock_event(db, event_id, expected_revision=expected_revision)
    changed = []
    if program_id != event.marketo_program_id:
        changed.append("marketo_program_id")
        if program_id is not None and (
            linked := await linked_event(db, program_id, other_than=event.id)
        ):
            raise ProgramLinked(program_id, *linked)
    if member_status != event.marketo_member_status:
        changed.append("marketo_member_status")
    if hot_status != event.marketo_hot_member_status:
        changed.append("marketo_hot_member_status")
    if bool(dry_run) != event.marketo_dry_run:
        changed.append("marketo_dry_run")
    retarget = (program_id, member_status, hot_status) != (
        event.marketo_program_id,
        event.marketo_member_status,
        event.marketo_hot_member_status,
    )
    if retarget:
        enabled = False
        changed += [
            name
            for name in ("marketo_checked_at", "marketo_check_digest")
            if getattr(event, name) is not None
        ]
    elif enabled and not event.marketo_enabled:
        fp = connection_fingerprint(settings)
        if (
            fp is None
            or event.marketo_checked_at is None
            or event.marketo_check_digest
            != check_digest(fp, program_id, member_status, hot_status)
        ):
            raise MarketoCheckRequired()
    if bool(enabled) != event.marketo_enabled:
        changed.append("marketo_enabled")
    if not changed:
        return event
    try:
        # A savepoint, so that a refusal by the index leaves the transaction usable to name
        # the other event; its rollback also expires what was assigned here.
        async with db.begin_nested():
            if retarget:
                event.marketo_checked_at = event.marketo_check_digest = None
            if "marketo_program_id" in changed:
                _set_snapshot(event, None)
            event.marketo_program_id, event.marketo_member_status = program_id, member_status
            event.marketo_hot_member_status = hot_status
            event.marketo_dry_run, event.marketo_enabled = bool(dry_run), bool(enabled)
            event.marketo_config_generation += 1
            event_ops.bump(event)
            await db.flush()
    except IntegrityError as exc:
        if PROGRAM_INDEX not in str(exc.orig):
            raise
        await db.refresh(event)  # as stored: callers still read it after the refusal
        linked = await linked_event(db, program_id, other_than=event_id)
        raise ProgramLinked(program_id, *(linked or (None, None))) from None
    await _mark_event(db, event.id)
    await activity.record(
        db,
        actor_id=actor.id,
        action="event.marketo_settings_changed",
        target_type="event",
        target_id=event.id,
        request_id=request_id,
        changed_fields=changed,
    )
    return event


# --- Check and connection adoption (MKT-1, MKT-3, MKT-5) ------------------------------------ #


@dataclass(frozen=True)
class CheckResult:
    checked_at: datetime
    adopted: int  # rows moved from an earlier connection to the current one
    # The Conference Notes field's length in characters, as Describe gave it; None when
    # Describe gave none or the field is not sent.
    notes_length: int | None = None


class MarketoFieldRefused(MarketoError):
    """A Check's field failure (`field_not_found`, `field_not_writable`) and the API name of the
    field. The name comes from settings or `_REST_FIELDS`, never from Marketo's answer."""

    def __init__(self, code: str, field: str):
        super().__init__(code)
        self.field = field

    def __reduce__(self):
        return (type(self), (self.code, self.field))


def _check_fields(described: Mapping[str, FieldInfo]) -> int | None:
    """The field rule a Check applies to Describe (BDFL M15): every field a push can write is
    in Marketo, updateable, and of a type that takes text: string, text, or textarea, and for a
    standard field also the type Marketo gives it (email, phone). A custom field with no name
    in settings is not checked. It does not prove that the API user's role may write them.
    Returns the Conference Notes field's length (`CheckResult.notes_length`). Raises
    MarketoFieldRefused for the first field that fails."""
    custom = custom_fields()
    for name in written_fields():
        field = described.get(name)
        if field is None:
            raise MarketoFieldRefused("field_not_found", name)
        types = _TEXT_TYPES
        if name not in custom:
            types = types | {_STANDARD_TYPES.get(name, "string")}
        if not field.updateable or field.data_type not in types:
            raise MarketoFieldRefused("field_not_writable", name)
    notes = custom[0]
    return described[notes].length if notes is not None else None


async def _describe(client: MarketoClient) -> dict[str, FieldInfo]:
    """Describe, within CHECK_TIMEOUT of its own: an admin waits on the Check."""
    timed_out = False
    try:
        async with asyncio.timeout(CHECK_TIMEOUT):
            return await client.describe_lead_fields()
    except TimeoutError:
        timed_out = True
    if timed_out:  # raised outside the except block, so the error has no context to print
        raise MarketoError("timeout")


def _check_statuses(
    channel: ChannelInfo | None, member_status: str, hot_status: str | None, kept: set[str]
) -> None:
    """The one rule a Check applies to the channel it read (BDFL M12). The member status and the
    hot status must be in the channel, not marked hidden (`hidden` absent is visible), and have
    a step, and the hot status's step must be the member status's or a later one: two statuses
    may share a step. A status that the event's rows keep needs only its name (M11). Steps are
    compared here only; the worker and the kept rule compare names. Raises MarketoError."""
    if channel is None:
        raise MarketoError("channel_unreadable")
    found: dict[str, ChannelStatus] = {}
    for status in channel.statuses:
        found.setdefault(status.name, status)
    picked = [name for name in (member_status, hot_status) if name is not None]
    if not {*picked, *kept} <= found.keys():
        raise MarketoError("status_not_found")
    if any(found[name].hidden is True for name in picked):
        raise MarketoError("status_hidden")
    if any(found[name].step is None for name in picked):
        raise MarketoError("channel_unreadable")
    if hot_status is not None and found[hot_status].step < found[member_status].step:
        raise MarketoError("status_order")


async def check_event(
    client: MarketoClient,
    *,
    actor: CurrentUser,
    request_id: str,
    event_id: uuid.UUID,
    expected_revision: int | None = None,
    sessions=SessionLocal,
) -> CheckResult:
    """Check the event's program and status against Marketo and store the result, then adopt
    the event's rows from any earlier connection.

    No transaction is open while Marketo answers (MKT-1): the settings are read and committed
    first, and the result is stored in a second transaction only if the settings and the
    connection are still the ones that were checked. So call this outside a request
    transaction. The statuses must pass `_check_statuses` against the channel the client read,
    with no other call. Then the lead fields must pass `_check_fields` against one Describe
    call; the stored digest binds the custom field names it checked. A
    failed Check raises the client's MarketoError (MarketoFieldRefused for a field) and stores
    nothing; a passing
    one also stores the program it read on the event (name, type, channel, URL, SFDC campaign),
    and the program and channel in the program cache. It also ends a config pause: the rows
    held `marketo_config` queue again at the next sweep, and rows that a config error failed
    queue again now. With
    `expected_revision`, it checks only the revision the caller showed: the revision is read
    with the program and the status, before any call, and before the registry update, which
    disables the event (and so moves its revision) when the connection has just changed.

    Raises MarketoUnavailable, MarketoSettingsInvalid, MarketoCheckStale, MarketoError,
    events.EventNotFound, events.EventChanged."""
    async with sessions() as db, db.begin():
        if connection_fingerprint(settings) is None:
            raise MarketoUnavailable()
        shown = (
            await db.execute(
                select(
                    Event.configuration_revision,
                    Event.marketo_program_id,
                    Event.marketo_member_status,
                    Event.marketo_hot_member_status,
                ).where(Event.id == event_id)
            )
        ).first()
        if shown is None:
            raise event_ops.EventNotFound()
        if expected_revision is not None and shown.configuration_revision != expected_revision:
            raise event_ops.EventChanged(shown.configuration_revision)
        connection = await register_connection(db)
        program_id, member_status = shown.marketo_program_id, shown.marketo_member_status
        hot_status = shown.marketo_hot_member_status
        if program_id is None or member_status is None:
            raise MarketoSettingsInvalid("Set the program and the member status first.")
        # The statuses the event's rows keep in this program, on this connection (an earlier
        # connection's rows forget theirs when this Check adopts them).
        kept = set(
            (
                await db.execute(
                    select(MarketoSync.kept_member_status)
                    .where(
                        MarketoSync.event_id == event_id,
                        MarketoSync.connection_id == connection.id,
                        MarketoSync.sent_program_id == program_id,
                        MarketoSync.kept_member_status.is_not(None),
                    )
                    .distinct()
                )
            ).scalars()
        )
    checked = await client.check(program_id, member_status)
    _check_statuses(checked and checked.channel, member_status, hot_status, kept)
    notes_length = _check_fields(await _describe(client))
    async with sessions() as db, db.begin():
        current = await register_connection(db)
        event = await event_ops.lock_event(db, event_id)
        if current != connection or (
            event.marketo_program_id,
            event.marketo_member_status,
            event.marketo_hot_member_status,
        ) != (program_id, member_status, hot_status):
            raise MarketoCheckStale()
        stamp = now()
        event.marketo_checked_at = stamp
        event.marketo_check_digest = check_digest(
            connection.fp, program_id, member_status, hot_status
        )
        event.marketo_config_failed_at = None  # Marketo takes this program and status now
        # The program's name is the event's campaign (events.campaign_for), so a Check that
        # changes what an event response shows moves the revision, and a form opened before it
        # gets the conflict panel. A re-Check that reads the same program moves nothing.
        seen = (
            event.marketo_program_name,
            event.marketo_sfdc_campaign_id,
            event.marketo_sfdc_campaign_name,
        )
        _set_snapshot(event, checked and checked.program)
        if seen != (
            event.marketo_program_name,
            event.marketo_sfdc_campaign_id,
            event.marketo_sfdc_campaign_name,
        ):
            event_ops.bump(event)
        await db.flush()
        adopted = await adopt_connection(db, event, connection)
        await _release_config_failures(db, event.id)
        from app.core import marketo_assets  # it imports this module

        await marketo_assets.store_checked(db, connection.id, checked)
        await activity.record(
            db,
            actor_id=actor.id,
            action="event.marketo_checked",
            target_type="event",
            target_id=event.id,
            request_id=request_id,
            changed_fields=["marketo_checked_at", "marketo_check_digest"],
            counts={"adopted": adopted},
        )
    return CheckResult(checked_at=stamp, adopted=adopted, notes_length=notes_length)


# What a row forgets when it moves to another connection: every remote fact, the binding, and
# the attempts spent against the old instance.
_ADOPTION_RESET = {
    "person_id": None,
    "phase": None,
    "target_generation": None,
    "sent_lead_updated_at": None,
    "sent_payload_digest": None,
    "sent_mode": None,
    "upsert_outcome": None,
    "upsert_code": None,
    "membership_outcome": None,
    "membership_code": None,
    "sent_program_id": None,
    "sent_member_status": None,
    "kept_member_status": None,
    "last_error": None,
    "last_attempt_at": None,
    "synced_at": None,
    "attempts": 0,
    "retries": 0,
    "claim_token": None,
    "claim_at": None,
    "started_at": None,
    "snapshot_payload_digest": None,
    "reevaluate_at": None,
}


async def adopt_connection(db: AsyncSession, event: Event, connection: Connection) -> int:
    """Move the event's rows from earlier connections to `connection` (MKT-3): unbound, with
    no phase, sent facts, or outcomes, and the state their fresh eligibility gives (queued
    rows start again with a lookup and a full run). The caller holds the event lock and has
    just stored a passing Check for `connection`. Running rows are taken too: clearing the
    claim token fences out a worker still talking to the old instance. Persons of the old
    connection stay until the purge. Returns the number of rows adopted."""
    s = MarketoSync
    stale = and_(s.event_id == event.id, s.connection_id != connection.id)
    leads = list(
        (
            await db.execute(
                select(Lead)
                .where(Lead.id.in_(select(s.lead_id).where(stale)))
                .order_by(Lead.id)
                .with_for_update(read=True)
                .execution_options(populate_existing=True)
            )
        ).scalars()
    )
    if not leads:
        return 0
    rows = {
        row.lead_id: row
        for row in (
            await db.execute(
                select(s)
                .where(s.lead_id == any_(_uuid_array(lead.id for lead in leads)), stale)
                .order_by(s.lead_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalars()
    }
    leads = [lead for lead in leads if lead.id in rows]
    facts = await _lead_facts(db, leads)
    stamp = now()
    for lead in leads:
        row = rows[lead.id]
        before = (row.state, row.hold_reason)
        for column, value in _ADOPTION_RESET.items():
            setattr(row, column, value)
        row.connection_id, row.state, row.hold_reason = connection.id, "queued", None
        _apply(row, _decide(row, lead, event, connection, facts), lead, stamp, before)
    await db.flush()
    return len(rows)


async def _release_config_failures(db: AsyncSession, event_id: uuid.UUID) -> int:
    """After a passing Check: the event's rows that a config error failed (before such an
    error paused the event instead) queue again, as at an admin Retry, and a failed outcome
    goes back to NULL with its code, so a hold that comes and goes cannot restore the failure.
    Such a row that a hold took meanwhile (a gate or a lead hold keeps the failed outcome)
    keeps its hold, loses the failure, and is marked for the sweep. The caller holds the event
    lock. Returns the number of rows."""
    s = MarketoSync
    failed = or_(s.upsert_outcome == "failed", s.membership_outcome == "failed")
    ids = list(
        (
            await db.execute(
                select(s.lead_id)
                .where(
                    s.event_id == event_id,
                    or_(s.state == "failed", and_(s.state == "held", failed)),
                    or_(s.last_error.in_(CONFIG_ERRORS), s.membership_code == 1025),
                )
                .order_by(s.lead_id)
                .with_for_update()
            )
        ).scalars()
    )
    if ids:
        await db.execute(
            update(s)
            .where(s.lead_id == any_(_uuid_array(ids)))
            .values(
                state=case((s.state == "held", s.state), else_="queued"),
                attempts=0,
                retries=0,
                claim_at=None,
                last_error=None,
                upsert_outcome=_unless_failed(s.upsert_outcome, s.upsert_outcome),
                upsert_code=_unless_failed(s.upsert_outcome, s.upsert_code),
                membership_outcome=_unless_failed(s.membership_outcome, s.membership_outcome),
                membership_code=_unless_failed(s.membership_outcome, s.membership_code),
                next_attempt_at=case((s.state == "held", s.next_attempt_at), else_=func.now()),
                queued_at=case((s.state == "held", s.queued_at), else_=func.now()),
                updated_at=case((s.state == "held", s.updated_at), else_=func.now()),
                reevaluate_at=func.clock_timestamp(),
            )
        )
    return len(ids)


# --- the retired-connection purge (MKT-3) --------------------------------------------------- #

RETIRED_PURGE_AFTER = timedelta(days=30)
PURGE_BATCH = 500


@dataclass(frozen=True)
class PurgeResult:
    unbound: int  # sync rows whose binding was cleared
    deleted: int  # persons deleted


async def purge_retired_persons(db: AsyncSession, *, limit: int = PURGE_BATCH) -> PurgeResult:
    """One batch of the purge: persons of connections retired more than 30 days ago. Their
    sync rows lose the binding first (the foreign key refuses a dangling one), in the lock
    order sync row -> person; the rows themselves stay, held until a Check adopts them and an
    admin enables the event again.
    The configured connection is never purged, whatever its `retired_at` says: switching
    back to it makes it current again with its bindings, and the registry may not have
    noticed yet. Never waits on a lock: a locked row or person waits for the next run."""
    p, s = MarketoPerson, MarketoSync
    expired = select(MarketoConnection.id).where(
        MarketoConnection.retired_at < func.now() - RETIRED_PURGE_AFTER
    )
    configured = connection_fingerprint(settings)
    if configured is not None:
        expired = expired.where(MarketoConnection.connection_fp != configured)
    bound = list(
        (
            await db.execute(
                select(s.lead_id)
                .join(p, p.id == s.person_id)
                .where(p.connection_id.in_(expired))
                .order_by(s.lead_id)
                .limit(limit)
                .with_for_update(of=s, skip_locked=True)
            )
        ).scalars()
    )
    if bound:
        await db.execute(
            update(s).where(s.lead_id == any_(_uuid_array(bound))).values(person_id=None)
        )
    unreferenced = ~exists().where(s.person_id == p.id)
    persons = list(
        (
            await db.execute(
                select(p.id)
                .where(p.connection_id.in_(expired), unreferenced)
                .order_by(p.id)
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
        ).scalars()
    )
    if persons:
        await db.execute(delete(p).where(p.id == any_(_uuid_array(persons)), unreferenced))
    return PurgeResult(unbound=len(bound), deleted=len(persons))


# --- Retry (MKT-4) -------------------------------------------------------------------------- #


async def retry_failed(
    db: AsyncSession,
    *,
    actor: CurrentUser,
    request_id: str,
    event_id: uuid.UUID | None,
    lead_ids: Sequence[uuid.UUID] | None = None,
) -> int:
    """Admin Retry: the event's failed rows (all, or those of `lead_ids`) get their attempts
    back, start the errors in a row again, and queue again; `event_id=None` retries the failed
    rows of every event, with one activity row per event. A row that failed at
    `phase='upserted'` resumes at membership; the upsert is never repeated. The failed claim
    no longer counts against the row (`claim_at` is cleared), so a hold that comes and goes
    does not undo the Retry. The sweep re-checks each row. Returns the number of rows; zero
    records nothing."""
    if (
        event_id is not None
        and (await db.execute(select(Event.id).where(Event.id == event_id))).first() is None
    ):
        raise event_ops.EventNotFound()
    s = MarketoSync
    query = select(s.lead_id, s.event_id).where(s.state == "failed")
    if event_id is not None:
        query = query.where(s.event_id == event_id)
    if lead_ids is not None:
        query = query.where(s.lead_id == any_(_uuid_array(lead_ids)))
    rows = (await db.execute(query.order_by(s.lead_id).with_for_update())).all()
    ids = [row.lead_id for row in rows]
    if not ids:
        return 0
    per_event: dict[uuid.UUID, int] = {}
    for row in rows:
        per_event[row.event_id] = per_event.get(row.event_id, 0) + 1
    await db.execute(
        update(s)
        .where(s.lead_id == any_(_uuid_array(ids)))
        .values(
            state="queued",
            attempts=0,
            retries=0,
            claim_at=None,
            last_error=None,
            next_attempt_at=func.now(),
            queued_at=func.now(),
            updated_at=func.now(),
            reevaluate_at=func.clock_timestamp(),
        )
    )
    for retried_event, count in sorted(per_event.items()):
        await activity.record(
            db,
            actor_id=actor.id,
            action="marketo.retry_requested",
            target_type="event",
            target_id=retried_event,
            request_id=request_id,
            counts={"rows": count},
        )
    return len(ids)


# --- the claim (MKT-4) ---------------------------------------------------------------------- #

CLAIM_BATCH = 100
# A claim this old belongs to a worker that died. The sync cron's timeout (app.worker) cuts a
# live run off before it.
CLAIM_STALE_AFTER = timedelta(minutes=30)
STALE_CLAIM_ERROR = "stale_claim: the worker did not finish"


@dataclass(frozen=True)
class Claim:
    """A worker's hold on one row. Every write it makes names `token`."""

    lead_id: uuid.UUID
    event_id: uuid.UUID
    token: uuid.UUID
    attempts: int
    retries: int  # Marketo-side transient errors in a row before this claim
    generation: int  # the event's marketo_config_generation when claimed
    lead_updated_at: datetime
    payload_digest: str


def _claimable(stale_after: timedelta):
    s = MarketoSync
    return and_(
        or_(
            and_(s.state == "queued", s.next_attempt_at <= func.now()),
            and_(s.state == "running", s.started_at < func.now() - stale_after),
        ),
        s.attempts < settings.marketo_max_tries,
    )


def _fenced(claim: Claim):
    return and_(MarketoSync.lead_id == claim.lead_id, MarketoSync.claim_token == claim.token)


async def claim_rows(
    db: AsyncSession, *, limit: int = CLAIM_BATCH, stale_after: timedelta = CLAIM_STALE_AFTER
) -> list[Claim]:
    """Claim due queued rows, and running rows whose claim went stale, within the attempts
    bound (the durable retry budget, never ARQ's). A claim takes a new token, stamps
    `claim_at`/`started_at`, spends an attempt, and snapshots the lead version and payload
    digest under the lead's share lock. A stale claim with no attempts left fails instead.
    Never waits on a lock.

    Invariant: the claim never writes `next_attempt_at`. The row keeps the due time it had
    before the claim, so a refund can be an exact undo, and the run orders its events by it."""
    s = MarketoSync
    spent = list(
        (
            await db.execute(
                select(s.lead_id)
                .where(
                    s.state == "running",
                    s.started_at < func.now() - stale_after,
                    s.attempts >= settings.marketo_max_tries,
                )
                .order_by(s.lead_id)
                .with_for_update(skip_locked=True)
            )
        ).scalars()
    )
    if spent:
        await db.execute(
            update(s)
            .where(s.lead_id == any_(_uuid_array(spent)))
            .values(
                state="failed",
                claim_token=None,
                retries=0,
                last_error=STALE_CLAIM_ERROR,
                updated_at=now(),
            )
        )
    # The candidates are locked as they are picked, skipping rows that another claimer holds,
    # so a concurrent claimer takes the next due rows instead of none. This takes sync rows
    # before leads, the reverse of the total order, but every lock here is SKIP LOCKED: the
    # claim never waits, so it cannot be part of a deadlock.
    ids = list(
        (
            await db.execute(
                select(s.lead_id)
                .where(_claimable(stale_after))
                .order_by(s.next_attempt_at, s.lead_id)
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
        ).scalars()
    )
    if not ids:
        return []
    leads = {
        lead.id: lead
        for lead in (
            await db.execute(
                select(Lead)
                .where(Lead.id == any_(_uuid_array(ids)))
                .order_by(Lead.id)
                .with_for_update(read=True, skip_locked=True)
                .execution_options(populate_existing=True)
            )
        ).scalars()
    }
    locked = list(
        (
            await db.execute(
                select(s.lead_id)
                .where(s.lead_id == any_(_uuid_array(leads)), _claimable(stale_after))
                .order_by(s.lead_id)
                .with_for_update(skip_locked=True)
            )
        ).scalars()
    )
    if not locked:
        return []
    batch = [leads[lead_id] for lead_id in locked]
    custom = {
        lead_id: {cv.key: cv.value for cv in cvs}
        for lead_id, cvs in (await custom_values_by_lead(db, locked)).items()
    }
    digests = [
        payload_digest(marketo_payload(lead, custom.get(lead.id, {}))) for lead in batch
    ]
    snapshot = select(
        func.unnest(_uuid_array(locked)).label("lead_id"),
        func.unnest(literal(digests, type_=ARRAY(String))).label("digest"),
    ).subquery()
    claimed = await db.execute(
        update(s)
        .where(
            s.lead_id == snapshot.c.lead_id,
            Lead.id == s.lead_id,
            Event.id == s.event_id,
            _claimable(stale_after),
        )
        .values(
            state="running",
            claim_token=func.gen_random_uuid(),
            claim_at=func.now(),
            started_at=func.now(),
            attempts=s.attempts + 1,
            snapshot_lead_updated_at=Lead.updated_at,
            snapshot_payload_digest=snapshot.c.digest,
            updated_at=case((s.state != "running", func.now()), else_=s.updated_at),
        )
        .returning(
            s.lead_id,
            s.event_id,
            s.claim_token,
            s.attempts,
            s.retries,
            Event.marketo_config_generation,
            s.snapshot_lead_updated_at,
            s.snapshot_payload_digest,
        )
    )
    return sorted(
        (
            Claim(
                lead_id=r[0],
                event_id=r[1],
                token=r[2],
                attempts=r[3],
                retries=r[4],
                generation=r[5],
                lead_updated_at=r[6],
                payload_digest=r[7],
            )
            for r in claimed.all()
        ),
        key=lambda c: c.lead_id,
    )


async def release_claim(
    db: AsyncSession,
    claim: Claim,
    *,
    hold_reason: str | None = None,
    not_before: Any = None,
    error: str | None = None,
    looked_up: bool = False,
    retried: bool = False,
) -> bool:
    """Give a claimed row back before anything was disclosed: held with the reason a
    re-validation found, or queued again. The claim does not count as an attempt, because
    Marketo saw nothing: the attempt is refunded and `claim_at` cleared, so an earlier
    failure cannot come back through a hold. A refund is an exact undo: the row keeps the due
    time it had before the claim (the claim never writes it), unless `not_before` sets a
    throttle's backoff or a lease's wait. `error` is a fixed
    message for `last_error`; `looked_up` dates a hold that a Marketo lookup decided
    (`last_attempt_at` is a suppression's as-of); `retried` counts one more error in a row
    (`retries`), for a run that a connection-wide error stopped. False when the claim was
    taken over: then nothing is written."""
    if hold_reason is not None and hold_reason not in HOLD_REASONS:
        raise ValueError(f"unknown hold reason {hold_reason!r}")
    s = MarketoSync
    values: dict[str, Any] = {
        "state": "held" if hold_reason else "queued",
        "hold_reason": hold_reason,
        "claim_token": None,
        "claim_at": None,
        "attempts": func.greatest(s.attempts - 1, 0),
        "updated_at": func.now(),
    }
    if hold_reason is None and not_before is not None:
        values["next_attempt_at"] = not_before  # a throttle's backoff, or a lease's wait
    if error is not None:
        values["last_error"] = error
    if looked_up:
        values["last_attempt_at"] = func.now()
    if retried:
        values["retries"] = s.retries + 1
    released = await db.execute(
        update(s).where(_fenced(claim)).values(**values).returning(s.lead_id)
    )
    return released.first() is not None


# --- the dry run (MKT-4) -------------------------------------------------------------------- #


@dataclass(frozen=True)
class PreviewField:
    name: str
    size: int  # UTF-8 bytes of the value; the value itself is never kept


@dataclass(frozen=True)
class DryRunPreview:
    """What a push would send, without the values: the partition, each field's name and
    size, and the encoded record size (MKT-1's 900 KB request limit counts it)."""

    partition: Literal["createOrUpdate", "updateOnly"]
    fields: tuple[PreviewField, ...]
    record_bytes: int


def dry_run_preview(payload: Mapping[str, str], *, marketo_lead_id: int | None) -> DryRunPreview:
    """A pure function of the payload, so the portal can show it for any row on demand
    (the row stores no field names or sizes). A bound person is updated by id, so its
    record carries `id`; an unbound one is created or updated by email."""
    record: dict[str, object] = dict(payload)
    if marketo_lead_id is not None:
        record["id"] = marketo_lead_id
    encoded = json.dumps(record, separators=(",", ":"), ensure_ascii=False).encode()
    return DryRunPreview(
        partition="updateOnly" if marketo_lead_id is not None else "createOrUpdate",
        fields=tuple(
            PreviewField(name=name, size=len(str(value).encode()))
            for name, value in sorted(record.items())
        ),
        record_bytes=len(encoded),
    )


@dataclass(frozen=True)
class DryRunOutcome:
    recorded: bool  # False: released (state says why) or the claim was lost (state None)
    state: str | None
    hold_reason: str | None
    preview: DryRunPreview | None  # returned to the caller, never stored


def _unless_failed(outcome, column):
    return case((outcome == "failed", None), else_=column)


async def run_dry(db: AsyncSession, claim: Claim, connection: Connection) -> DryRunOutcome:
    """A dry run of one claimed row: MKT-4 step (1) and the payload build, then the record.
    It takes no client and so makes no call. Re-validation under the lead lock: the event is
    live, still in dry run, at the claimed generation, and the lead is eligible (group holds
    included); a row that fails is released with its reason. The record is the facts the
    sweep needs and no values: `state='dry_run'`, `phase='complete'`, `sent_mode='dry_run'`,
    the payload digest and lead version, and the generation. A finished run gives the
    attempts back and retires a failed outcome of an earlier live run, so the sweep cannot
    restore that failure through a hold. Every write is fenced by the claim token."""
    lost = DryRunOutcome(recorded=False, state=None, hold_reason=None, preview=None)
    lead = (
        await db.execute(
            select(Lead)
            .where(Lead.id == claim.lead_id)
            .with_for_update(read=True)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    row = (
        await db.execute(
            select(MarketoSync)
            .where(_fenced(claim))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if lead is None or row is None:
        return lost
    event = (
        await db.execute(
            select(Event).where(Event.id == row.event_id).execution_options(populate_existing=True)
        )
    ).scalar_one()
    facts = await _lead_facts(db, [lead])
    hold = _lead_hold(row, lead, event, connection, facts)
    if hold is not None:
        await release_claim(db, claim, hold_reason=hold)
        return DryRunOutcome(recorded=False, state="held", hold_reason=hold, preview=None)
    if not event.marketo_dry_run or event.marketo_config_generation != claim.generation:
        await release_claim(db, claim)
        return DryRunOutcome(recorded=False, state="queued", hold_reason=None, preview=None)
    payload = marketo_payload(lead, facts.custom.get(lead.id, {}))
    marketo_lead_id = None
    if row.person_id is not None:
        marketo_lead_id = (
            await db.execute(
                select(MarketoPerson.marketo_lead_id).where(MarketoPerson.id == row.person_id)
            )
        ).scalar_one_or_none()
    preview = dry_run_preview(payload, marketo_lead_id=marketo_lead_id)
    s = MarketoSync
    stamp = now()
    recorded = await db.execute(
        update(s)
        .where(_fenced(claim))
        .values(
            state="dry_run",
            hold_reason=None,
            phase="complete",
            sent_mode="dry_run",
            sent_payload_digest=payload_digest(payload),
            sent_lead_updated_at=lead.updated_at,
            target_generation=claim.generation,
            claim_token=None,
            attempts=0,
            retries=0,
            upsert_outcome=_unless_failed(s.upsert_outcome, s.upsert_outcome),
            upsert_code=_unless_failed(s.upsert_outcome, s.upsert_code),
            membership_outcome=_unless_failed(s.membership_outcome, s.membership_outcome),
            membership_code=_unless_failed(s.membership_outcome, s.membership_code),
            last_error=None,
            last_attempt_at=stamp,
            updated_at=stamp,
            # A mark made during the run asks for another look; one made before it is done.
            reevaluate_at=case((s.reevaluate_at <= s.claim_at, None), else_=s.reevaluate_at),
        )
        .returning(s.lead_id)
    )
    if recorded.first() is None:
        return lost
    return DryRunOutcome(recorded=True, state="dry_run", hold_reason=None, preview=preview)


# --- the sync worker (MKT-1, MKT-3, MKT-4) -------------------------------------------------- #

# Each Marketo call is bounded by 30 s (MKT-1), and a run starts no call that could end after
# its deadline: the deadline plus one call stays under the cron's timeout and the stale-claim
# age, so a live run keeps its claims. A run also stops when the client's 20-second window
# (app.core.marketo_budget) is spent. Either stop gives the unsent rows back, attempt refunded,
# and the next run resumes.
CALL_TIMEOUT_SECONDS = 30
RUN_DEADLINE_SECONDS = 20 * 60
# A row that waits on another worker's creation lease looks again this soon, or when the lease
# runs out, whichever comes first (MKT-3).
LEASE_RECHECK = timedelta(seconds=15)
CHANGED_DURING_SEND = "changed_during_send"
RECORD_TOO_LARGE = "record_too_large: over the Marketo request size limit"
EMAIL_NOT_LOOKUP_SAFE = "email_not_lookup_safe: an email with a comma cannot be looked up"
# A fault of the run itself (a bug, a lost connection). Fixed text: an exception's message can
# carry a lead's values, so it is never stored.
UNEXPECTED_ERROR = "unexpected_error"
# Marketo's own limits: they say nothing about the row, so they cost it no attempt.
_THROTTLES = frozenset({"rate_limit", "concurrency", "quota"})
# Errors that every request on this connection would get (BDFL M6): Marketo denies the API user
# (603), or the token endpoint refuses scanme's credentials. Its `http_status` is told from a
# REST call's by the operation that raised it. Rows that wait after one have this `last_error`.
TOKEN_REFUSED = (
    "token_refused: Marketo issued no access token; check the client id, secret, and base URL"
)
CONNECTION_ERRORS = (str(MarketoError("603")), TOKEN_REFUSED)
# Errors about the event's program or member status, not the lead: they pause the event. Only
# a Check raises the two field codes.
CONFIG_CODES = (
    "program_not_found",
    "status_not_found",
    "status_hidden",
    "status_order",
    "channel_not_found",
    "channel_unreadable",
    "unsupported_channel_name",
    "field_not_found",
    "field_not_writable",
    "1025",
)
CONFIG_ERRORS = tuple(str(MarketoError(code)) for code in CONFIG_CODES)


def backoff(error: MarketoError, attempts: int) -> timedelta:
    """How long a row waits after `error`: past Marketo's window for its throttles (606: 100
    calls in 20 s; 615: 10 concurrent requests; 607: the daily quota), to the next budget day
    when scanme's own daily budget is spent, and exponential in the attempts for a transient
    failure. Jittered, so a backlog does not come back in step. The wait is a
    `next_attempt_at`; the worker never sleeps."""
    if error.code == "daily_budget":
        at = now()
        return marketo_budget.next_reset(at) - at + timedelta(seconds=random.uniform(0, 600))
    base, spread = {"606": (20, 10), "615": (5, 10), "607": (3600, 600)}.get(
        error.code, (min(30 * 2 ** max(attempts - 1, 0), 900), 15)
    )
    return timedelta(seconds=base + random.uniform(0, spread))


def transient_backoff(retries: int) -> timedelta:
    """How long a row waits after a Marketo-side transient error that follows `retries` others
    in a row: a random time from zero (full jitter) up to 30 s doubled for each of them, and
    never more than MARKETO_MAX_BACKOFF_SECONDS. The wait is a `next_attempt_at`, so a 10 s
    tick does not shorten it."""
    ceiling = min(settings.marketo_max_backoff_seconds, 30 * 2 ** min(retries, 20))
    return timedelta(seconds=random.uniform(0, ceiling))


@dataclass(frozen=True)
class SyncRun:
    claimed: int
    synced: int
    calls: int


@dataclass
class _Push:
    """One claimed row on its way through a run."""

    claim: Claim
    kind: Literal["full", "membership"]
    email: str  # as stored on the lead; the payload sends it
    key: str  # Postgres lower(email)
    payload: dict[str, str]
    person_id: uuid.UUID | None = None
    person_key: str | None = None  # the person's email_lower
    marketo_lead_id: int | None = None  # set: update by id; None: create or update by email
    lease: uuid.UUID | None = None
    moves: bool = False  # the push moves the person to the lead's new email
    agreed: bool = True  # every other lead bound to the person carries this email
    sent: bool = False  # this run's upsert checkpoint for it committed
    # The membership the run sends, at the claimed generation: the program, the event's
    # member and hot statuses, the status for this lead, and whether it is the one the row
    # keeps (`kept_member_status`).
    program_id: int | None = None
    default_status: str | None = None
    hot_status: str | None = None
    status: str | None = None
    kept: bool = False


@dataclass(frozen=True)
class _Checked:
    row: MarketoSync
    lead: Lead
    event: Event
    payload: dict[str, str]


class _Stop(Exception):
    """End the run: Marketo throttled it or the daily budget is spent (`error`); the 20-second
    window or the run's deadline is spent, or a Marketo-side transient error ended a call
    (neither); or a connection-wide error ended a call (`pause`: the wait and the message)."""

    def __init__(
        self, error: MarketoError | None = None, *, pause: tuple[timedelta, str] | None = None
    ):
        super().__init__()
        self.error = error
        self.pause = pause

    def given_back(self) -> dict[str, Any]:
        """`release_claim`'s arguments for each row the stopped run gives back. After a
        connection-wide error every row waits the one pause, so the connection is tried again
        once, not row by row, and counts one more error in a row."""
        if self.pause is not None:
            delay, message = self.pause
            return {"not_before": func.now() + delay, "error": message, "retried": True}
        if self.error is None:
            return {}
        # A throttle's backoff does not grow with the attempts.
        return {"not_before": func.now() + backoff(self.error, 0), "error": str(self.error)}


def _connection_error(error: MarketoError) -> str | None:
    """The `last_error` of a connection-wide error (CONNECTION_ERRORS), or None."""
    if error.code == "603":
        return str(error)
    if error.code == "http_status" and error.operation == "token":
        return TOKEN_REFUSED
    return None


async def _connection_paused(db: AsyncSession, connection: Connection) -> bool:
    """A connection-wide error stopped an earlier run and its wait is not over: a row of this
    connection waits after one. Read-only."""
    s = MarketoSync
    return bool(
        (
            await db.execute(
                select(
                    exists().where(
                        s.connection_id == connection.id,
                        s.state == "queued",
                        s.last_error.in_(CONNECTION_ERRORS),
                        s.next_attempt_at > func.now(),
                    )
                )
            )
        ).scalar()
    )


def _code(code: str | None) -> int | None:
    return int(code) if code is not None and code.isdigit() else None


def _too_large(record: Mapping[str, object]) -> bool:
    try:
        chunk_records([record])
    except ValueError:
        return True
    return False


async def _folded(db: AsyncSession, values) -> dict[str, str]:
    """{value: Postgres lower(value)}: emails are grouped by one engine on both sides."""
    values = sorted(set(values))
    if not values:
        return {}
    rows = await db.execute(
        text("SELECT v, lower(v) FROM unnest(CAST(:values AS text[])) AS t(v)"),
        {"values": values},
    )
    return dict(rows.all())


async def _finish(db: AsyncSession, claim: Claim, **values) -> bool:
    """A fenced write that ends the claim; nothing is written when it was taken over. Any end
    but a transient error's (`_requeued_transient`) starts the errors in a row again."""
    values.setdefault("claim_token", None)
    values.setdefault("retries", 0)
    values.setdefault("updated_at", func.now())
    done = await db.execute(
        update(MarketoSync).where(_fenced(claim)).values(**values).returning(MarketoSync.lead_id)
    )
    return done.first() is not None


def _requeued(delay: timedelta, error: str | None) -> dict[str, Any]:
    """Queued again after a disclosure: the attempt counts, so the attempts bound ends it."""
    s = MarketoSync
    return {
        "state": case((s.attempts >= settings.marketo_max_tries, "failed"), else_="queued"),
        "next_attempt_at": func.now() + delay,
        "last_error": error,
        "last_attempt_at": func.now(),
    }


def _config_held(error: str) -> dict[str, Any]:
    """Held `marketo_config` after a config error: the event's settings are at fault, not the
    row, so the attempt is refunded, and a failed outcome of an earlier try is retired, as at
    a transient error, so the row never fails for it."""
    s = MarketoSync
    return {
        "state": "held",
        "hold_reason": "marketo_config",
        "attempts": func.greatest(s.attempts - 1, 0),
        "upsert_outcome": _unless_failed(s.upsert_outcome, s.upsert_outcome),
        "upsert_code": _unless_failed(s.upsert_outcome, s.upsert_code),
        "membership_outcome": _unless_failed(s.membership_outcome, s.membership_outcome),
        "membership_code": _unless_failed(s.membership_outcome, s.membership_code),
        "last_error": error,
        "last_attempt_at": func.now(),
    }


def _requeued_transient(retries: int, error: str) -> dict[str, Any]:
    """Queued again after a Marketo-side transient error (MKT-4 amendment) that follows
    `retries` others in a row, however many. Marketo saw the request, so this is not
    `release_claim`: `claim_at` and `last_attempt_at` date the try. The fault is Marketo's, not
    the row's, so the attempt is refunded and the row never fails for it; `retries` counts the
    errors in a row and sets the backoff. A failed outcome of an earlier try is retired, as a
    dry run does, so a hold that comes and goes cannot bring that failure back (`_next`). The
    health check's age rule shows an outage that lasts."""
    s = MarketoSync
    return {
        "state": "queued",
        "attempts": func.greatest(s.attempts - 1, 0),
        "retries": s.retries + 1,
        "next_attempt_at": func.now() + transient_backoff(retries),
        "upsert_outcome": _unless_failed(s.upsert_outcome, s.upsert_outcome),
        "upsert_code": _unless_failed(s.upsert_outcome, s.upsert_code),
        "membership_outcome": _unless_failed(s.membership_outcome, s.membership_outcome),
        "membership_code": _unless_failed(s.membership_outcome, s.membership_code),
        "last_error": error,
        "last_attempt_at": func.now(),
    }


async def _release_lease(db: AsyncSession, push: _Push) -> None:
    """Give the lease back. A person that Marketo never bound and no row points at
    is deleted: its email was never pushed (MKT-3 enumerates pushed emails only)."""
    if push.lease is None:
        return
    p = MarketoPerson
    await db.execute(
        update(p)
        .where(p.id == push.person_id, p.lease_token == push.lease)
        .values(lease_token=None, lease_expires_at=None)
    )
    await db.execute(
        delete(p).where(
            p.id == push.person_id,
            p.marketo_lead_id.is_(None),
            p.lease_token.is_(None),
            ~exists().where(MarketoSync.person_id == push.person_id),
        )
    )
    push.lease = None


async def _release_leases(db: AsyncSession, pushes) -> None:
    """After the sync row writes: persons come last in the lock order, in id order."""
    for push in sorted((p for p in pushes if p.lease), key=lambda p: p.person_id):
        await _release_lease(db, push)


# A lookup sends at most two emails per row (the lead's and its person's), 300 per request.
_LOOKUP_ROWS = MAX_BATCH_RECORDS // 2


def _lookup_request(pushes, event):
    return (
        sorted(
            {x.email for x in pushes}
            | {x.person_key for x in pushes if x.marketo_lead_id is not None and x.person_key}
        ),
    )


def _upsert_request(pushes, event):
    return (
        [
            dict(x.payload) if x.marketo_lead_id is None
            else {**x.payload, "id": x.marketo_lead_id}
            for x in pushes
        ],
    )


def _membership_request(pushes, event):
    # One status per call: `_membership` groups the rows by it.
    return (
        pushes[0].program_id,
        pushes[0].status,
        [x.marketo_lead_id for x in pushes],
    )


class _Run:
    """One worker run over the claimed rows, event by event (MKT-4 steps 1-4). No transaction
    is open while Marketo answers. Every row write is fenced by the claim token and every
    person checkpoint by the lease token or the binding, so a worker that lost either one
    writes nothing for it."""

    def __init__(self, client: MarketoClient, connection: Connection, sessions):
        self.client, self.connection, self.sessions = client, connection, sessions
        self.start = len(client.calls)
        self.deadline = time.monotonic() + RUN_DEADLINE_SECONDS
        self.synced = 0
        self.retries = 0  # the most errors in a row of a claimed row: a pause's backoff
        self.open: dict[uuid.UUID, _Push] = {}
        self.moved: set[uuid.UUID] = set()  # persons whose email this run moved
        # The rows of the last request sent, until the next one: Marketo may have them.
        self.flight: set[uuid.UUID] = set()

    def spent(self) -> int:
        return len(self.client.calls) - self.start

    async def _send(
        self, operation: str, pushes, request, *, same_payload: bool, same_status: bool = False
    ):
        """The only way a run reaches Marketo. MKT-4 re-validates before every call, so this
        renews the leases of the rows the call carries (never waiting), then re-validates
        them last, and then builds the request (`request(rows, event)`) from the rows still
        eligible. Nothing waits between that check and the call. Returns the rows sent, and the
        result or the MarketoError. Sends nothing when no row is left."""
        self.flight = set()
        pushes = await self._renew(pushes)
        if not pushes:
            return [], None, None
        async with self.sessions() as db, db.begin():
            checked = await self._check(
                db, pushes, same_payload=same_payload, same_status=same_status
            )
            # The check can wait on a lock past a lease. A plain read (it cannot wait) makes
            # sure each lease is still this run's; a row whose lease is gone goes back.
            leased = [x for x in pushes if x.claim.lead_id in checked and x.lease]
            held = set(
                (
                    await db.execute(
                        select(MarketoPerson.lease_token).where(
                            MarketoPerson.id == any_(_uuid_array(x.person_id for x in leased)),
                            MarketoPerson.lease_token
                            == any_(_uuid_array(x.lease for x in leased)),
                            # The clock now, not the transaction's start; and the lease
                            # must outlive the call it covers.
                            MarketoPerson.lease_expires_at
                            > func.clock_timestamp() + timedelta(seconds=CALL_TIMEOUT_SECONDS),
                        )
                    )
                ).scalars()
            ) if leased else set()
            for push in sorted(
                (x for x in leased if x.lease not in held), key=lambda x: x.claim.lead_id
            ):
                await release_claim(db, push.claim)
                push.lease = None  # not this run's any more: never released by it
                checked.pop(push.claim.lead_id)
                self._drop([push])
        pushes = [x for x in pushes if x.claim.lead_id in checked]
        if not pushes:
            return [], None, None
        event = checked[pushes[0].claim.lead_id].event
        self.flight = {x.claim.lead_id for x in pushes}
        try:
            return pushes, await self._call(operation, *request(pushes, event)), None
        except MarketoError as error:
            return pushes, None, error

    async def _call(self, operation: str, *args):
        if time.monotonic() + CALL_TIMEOUT_SECONDS > self.deadline:
            raise _Stop()
        error: MarketoError | None = None
        try:
            async with asyncio.timeout(CALL_TIMEOUT_SECONDS):
                return await getattr(self.client, operation)(*args)
        except MarketoError as exc:
            if exc.code == "call_budget":
                raise _Stop() from None  # the window is spent: the next run resumes
            error = exc
        except TimeoutError:
            pass
        # Built and raised outside the except block, so no chain carries a client's message.
        raise error if error is not None else MarketoError("timeout")

    def _drop(self, pushes) -> None:
        for push in pushes:
            self.open.pop(push.claim.lead_id, None)

    async def give_back(self, claims, stop: _Stop | None) -> None:
        """Rows this run will not reach, untouched by Marketo: queued again with the attempt
        refunded, after the stop's backoff when it has one (`_Stop.given_back`)."""
        values = {} if stop is None else stop.given_back()
        async with self.sessions() as db, db.begin():
            for claim in sorted(claims, key=lambda c: c.lead_id):
                await release_claim(db, claim, **values)

    async def cancelled(self, claims) -> None:
        """Shutdown, or the cron's timeout, cancelled the run. Every claimed row it has not
        sent goes back queued with the attempt refunded; a row it finished, or gave back, is
        no longer its claim, so the fenced release skips it. A row in the request Marketo may
        have, or already upserted, stays claimed, and the stale reclaim resumes it."""
        keep = self.flight | {x.claim.lead_id for x in self.open.values() if x.sent}
        back = [x for x in self.open.values() if x.claim.lead_id not in keep]
        async with self.sessions() as db, db.begin():
            for claim in sorted(claims, key=lambda c: c.lead_id):
                if claim.lead_id not in keep:
                    await release_claim(db, claim)
            await _release_leases(db, back)
        self._drop(back)

    async def event(self, claims: list[Claim]) -> None:
        self.open, self.flight = {}, set()
        try:
            pushes = await self._prepare(claims)
            pushes = await self._resolve(pushes)
            pushes = await self._lookup(pushes)
            pushes = await self._upsert(pushes)
            await self._membership(pushes)
        except _Stop as stop:
            pending = list(self.open.values())
            try:
                async with self.sessions() as db, db.begin():
                    for push in sorted(pending, key=lambda p: p.claim.lead_id):
                        await release_claim(db, push.claim, **stop.given_back())
                    await _release_leases(db, pending)
            except Exception as exc:  # noqa: BLE001 — logged; the stale reclaim takes them
                logger.error(
                    "marketo sync: rows not given back (%s); they go stale", type(exc).__name__
                )
            self._drop(pending)
            raise
        except Exception:
            # Not Marketo's answer, not the budget: a fault of this run while it worked on
            # this event. Its rows not yet sent spend the attempt and back off, so a fault
            # that repeats ends in `failed` after MARKETO_MAX_TRIES; a row already upserted
            # stays claimed, and the stale reclaim resumes it at membership.
            await self._requeue_quietly([x for x in self.open.values() if not x.sent])
            raise

    async def _requeue_quietly(self, pushes) -> None:
        try:
            async with self.sessions() as db, db.begin():
                for push in sorted(pushes, key=lambda p: p.claim.lead_id):
                    delay = backoff(MarketoError("timeout"), push.claim.attempts)
                    await _finish(db, push.claim, **_requeued(delay, UNEXPECTED_ERROR))
                await _release_leases(db, pushes)
            self._drop(pushes)
        except Exception as exc:  # noqa: BLE001 — the run's own error is the one to raise
            # The class only: a database error's text can carry a lead's values.
            logger.error(
                "marketo sync: rows not given back (%s); they go stale", type(exc).__name__
            )

    async def _check(
        self, db: AsyncSession, pushes, *, same_payload: bool, same_status: bool = False
    ) -> dict[uuid.UUID, _Checked]:
        """Re-validate (MKT-4) under the leads' share locks and the claimed rows' locks: the
        claim is still this run's, the event is live, in live mode, at the claimed generation,
        and the lead is eligible, group holds included. Before a send the payload must also
        be the one claimed, so what is sent is what the snapshot says, and before a membership
        call the lead's status must be the one its call carries. A row that fails is given
        back with its reason, and leaves the run with its lease."""
        claims = [p.claim for p in pushes]
        ids = [c.lead_id for c in claims]
        leads = {
            lead.id: lead
            for lead in (
                await db.execute(
                    select(Lead)
                    .where(Lead.id == any_(_uuid_array(ids)))
                    .order_by(Lead.id)
                    .with_for_update(read=True)
                    .execution_options(populate_existing=True)
                )
            ).scalars()
        }
        rows = {
            row.lead_id: row
            for row in (
                await db.execute(
                    select(MarketoSync)
                    .where(
                        MarketoSync.lead_id == any_(_uuid_array(ids)),
                        MarketoSync.claim_token == any_(_uuid_array(c.token for c in claims)),
                    )
                    .order_by(MarketoSync.lead_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).scalars()
        }
        event = (
            await db.execute(
                select(Event)
                .where(Event.id == claims[0].event_id)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        mine = [
            c
            for c in claims
            if event is not None
            and c.lead_id in leads
            and c.lead_id in rows
            and rows[c.lead_id].claim_token == c.token
        ]
        facts = await _lead_facts(db, [leads[c.lead_id] for c in mine])
        by_lead = {x.claim.lead_id: x for x in pushes}
        identity = await _identity_holds(db, [by_lead[c.lead_id] for c in mine], leads)
        ok: dict[uuid.UUID, _Checked] = {}
        for claim in mine:
            row, lead = rows[claim.lead_id], leads[claim.lead_id]
            hold = _lead_hold(row, lead, event, self.connection, facts)
            payload = marketo_payload(lead, facts.custom.get(lead.id, {}))
            moved = identity.get(claim.lead_id)
            if hold is not None:
                await release_claim(db, claim, hold_reason=hold)
            elif moved is not None:
                # The person changed under the run (another run moved it): never send on.
                await release_claim(db, claim, hold_reason=moved or None)
            elif event.marketo_dry_run or event.marketo_config_generation != claim.generation:
                await release_claim(db, claim)  # the settings changed since the claim
            elif same_payload and payload_digest(payload) != claim.payload_digest:
                await release_claim(db, claim)  # edited since the claim: claim it afresh
            elif same_status and call_status(row, lead, event) != by_lead[claim.lead_id].status:
                await release_claim(db, claim)  # the hot flag moved since: claim it afresh
            else:
                ok[claim.lead_id] = _Checked(row, lead, event, payload)
        gone = [p for p in pushes if p.claim.lead_id not in ok]
        await _release_leases(db, gone)
        self._drop(gone)
        return ok

    # (1) re-validate what was claimed ------------------------------------------------------- #

    async def _prepare(self, claims: list[Claim]) -> list[_Push]:
        async with self.sessions() as db:
            dry = (
                await db.execute(
                    select(Event.marketo_dry_run).where(Event.id == claims[0].event_id)
                )
            ).scalar_one_or_none()
        if dry:
            for claim in claims:  # MKT-4 dry run: step (1) and the payload, no client
                async with self.sessions() as db, db.begin():
                    await run_dry(db, claim, self.connection)
            return []
        pushes = []
        candidates = [_Push(c, "full", "", "", {}) for c in claims]
        self.open = {p.claim.lead_id: p for p in candidates}
        async with self.sessions() as db, db.begin():
            checked = await self._check(db, candidates, same_payload=True)
            keys = await _folded(db, (c.lead.email for c in checked.values()))
            for push in candidates:
                c = checked.get(push.claim.lead_id)
                if c is None:
                    continue
                kind = lead_run_kind(c.row, c.lead, c.event, push.claim.payload_digest)
                if kind is None:  # its facts already cover this payload, generation, and mode
                    await _finish(
                        db,
                        push.claim,
                        state="dry_run" if c.row.sent_mode == "dry_run" else "synced",
                        attempts=0,
                    )
                    self._drop([push])
                    continue
                if kind == "record":
                    # Marketo has the lead's status, or keeps the hot one: no call.
                    kept = member_status(c.row, c.lead, c.event) is None
                    await _finish(
                        db,
                        push.claim,
                        state="synced",
                        phase="complete",
                        attempts=0,
                        last_error=None,
                        target_generation=push.claim.generation,
                        **({"membership_outcome": "kept", "membership_code": None} if kept else {}),
                    )
                    self._drop([push])
                    continue
                if "," in c.lead.email:
                    # A lookup sends its emails comma-separated, so this one would fail the
                    # whole batch. It fails alone, before any call, until it is corrected.
                    await _finish(
                        db,
                        push.claim,
                        state="failed",
                        upsert_outcome="failed",  # survives a hold, like a failed lookup
                        last_error=EMAIL_NOT_LOOKUP_SAFE,
                        last_attempt_at=func.now(),
                    )
                    self._drop([push])
                    continue
                push.kind, push.email, push.key = kind, c.lead.email, keys[c.lead.email]
                push.payload, push.person_id = c.payload, c.row.person_id
                push.program_id = c.event.marketo_program_id
                push.default_status = c.event.marketo_member_status
                push.hot_status = c.event.marketo_hot_member_status
                push.status = call_status(c.row, c.lead, c.event)
                push.kept = member_status(c.row, c.lead, c.event) is None
                pushes.append(push)
        return pushes

    # (2) resolve persons: bindings, conflicts, collisions, leases ---------------------------- #

    async def _resolve(self, pushes: list[_Push]) -> list[_Push]:
        if not pushes:
            return []
        p, s = MarketoPerson, MarketoSync
        holds: dict[uuid.UUID, str] = {}
        waits: dict[uuid.UUID, Any] = {}
        ready: list[_Push] = []
        async with self.sessions() as db, db.begin():
            bound_ids = _uuid_array(x.person_id for x in pushes if x.person_id)
            keys = literal([x.key for x in pushes], type_=ARRAY(String))
            persons = {
                person.id: person
                for person in (
                    await db.execute(
                        select(p)
                        .where(
                            or_(
                                p.id == any_(bound_ids),
                                and_(
                                    p.connection_id == self.connection.id,
                                    p.email_lower == any_(keys),
                                ),
                            )
                        )
                        .execution_options(populate_existing=True)
                    )
                ).scalars()
            }
            owners = {
                x.email_lower: x for x in persons.values() if x.connection_id == self.connection.id
            }
            bound = (
                await db.execute(
                    select(s.person_id, s.lead_id, func.lower(Lead.email))
                    .join(Lead, Lead.id == s.lead_id)
                    .where(s.person_id == any_(_uuid_array(persons)))
                )
            ).all()
            taken: set[uuid.UUID] = set()
            for push in pushes:
                lead_id = push.claim.lead_id
                person = persons.get(push.person_id) if push.person_id else owners.get(push.key)
                if person is None:
                    ready.append(push)  # a first-time write: a new person, under a lease
                    continue
                push.person_id, push.person_key = person.id, person.email_lower
                push.moves = person.email_lower != push.key
                others = {key for pid, lid, key in bound if pid == person.id and lid != lead_id}
                push.agreed = others <= {push.key}
                moved = person.updated_at > person.created_at
                if push.moves and push.key in owners:
                    holds[lead_id] = "marketo_person_collision"  # never by id onto that email
                elif not push.agreed and (not push.moves or moved):
                    # Two leads bound to one person carry different emails. The first
                    # correction of a person may move it; after that nobody moves it alone.
                    holds[lead_id] = "marketo_email_conflict"
                elif person.id in taken:
                    waits[lead_id] = func.now() + LEASE_RECHECK  # one push per person per run
                else:
                    taken.add(person.id)
                    push.marketo_lead_id = person.marketo_lead_id
                    ready.append(push)
            # Leases (MKT-3). A first-time write inserts the person,
            # then acquires. A write to a bound person takes the lease too, so two runs never
            # write one person at once (one could send the email the other just corrected).
            # An existing person is leased only if it is still as read above; else the row
            # waits and decides again on its next run. A membership-only run writes no person.
            # Existing persons first, in person id order (the order of every other person
            # lock), so two runs that lease the same persons cannot deadlock; new ones after.
            for push in sorted(
                (x for x in ready if x.marketo_lead_id is None or x.kind == "full"),
                key=lambda x: (x.person_id is None, x.person_id or uuid.UUID(int=0), x.key),
            ):
                if push.marketo_lead_id is None:
                    push.kind = "full"  # no binding to resume membership on
                as_read = []
                if push.person_id is not None:
                    seen = persons[push.person_id]
                    as_read = [
                        p.email_lower == seen.email_lower,
                        p.marketo_lead_id.is_not_distinct_from(seen.marketo_lead_id),
                    ]
                if push.person_id is None:
                    person_id = (
                        await db.execute(
                            insert(p)
                            .values(
                                id=uuid.uuid4(),
                                connection_id=self.connection.id,
                                email_lower=func.lower(push.email),
                            )
                            .on_conflict_do_nothing(index_elements=["connection_id", "email_lower"])
                            .returning(p.id)
                        )
                    ).scalar_one_or_none()
                    if person_id is None:  # a concurrent worker recorded it first
                        person_id = (
                            await db.execute(
                                select(p.id).where(
                                    p.connection_id == self.connection.id,
                                    p.email_lower == push.key,
                                )
                            )
                        ).scalar_one_or_none()
                        as_read = [p.marketo_lead_id.is_(None)]
                    if person_id is None:
                        waits[push.claim.lead_id] = func.now() + LEASE_RECHECK
                        continue
                    push.person_id, push.person_key = person_id, push.key
                push.lease = (
                    await db.execute(
                        update(p)
                        .where(
                            p.id == push.person_id,
                            or_(p.lease_token.is_(None), p.lease_expires_at < func.now()),
                            *as_read,
                        )
                        .values(
                            lease_token=func.gen_random_uuid(),
                            lease_expires_at=func.now()
                            + timedelta(seconds=settings.marketo_lease_seconds),
                        )
                        .returning(p.lease_token)
                    )
                ).scalar_one_or_none()
                if push.lease is None:  # another worker holds it, or it changed meanwhile
                    expires = (
                        await db.execute(select(p.lease_expires_at).where(p.id == push.person_id))
                    ).scalar_one_or_none()
                    waits[push.claim.lead_id] = func.least(
                        func.coalesce(expires, func.now() + LEASE_RECHECK),
                        func.now() + LEASE_RECHECK,
                    )
        ready = [x for x in ready if x.claim.lead_id not in waits]
        held = [x for x in pushes if x.claim.lead_id in holds or x.claim.lead_id in waits]
        if held:
            async with self.sessions() as db, db.begin():
                for push in sorted(held, key=lambda x: x.claim.lead_id):
                    lead_id = push.claim.lead_id
                    await release_claim(
                        db,
                        push.claim,
                        hold_reason=holds.get(lead_id),
                        not_before=waits.get(lead_id),
                    )
            self._drop(held)
        return ready

    async def _renew(self, pushes: list[_Push]) -> list[_Push]:
        """Renew every lease before a call (MKT-3); a lost lease ends that row's run before
        the call, and it queues again. It never waits: a person locked by someone else (a
        deletion, a rebind) counts as lost for this run, so nothing can wait between the last
        eligibility check and the call."""
        lost = []
        leased = sorted((x for x in pushes if x.lease), key=lambda x: x.person_id)
        if leased:
            async with self.sessions() as db, db.begin():
                for push in leased:
                    free = (
                        select(MarketoPerson.id)
                        .where(MarketoPerson.id == push.person_id)
                        .with_for_update(skip_locked=True)
                    )
                    renewed = (
                        await db.execute(
                            update(MarketoPerson)
                            .where(
                                MarketoPerson.id.in_(free),
                                MarketoPerson.lease_token == push.lease,
                            )
                            .values(
                                lease_expires_at=func.now()
                                + timedelta(seconds=settings.marketo_lease_seconds)
                            )
                            .returning(MarketoPerson.id)
                        )
                    ).first()
                    if renewed is None:
                        lost.append(push)
        if lost:
            async with self.sessions() as db, db.begin():
                for push in sorted(lost, key=lambda x: x.claim.lead_id):
                    await release_claim(db, push.claim)
                # A person merely locked by another transaction (skip_locked above) is still
                # leased to this run, so the lease goes back with the row; the release is
                # fenced by the token, so a lease that really changed hands is left alone.
                await _release_leases(db, lost)
            self._drop(lost)
        return [x for x in pushes if x not in lost]

    async def _failed(self, pushes, error: MarketoError, *, stage: str) -> None:
        """A failed call. A throttle ends the run (every open row goes back with the backoff).
        A connection-wide error (CONNECTION_ERRORS) ends it too: every row the run holds goes
        back with the attempt refunded, one more error in a row, and one capped wait, and no
        run claims a row of the connection until that wait is over (BDFL M6). A Marketo-side
        transient error (5xx, timeout, connection, 601/602) queues the call's rows again with
        the attempt refunded and a growing backoff, forever, and ends the run: Marketo is
        likely down for every request, so the rows not sent go back as they were, for the
        next tick. A config error pauses the event (`_pause_event`) and the run goes on with
        the other events. Anything else fails the rows, with the code and its fixed message
        only."""
        if error.kind in _THROTTLES:
            raise _Stop(error)
        refused = _connection_error(error)
        if refused is not None:
            delay = transient_backoff(self.retries)
            logger.warning(
                "marketo sync: %s; the run stops and its rows wait %d s",
                refused, delay.total_seconds(),
            )
            raise _Stop(pause=(delay, refused))
        if error.kind == "config":
            await self._pause_event(pushes, error)
            return
        failed_upsert = {"upsert_outcome": "failed", "upsert_code": _code(error.code)}
        failed_membership = {
            "membership_outcome": "failed",
            "membership_code": _code(error.code),
        }
        async with self.sessions() as db, db.begin():
            for push in sorted(pushes, key=lambda x: x.claim.lead_id):
                # A failed lookup ends the row before the step it was for, and is recorded as
                # that step's failure, so the sweep keeps it through a hold (§13 PR 8 part a):
                # the upsert of a full run, or the membership of a resume, whose upsert stands.
                if stage == "membership" or (stage == "lookup" and push.kind == "membership"):
                    outcome = failed_membership
                else:
                    outcome = failed_upsert
                if error.retryable:
                    # This run's upsert checkpoint started the errors in a row again.
                    retries = 0 if push.sent else push.claim.retries
                    values = _requeued_transient(retries, str(error))
                else:
                    values = {
                        "state": "failed",
                        "last_error": str(error),
                        "last_attempt_at": func.now(),
                        **outcome,
                    }
                await _finish(db, push.claim, **values)
            await _release_leases(db, pushes)
        self._drop(pushes)
        if error.retryable:
            raise _Stop()

    async def _pause_event(self, pushes, error: MarketoError) -> None:
        """Marketo refused the event's program or member status (BDFL M6): the event records
        it, unless its settings changed since the claim or a Check passed after the claim
        (the error is about Marketo as it was before that Check), and the call's rows hold
        `marketo_config` until a passing Check. The re-validation before each later call
        (`_gate`) holds the event's other rows with no call, and the sweep holds the rest."""
        claim = pushes[0].claim
        async with self.sessions() as db, db.begin():
            # The event, then its sync rows: the order of a settings save.
            await db.execute(
                update(Event)
                .where(
                    Event.id == claim.event_id,
                    Event.marketo_config_generation == claim.generation,
                    or_(
                        Event.marketo_checked_at.is_(None),
                        Event.marketo_checked_at
                        < select(MarketoSync.claim_at).where(_fenced(claim)).scalar_subquery(),
                    ),
                )
                .values(marketo_config_failed_at=func.now())
            )
            for push in sorted(pushes, key=lambda x: x.claim.lead_id):
                await _finish(db, push.claim, **_config_held(str(error)))
            await _release_leases(db, pushes)
        self._drop(pushes)

    # (2) the Marketo lookup ----------------------------------------------------------------- #

    async def _lookup(self, pushes: list[_Push]) -> list[_Push]:
        """Confirm every binding and check suppression live (MKT-2/MKT-3). The client looks up
        by email only, so a bound row is confirmed when its Marketo id comes back for the
        person's or the lead's email. An id that does not come back (its email was changed
        in Marketo, the person was merged, or another instance answers behind the same
        settings) holds the row `marketo_ambiguous`: nothing is written to Marketo and the
        binding is kept. A lookup by id (`filterType=id`) in the client interface is the
        follow-up that replaces this hold (rdegges/scanme#190). Only a 1004 from
        `update_by_id` forgets an id."""
        found, sent = [], []
        for start in range(0, len(pushes), _LOOKUP_ROWS):
            rows, result, error = await self._send(
                "lookup", pushes[start : start + _LOOKUP_ROWS], _lookup_request, same_payload=True
            )
            if error is not None:
                await self._failed(rows, error, stage="lookup")
                continue
            found += result or []
            sent += rows
        pushes = sent
        if not pushes:
            return []
        async with self.sessions() as db:
            keys = await _folded(db, (person.email for person in found))
        holds: dict[uuid.UUID, str] = {}
        for push in pushes:
            matches = [person for person in found if keys[person.email] == push.key]
            if push.marketo_lead_id is not None:
                # Only a result for this row's own emails confirms its id: another row's
                # result with the same id is somebody else's person.
                own = {push.key, push.person_key}
                mine = [
                    person
                    for person in found
                    if person.id == push.marketo_lead_id and keys[person.email] in own
                ]
                if not mine:
                    holds[push.claim.lead_id] = "marketo_ambiguous"  # never a guess by id
                elif any(m.unsubscribed or m.marketing_suspended for m in mine):
                    holds[push.claim.lead_id] = "marketo_suppressed"
                elif push.moves and any(m.id != push.marketo_lead_id for m in matches):
                    holds[push.claim.lead_id] = "marketo_person_collision"
            elif len(matches) > 1:
                holds[push.claim.lead_id] = "marketo_ambiguous"
            elif matches and (matches[0].unsubscribed or matches[0].marketing_suspended):
                holds[push.claim.lead_id] = "marketo_suppressed"
        out = [x for x in pushes if x.claim.lead_id in holds]
        if out:
            async with self.sessions() as db, db.begin():
                for push in sorted(out, key=lambda x: x.claim.lead_id):
                    await release_claim(
                        db, push.claim, hold_reason=holds[push.claim.lead_id], looked_up=True
                    )
                await _release_leases(db, out)
            self._drop(out)
        return [x for x in pushes if x not in out]

    # (3) re-validate, renew, upsert, checkpoint --------------------------------------------- #

    async def _upsert(self, pushes: list[_Push]) -> list[_Push]:
        full = [x for x in pushes if x.kind == "full"]
        resumed = [x for x in pushes if x.kind == "membership"]
        upserted: list[_Push] = []
        for operation, group in (
            ("upsert_by_email", [x for x in full if x.marketo_lead_id is None]),
            ("update_by_id", [x for x in full if x.marketo_lead_id is not None]),
        ):
            records = [
                dict(x.payload) if x.marketo_lead_id is None
                else {**x.payload, "id": x.marketo_lead_id}
                for x in group
            ]
            big = [x for x, r in zip(group, records, strict=True) if _too_large(r)]
            if big:
                async with self.sessions() as db, db.begin():
                    for push in sorted(big, key=lambda x: x.claim.lead_id):
                        await _finish(
                            db,
                            push.claim,
                            state="failed",
                            upsert_outcome="failed",
                            last_error=RECORD_TOO_LARGE,
                            last_attempt_at=func.now(),
                        )
                    await _release_leases(db, big)
                self._drop(big)
            sendable = [(x, r) for x, r in zip(group, records, strict=True) if x not in big]
            offset = 0
            for planned in chunk_records([r for _, r in sendable]):
                chunk = [x for x, _ in sendable[offset : offset + len(planned)]]
                offset += len(planned)
                # Rows dropped by the re-validation only shrink the planned chunk.
                rows, results, error = await self._send(
                    operation, chunk, _upsert_request, same_payload=True
                )
                if error is not None:
                    await self._failed(rows, error, stage="upsert")
                elif rows and len(results) != len(rows):
                    await self._failed(rows, MarketoError("malformed"), stage="upsert")
                elif rows:
                    upserted += await _checkpoint_upserts(self, rows, results)
        return upserted + resumed

    # (4) re-validate, membership, checkpoint ------------------------------------------------ #

    async def _membership(self, pushes: list[_Push]) -> None:
        """One call per status and up to 300 rows, the event's member status first. A kept row's
        call carries the status it keeps."""
        groups: dict[str, list[_Push]] = {}
        for push in pushes:
            groups.setdefault(push.status, []).append(push)
        for status in sorted(groups, key=lambda st: st != groups[st][0].default_status):
            group = groups[status]
            for start in range(0, len(group), MAX_BATCH_RECORDS):
                await self._membership_call(group[start : start + MAX_BATCH_RECORDS])

    async def _membership_call(self, pushes: list[_Push]) -> None:
        rows, results, error = await self._send(
            "set_program_status",
            pushes,
            _membership_request,
            same_payload=False,
            same_status=True,
        )
        if error is not None:
            await self._failed(rows, error, stage="membership")
            return
        if not rows:
            return
        by_id = {}
        for result in results:
            by_id.setdefault(result.lead_id, result)
        refused = {
            x.claim.lead_id: result.code
            for x in rows
            if (result := by_id.get(x.marketo_lead_id)) is not None
            and result.status == "failed"
            and result.code
            and MarketoError(result.code).kind == "config"
        }
        # The records Marketo took are checkpointed first, so the pause below holds only the
        # records it refused for this call's status: that status is the event's setting at
        # fault, and it pauses the event like the same code for the whole call.
        await self._checkpoint_membership(
            [x for x in rows if x.claim.lead_id not in refused], results
        )
        if refused:
            code = next(iter(refused.values()))
            await self._failed(
                [x for x in rows if x.claim.lead_id in refused],
                MarketoError(code),
                stage="membership",
            )

    async def _checkpoint_membership(self, pushes: list[_Push], results) -> None:
        """`phase='complete'` and `synced` only for applied or already at or past (1037); any
        other result keeps `phase='upserted'` and fails the row, so Retry resumes membership
        only. The row records the program and status it sent, whether Marketo applied it or
        already had it or more, so the same status is not sent again. Only an applied hot
        status becomes the status the row keeps; a call to another program forgets the one
        kept in the old program. A kept row's 1037 is `kept`. A finished run gives the
        attempts back, and marks made before the claim are done; a mark made during the run
        asks the sweep for another look. One transaction per row, each locking one lead and
        its own sync row."""
        by_id = {}
        for result in results:
            by_id.setdefault(result.lead_id, result)
        s = MarketoSync
        for push in sorted(pushes, key=lambda x: x.claim.lead_id):
            async with self.sessions() as db, db.begin():
                # The person lock serializes this checkpoint with a move by another run, so
                # either the move sees this row synced, or this sees the move.
                locked = await _lock_for_checkpoint(db, push)
                if locked is None:
                    continue  # taken over: write nothing
                row, lead, event = locked
                result = by_id.get(push.marketo_lead_id)
                if result is None or result.status == "failed":
                    code = None if result is None else result.code
                    await _finish(
                        db,
                        push.claim,
                        state="failed",
                        membership_outcome="failed",
                        membership_code=_code(code),
                        last_error=str(MarketoError(code or "malformed")),
                        last_attempt_at=func.now(),
                    )
                    continue
                facts = await _lead_facts(db, [lead])
                moved = (await _identity_holds(db, [push], {lead.id: lead})).get(lead.id)
                hold = _lead_hold(row, lead, event, self.connection, facts) or (
                    "marketo_email_conflict" if moved is not None else None
                )
                at = result.status == "already_at_or_past"
                outcome: dict[str, Any] = {
                    "membership_outcome": "kept" if push.kept and at else result.status,
                    "membership_code": _code(result.code),
                    "sent_program_id": push.program_id,
                    "sent_member_status": push.status,
                }
                if (
                    result.status == "applied"
                    and push.status == push.hot_status
                    and push.hot_status != push.default_status
                ):
                    outcome["kept_member_status"] = push.status
                elif row.sent_program_id != push.program_id:
                    outcome["kept_member_status"] = None
                await _finish(
                    db,
                    push.claim,
                    state="held" if hold else "synced",
                    hold_reason=hold,
                    phase="complete",
                    **outcome,
                    target_generation=push.claim.generation,
                    attempts=0,
                    last_error=CHANGED_DURING_SEND if hold else None,
                    last_attempt_at=func.now(),
                    synced_at=func.now(),
                    reevaluate_at=case(
                        (s.reevaluate_at <= s.claim_at, None), else_=s.reevaluate_at
                    ),
                )
                self.synced += hold is None
        self._drop(pushes)


async def _identity_holds(db: AsyncSession, pushes, leads) -> dict[uuid.UUID, str]:
    """For rows sent by a person binding this run does not lease (a membership-only run, or
    after the upsert checkpoint released the lease): {lead id: hold} when the person is no
    longer as the run resolved it. "marketo_email_conflict" when another run moved it to an
    email this lead does not carry; "" (give the row back, resolve again) when its Marketo
    id changed or it is gone. A leased person cannot change: a move needs the lease."""
    exposed = [x for x in pushes if x.person_id is not None and x.lease is None]
    if not exposed:
        return {}
    persons = {
        person.id: person
        for person in (
            await db.execute(
                select(MarketoPerson)
                .where(MarketoPerson.id == any_(_uuid_array(x.person_id for x in exposed)))
                .execution_options(populate_existing=True)
            )
        ).scalars()
    }
    keys = await _folded(db, (leads[x.claim.lead_id].email for x in exposed))
    holds: dict[uuid.UUID, str] = {}
    for push in exposed:
        person = persons.get(push.person_id)
        if person is None or person.marketo_lead_id != push.marketo_lead_id:
            holds[push.claim.lead_id] = ""
        elif person.email_lower != push.person_key:
            lead_key = keys[leads[push.claim.lead_id].email]
            holds[push.claim.lead_id] = (
                "marketo_email_conflict" if lead_key != person.email_lower else ""
            )
    return holds


async def _lock_for_checkpoint(
    db: AsyncSession, push: _Push
) -> tuple[MarketoSync, Lead, Event] | None:
    """One lead (share), then its own sync row (fenced), then its person: the total lock
    order, for one lead only, so a checkpoint never holds a lead while it waits for another
    lead's group rows (mark_group_reevaluate locks a lead, then its group's sync rows). None
    when the claim was taken over or the lead is gone."""
    claim = push.claim
    lead = (
        await db.execute(
            select(Lead)
            .where(Lead.id == claim.lead_id)
            .with_for_update(read=True)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    row = (
        await db.execute(
            select(MarketoSync)
            .where(_fenced(claim))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if lead is None or row is None:
        return None
    if push.person_id is not None:
        await db.execute(
            select(MarketoPerson.id).where(MarketoPerson.id == push.person_id).with_for_update()
        )
    event = (
        await db.execute(
            select(Event)
            .where(Event.id == claim.event_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    return row, lead, event


async def _bind_person(db: AsyncSession, push: _Push, marketo_lead_id: int) -> str | None:
    """The person checkpoint (MKT-3): the Marketo id and the email as sent, conditioned on
    the lease and on the binding the push was sent by. `updated_at` moves
    only when the email moves. Returns "bound", None when the condition no longer holds, or
    "collision" when another person recorded that email meanwhile."""
    p = MarketoPerson
    values: dict[str, Any] = {
        "email_lower": func.lower(push.email),
        "updated_at": case(
            (p.email_lower != func.lower(push.email), func.now()), else_=p.updated_at
        ),
    }
    condition = p.marketo_lead_id == push.marketo_lead_id
    if push.lease is not None:
        condition = p.lease_token == push.lease
        if push.marketo_lead_id is not None:
            condition = and_(condition, p.marketo_lead_id == push.marketo_lead_id)
        values.update(marketo_lead_id=marketo_lead_id, lease_token=None, lease_expires_at=None)
    try:
        async with db.begin_nested():
            done = (
                await db.execute(
                    update(p)
                    .where(p.id == push.person_id, condition)
                    .values(**values)
                    .returning(p.id)
                )
            ).first()
    except IntegrityError:
        return "collision"
    if done is None:
        return None
    push.lease = None
    return "bound"


async def _checkpoint_upserts(sync: _Run, pushes: list[_Push], results) -> list[_Push]:
    """MKT-4 step (3)'s checkpoint, record by record, each in its own transaction under one
    lead's share lock, then its sync row, then its person. A record Marketo took binds the
    person (lease-conditioned), records `phase='upserted'`, the outcome, the snapshot as
    `sent_*`, and the mode, and releases the lease. A hold that appeared while the call was in
    flight is recorded as `changed_during_send` and the row holds: scanme cannot unsend.
    Returns the rows that go on to membership."""
    upserted: list[_Push] = []
    agreed: set[uuid.UUID] = set()
    for push, result in sorted(
        zip(pushes, results, strict=True), key=lambda pair: pair[0].claim.lead_id
    ):
        # What the checkpoint changes in memory is true only once its transaction commits; a
        # rollback puts it back, so the fault path still sees an unsent row holding its lease.
        before = (push.lease, push.marketo_lead_id, push.person_key)
        try:
            async with sync.sessions() as db, db.begin():
                go_on = await _checkpoint_upsert(sync, db, push, result)
        except BaseException:
            push.lease, push.marketo_lead_id, push.person_key = before
            raise
        if go_on:
            push.sent = True  # committed: Marketo has this run's upsert on record
            upserted.append(push)
            if push.agreed:
                agreed.add(push.person_id)
    sync._drop([x for x in pushes if x not in upserted])
    if sync.moved:
        await _hold_left_behind(sync, sorted(sync.moved))
        sync.moved.clear()
    if agreed:
        # The person and its leads agree again: lift the conflict holds of the others.
        async with sync.sessions() as db, db.begin():
            await consent._mark_reevaluate(
                db,
                MarketoSync.person_id == any_(_uuid_array(agreed)),
                MarketoSync.hold_reason == "marketo_email_conflict",
            )
    return upserted


async def _hold_left_behind(sync: _Run, person_ids: list[uuid.UUID]) -> None:
    """After a person's email moved, every other lead bound to it that still carries another
    email holds `marketo_email_conflict` at once (MKT-3): the person no longer has that
    email, so their `synced` would be stale. One transaction per lead, lead first, waiting for
    a locked one (this transaction holds nothing else). A running row is left to its own run,
    which re-checks its person before each call and at each checkpoint."""
    p, s = MarketoPerson, MarketoSync
    behind = and_(
        s.person_id == any_(_uuid_array(person_ids)),
        s.state != "running",
        p.email_lower != func.lower(Lead.email),
    )
    async with sync.sessions() as db:
        lead_ids = (
            await db.execute(
                select(s.lead_id)
                .join(Lead, Lead.id == s.lead_id)
                .join(p, p.id == s.person_id)
                .where(behind)
                .order_by(s.lead_id)
            )
        ).scalars().all()
    for lead_id in lead_ids:
        async with sync.sessions() as db, db.begin():
            lead = (
                await db.execute(
                    select(Lead)
                    .where(Lead.id == lead_id)
                    .with_for_update(read=True)
                    .execution_options(populate_existing=True)
                )
            ).scalar_one_or_none()
            if lead is None:
                continue
            row = (
                await db.execute(
                    select(s)
                    .join(Lead, Lead.id == s.lead_id)
                    .join(p, p.id == s.person_id)
                    .where(s.lead_id == lead_id, behind)
                    .with_for_update(of=s)
                    .execution_options(populate_existing=True)
                )
            ).scalar_one_or_none()
            if row is None:
                continue
            if (row.state, row.hold_reason) != ("held", "marketo_email_conflict"):
                row.updated_at = now()
            row.state, row.hold_reason = "held", "marketo_email_conflict"
            row.snapshot_lead_updated_at = lead.updated_at  # the sweep keeps it until a change


async def _checkpoint_upsert(sync: _Run, db: AsyncSession, push: _Push, result) -> bool:
    """One record's checkpoint; True when the row goes on to membership."""
    s = MarketoSync
    locked = await _lock_for_checkpoint(db, push)
    if locked is None:
        # The lead is gone or the claim was taken over: write nothing of the row or the
        # person, but give back this run's own lease, so an unbound person it recorded goes.
        await _release_lease(db, push)
        return False
    row, lead, event = locked
    if result.status == "failed":
        if result.code == "1004" and push.marketo_lead_id is not None:
            # The bound person is gone in Marketo: forget the id, resolve by email.
            await db.execute(
                update(MarketoPerson)
                .where(
                    MarketoPerson.id == push.person_id,
                    MarketoPerson.marketo_lead_id == push.marketo_lead_id,
                )
                .values(marketo_lead_id=None)
            )
            await _finish(db, push.claim, **_requeued(timedelta(0), None))
        else:
            await _finish(
                db,
                push.claim,
                state="failed",
                upsert_outcome="failed",
                upsert_code=_code(result.code),
                last_error=str(MarketoError(result.code or "malformed")),
                last_attempt_at=func.now(),
            )
        await _release_lease(db, push)
        return False
    if result.lead_id is None or push.marketo_lead_id not in (None, result.lead_id):
        await _finish(
            db,
            push.claim,
            state="failed",
            upsert_outcome="failed",
            last_error=str(MarketoError("malformed")),
            last_attempt_at=func.now(),
        )
        await _release_lease(db, push)
        return False
    bound = await _bind_person(db, push, result.lead_id)
    if bound is None:
        # The lease or the binding went to another worker during the call, or the person was
        # deleted with its last lead: record nothing of the person, resolve again by lookup.
        await _finish(db, push.claim, **_requeued(timedelta(0), None))
        return False
    if bound == "collision":
        await _finish(
            db,
            push.claim,
            state="held",
            hold_reason="marketo_person_collision",
            last_error=CHANGED_DURING_SEND,
            last_attempt_at=func.now(),
        )
        await _release_lease(db, push)
        return False
    push.marketo_lead_id, push.person_key = result.lead_id, push.key
    if push.moves:
        sync.moved.add(push.person_id)
    hold = _lead_hold(row, lead, event, sync.connection, await _lead_facts(db, [lead]))
    values: dict[str, Any] = {
        "phase": "upserted",
        "person_id": push.person_id,
        "upsert_outcome": result.status,
        "upsert_code": None,
        "membership_outcome": None,
        "membership_code": None,
        "sent_lead_updated_at": s.snapshot_lead_updated_at,
        "sent_payload_digest": s.snapshot_payload_digest,
        "sent_mode": "live",
        "retries": 0,
        "last_error": None,
        "last_attempt_at": func.now(),
    }
    if hold is not None:
        await _finish(
            db,
            push.claim,
            **values | {"state": "held", "hold_reason": hold, "last_error": CHANGED_DURING_SEND},
        )
        return False
    await db.execute(update(s).where(_fenced(push.claim)).values(**values))
    return True


async def remove_abandoned_persons(db: AsyncSession, *, limit: int = PURGE_BATCH) -> int:
    """Delete persons that a worker recorded and never bound: no Marketo id, no row pointing
    at them, and no live lease (a worker that holds one may still bind it). A run that ends
    normally removes its own; this removes those of a worker that died or lost its row
    mid-call, so no email stays that Marketo never took for a lead (MKT-3). Never waits on a
    lock. Returns the number deleted."""
    p = MarketoPerson
    abandoned = and_(
        p.marketo_lead_id.is_(None),
        or_(p.lease_token.is_(None), p.lease_expires_at < func.now()),
        ~exists().where(MarketoSync.person_id == p.id),
    )
    picked = select(p.id).where(abandoned).limit(limit).with_for_update(skip_locked=True)
    deleted = await db.execute(delete(p).where(p.id.in_(picked), abandoned).returning(p.id))
    return len(deleted.all())


# The push lock (BDFL M3): one sweep and sync tick at a time on this database. Above the int4
# range, so neither the owner-bootstrap key (7723391) nor a hashtext() key in app.core.auth can
# equal it, and not the enrichment claim's key.
PUSH_LOCK_KEY = int.from_bytes(b"scanmkt1", "big")


@asynccontextmanager
async def push_lock() -> AsyncIterator[bool]:
    """Yield whether this tick holds the push lock; False when another tick holds it. The lock
    is session-level, on one connection checked out for the whole tick, so it outlives the
    tick's own transactions, and it is released in `finally`. A connection that does not
    confirm the unlock is invalidated: closing it ends its database session and the lock with
    it, so the pool never hands the lock to the connection's next user."""
    async with engine.connect() as conn:
        held = False
        try:
            held = (
                await conn.execute(
                    text("SELECT pg_try_advisory_lock(:key)"), {"key": PUSH_LOCK_KEY}
                )
            ).scalar_one()
            await conn.commit()  # no transaction stays open for the run; the lock is the session's
            yield held
        finally:
            if held:
                why = "not held"
                try:
                    released = (
                        await conn.execute(
                            text("SELECT pg_advisory_unlock(:key)"), {"key": PUSH_LOCK_KEY}
                        )
                    ).scalar_one()
                    await conn.commit()
                except Exception as exc:  # noqa: BLE001 — not confirmed: the connection is dropped
                    released, why = False, type(exc).__name__
                if not released:
                    logger.warning(
                        "marketo sync: push lock not released (%s); dropping its connection", why
                    )
                    await conn.invalidate()


async def sync_marketo_leads(
    client: MarketoClient,
    connection: Connection,
    *,
    sessions=SessionLocal,
    limit: int = CLAIM_BATCH,
) -> SyncRun:
    """One run of the sync worker (MKT-4): claim due rows, then push them event by event:
    (1) re-validate, (2) resolve persons (bindings, holds, creation leases, the lookup),
    (3) re-validate, renew the leases, upsert both partitions, checkpoint, (4) re-validate,
    membership, checkpoint. Rows the run does not reach (the call budget, a throttle, a
    Marketo-side transient error, or a connection-wide error) go back queued with their attempt
    refunded, and so do the unsent rows of a cancelled run (`_Run.cancelled`). While rows wait
    after a connection-wide error, a run claims nothing and makes no call."""
    run = _Run(client, connection, sessions)
    async with sessions() as db, db.begin():
        await remove_abandoned_persons(db)
    async with sessions() as db:
        if await _connection_paused(db, connection):
            # Every request would get the same error until the wait is over, and the
            # instance's daily quota is shared: no claim, so no call.
            return SyncRun(claimed=0, synced=0, calls=0)
    claims: list[Claim] = []
    pending: list[list[Claim]] = []
    stop: _Stop | None = None
    index = 0
    try:
        async with sessions() as db, db.begin():
            claims = await claim_rows(db, limit=limit)
            run.retries = max((c.retries for c in claims), default=0)
            # The claim never writes `next_attempt_at` (claim_rows' invariant), and a refund keeps
            # it, so it is the due time from before the claim: the only key of the event order.
            due = dict(
                (
                    await db.execute(
                        select(MarketoSync.lead_id, MarketoSync.next_attempt_at).where(
                            MarketoSync.lead_id == any_(_uuid_array(c.lead_id for c in claims))
                        )
                    )
                ).all()
            ) if claims else {}
        batches: dict[uuid.UUID, list[Claim]] = {}
        for claim in claims:
            batches.setdefault(claim.event_id, []).append(claim)
        never = datetime.max.replace(tzinfo=UTC)  # a queued row always has a due time

        def oldest_due(batch: list[Claim]) -> tuple[datetime, uuid.UUID]:
            return min(due.get(c.lead_id) or never for c in batch), batch[0].event_id

        # Oldest due first; a refund keeps the due time. A faulting event falls behind by its own
        # backoff, and a refunded row is never overtaken by a fresher one.
        pending = sorted(batches.values(), key=oldest_due)
        for index, batch in enumerate(pending):
            if stop is not None:
                # A failed give-back is logged by class only (a database error's text can
                # carry a lead's values), and the next batches are still given back.
                try:
                    await run.give_back(batch, stop)
                except Exception as exc:  # noqa: BLE001 — logged; the stale reclaim takes them
                    logger.error(
                        "marketo sync: rows not given back (%s); they go stale",
                        type(exc).__name__,
                    )
                continue
            try:
                await run.event(batch)
            except _Stop as exc:
                stop = exc
            except Exception:
                # The events this run will not reach get their rows back, attempt refunded.
                rest = [claim for later in pending[index + 1 :] for claim in later]
                try:
                    await run.give_back(rest, None)
                except Exception as exc:  # noqa: BLE001 — the run's own error is the one to raise
                    logger.error(
                        "marketo sync: rows not given back (%s); they go stale",
                        type(exc).__name__,
                    )
                raise
    except asyncio.CancelledError:
        # The event it was on, and the events it has not reached; every claim when it was
        # cancelled before the batching.
        try:
            await run.cancelled(
                [claim for later in pending[index:] for claim in later] if pending else claims
            )
        except Exception as exc:  # noqa: BLE001 — the cancellation is the one to raise
            logger.error(
                "marketo sync: rows not given back (%s); they go stale", type(exc).__name__
            )
        raise
    return SyncRun(claimed=len(claims), synced=run.synced, calls=run.spent())


async def use_existing_person(db: AsyncSession, *, lead_id: uuid.UUID) -> bool:
    """Resolve `marketo_person_collision` (MKT-3) the first way: bind the lead's row to the
    person that owns its email under the row's connection (recorded first when only Marketo
    knows them), and send it again from the start, so the payload and the program status
    reach that person. The person it leaves goes when no other row points at it. Locks lead
    -> sync row -> persons. False when the row holds no collision. The portal (PR 10)
    records the activity."""
    lead = (
        await db.execute(
            select(Lead)
            .where(Lead.id == lead_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    row = (
        await db.execute(
            select(MarketoSync)
            .where(MarketoSync.lead_id == lead_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if lead is None or row is None or row.hold_reason != "marketo_person_collision":
        return False
    p = MarketoPerson
    owner_of = and_(p.connection_id == row.connection_id, p.email_lower == func.lower(lead.email))
    persons = list(
        (
            await db.execute(
                select(p)
                .where(or_(p.id == row.person_id, owner_of))
                .order_by(p.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalars()
    )
    left = row.person_id
    owner = next((x.id for x in persons if x.id != left), None)
    if owner is None:
        owner = (
            await db.execute(
                insert(p)
                .values(
                    id=uuid.uuid4(),
                    connection_id=row.connection_id,
                    email_lower=func.lower(lead.email),
                )
                .on_conflict_do_nothing(index_elements=["connection_id", "email_lower"])
                .returning(p.id)
            )
        ).scalar_one_or_none() or (await db.execute(select(p.id).where(owner_of))).scalar_one()
    await db.execute(
        update(MarketoSync)
        .where(MarketoSync.lead_id == lead_id)
        .values(
            **_ADOPTION_RESET
            | {
                "person_id": owner,
                "state": "queued",
                "hold_reason": None,
                "next_attempt_at": func.now(),
                "queued_at": func.now(),
                "updated_at": func.now(),
                "reevaluate_at": func.clock_timestamp(),
            }
        )
    )
    if left is not None and left != owner:
        await db.execute(
            delete(p).where(p.id == left, ~exists().where(MarketoSync.person_id == left))
        )
    return True


# --- what the API and the portal report (MKT-5) --------------------------------------------- #

SUPPRESSED_WARNING = "marketo_suppressed"


@dataclass(frozen=True)
class LeadPipeline:
    """A lead's Marketo status as `/v1` reports it. `updated_at` is the pipeline clock
    (`pipeline_updated_at`): it moves when the state or the hold changes, independently of
    the lead's own `updated_at`. `warnings` holds (code, as_of) pairs."""

    state: str
    hold_reason: str | None
    last_attempt_at: datetime | None
    updated_at: datetime
    warnings: tuple[tuple[str, datetime], ...]


async def lead_pipelines(
    db: AsyncSession, lead_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, LeadPipeline]:
    """One query for any number of leads; a lead with no sync row is absent.

    `marketo_suppressed` is a warning only while the event is enabled for Marketo. The
    suppression was true as of an attempt (MKT-3), and an event that is off makes no further
    attempt, so nothing would ever clear the warning. Its as-of is `last_attempt_at`, or the
    row's `updated_at` (when the hold was recorded) if no attempt time is stored."""
    if not lead_ids:
        return {}
    s = MarketoSync
    rows = (
        await db.execute(
            select(
                s.lead_id, s.state, s.hold_reason, s.last_attempt_at, s.updated_at,
                Event.marketo_enabled,
            )
            .join(Event, Event.id == s.event_id)
            .where(s.lead_id == any_(_uuid_array(lead_ids)))
        )
    ).all()
    out = {}
    for row in rows:
        warnings: tuple[tuple[str, datetime], ...] = ()
        if row.marketo_enabled and row.hold_reason == SUPPRESSED_WARNING:
            warnings = ((SUPPRESSED_WARNING, row.last_attempt_at or row.updated_at),)
        out[row.lead_id] = LeadPipeline(
            row.state, row.hold_reason, row.last_attempt_at, row.updated_at, warnings
        )
    return out


@dataclass(frozen=True)
class ConnectionSummary:
    """What the Company page may say about the connection: never the base URL, the client
    id, the secret, or a token."""

    provider: str  # disabled | stub | live
    conference_notes_field: str | None  # None: the field is not sent
    opt_in_field: str | None
    first_seen_at: datetime | None  # the current connection's; None until it is first used
    # The latest passing Check that still stands (`check_current`), so it validated the lead
    # fields of the current settings; None when no event has one.
    fields_checked_at: datetime | None = None


async def connection_summary(db: AsyncSession) -> ConnectionSummary:
    """Read-only: the worker and Check record the connection, a page view never does."""
    fp = connection_fingerprint(settings)
    first_seen = fields_checked_at = None
    if fp is not None:
        first_seen = (
            await db.execute(
                select(MarketoConnection.first_seen_at).where(
                    MarketoConnection.connection_fp == fp
                )
            )
        ).scalar_one_or_none()
        checked = await db.execute(
            select(
                Event.marketo_checked_at,
                Event.marketo_check_digest,
                Event.marketo_program_id,
                Event.marketo_member_status,
                Event.marketo_hot_member_status,
            ).where(Event.marketo_checked_at.is_not(None))
        )
        fields_checked_at = max(
            (row.marketo_checked_at for row in checked if check_current(row)), default=None
        )
    return ConnectionSummary(
        provider=settings.marketo_provider,
        conference_notes_field=settings.marketo_field_conference_notes.strip() or None,
        opt_in_field=settings.marketo_field_list_upload_opt_in.strip() or None,
        first_seen_at=first_seen,
        fields_checked_at=fields_checked_at,
    )


def check_current(event: Event) -> bool:
    """A stored Check exists for the current connection, program, and statuses: the only
    state in which `marketo_enabled` may become true."""
    fp = connection_fingerprint(settings)
    return bool(
        fp is not None
        and event.marketo_checked_at is not None
        and event.marketo_program_id is not None
        and event.marketo_member_status is not None
        and event.marketo_check_digest == _event_digest(event, fp)
    )


async def on_earlier_connection(db: AsyncSession, event_id: uuid.UUID) -> bool:
    """Some of the event's rows belong to a Marketo connection that is no longer the configured
    one: they wait until a Check under the current connection adopts them (MKT-3). Read-only,
    so a page view never registers the connection."""
    fp = connection_fingerprint(settings)
    if fp is None:
        return False
    current = select(MarketoConnection.id).where(MarketoConnection.connection_fp == fp)
    return bool(
        (
            await db.execute(
                select(
                    exists().where(
                        MarketoSync.event_id == event_id,
                        MarketoSync.connection_id.not_in(current),
                    )
                )
            )
        ).scalar()
    )


async def disabled_by_connection_change(db: AsyncSession, event: Event) -> bool:
    """The registry turned the event off when the connection changed, and no Check has
    passed since: its latest Marketo settings change has no actor (`register_connection`)."""
    if check_current(event):
        return False
    actor = (
        await db.execute(
            select(AdminActivity.actor_id)
            .where(
                AdminActivity.target_type == "event",
                AdminActivity.target_id == event.id,
                AdminActivity.action == "event.marketo_settings_changed",
            )
            .order_by(AdminActivity.occurred_at.desc())
            .limit(1)
        )
    ).first()
    return actor is not None and actor.actor_id is None


@dataclass(frozen=True)
class EventCounts:
    states: dict[str, int]
    holds: dict[str, int]
    total: int


async def event_counts(db: AsyncSession, event_id: uuid.UUID) -> EventCounts:
    s = MarketoSync
    rows = (
        await db.execute(
            select(s.state, s.hold_reason, func.count())
            .where(s.event_id == event_id)
            .group_by(s.state, s.hold_reason)
        )
    ).all()
    states: dict[str, int] = {}
    holds: dict[str, int] = {}
    for state, hold, count in rows:
        states[state] = states.get(state, 0) + count
        if hold is not None:
            holds[hold] = holds.get(hold, 0) + count
    return EventCounts(states=states, holds=holds, total=sum(states.values()))


ROWS_SHOWN = 100
# Rows that need an admin first: failures, then holds, then the rest.
_ATTENTION = case(
    (MarketoSync.state == "failed", 0), (MarketoSync.state == "held", 1), else_=2
)


async def event_rows(
    db: AsyncSession, event_id: uuid.UUID, *, state: str | None = None, limit: int = ROWS_SHOWN
) -> tuple[list[tuple[MarketoSync, Lead]], int]:
    """The event's sync rows with their leads, most urgent first, and how many match."""
    s = MarketoSync
    where = [s.event_id == event_id] + ([s.state == state] if state is not None else [])
    total = (await db.execute(select(func.count()).select_from(s).where(*where))).scalar_one()
    rows = (
        await db.execute(
            select(s, Lead)
            .join(Lead, Lead.id == s.lead_id)
            .where(*where)
            .order_by(_ATTENTION, s.updated_at.desc(), s.lead_id)
            .limit(limit)
        )
    ).all()
    return [(row, lead) for row, lead in rows], total


# --- health (MKT-5 amendment) ------------------------------------------------------------- #

# Holds that mean the push itself is stuck, not that the lead waits for a person: a row held
# for one of them is unsynced, and the Marketo page counts it as paused. Both wait for a Check:
# under the current connection, or with a program and status that Marketo takes.
PAUSED_HOLDS: tuple[str, ...] = ("connection_changed", "marketo_config")
_UNSYNCED = ("queued", "running", "failed")


@dataclass(frozen=True)
class EventHealth:
    event_id: uuid.UUID
    name: str
    enabled: bool
    failed: int
    retrying: int  # queued or running again after an error
    paused: int
    held: dict[str, int]  # hold reason -> rows, the paused holds included
    late: int  # unsynced rows, other than failed ones, waiting longer than the max age
    unswept: int  # leads the sweep has not looked at since they changed, for longer than it
    oldest: datetime | None  # since when the longest-waiting unsynced lead waits


@dataclass(frozen=True)
class Health:
    """The Marketo sync's health, from Postgres only. A row's wait starts when its lead last
    changed, when the row was made, or when it last started to wait in `queued` (`queued_at`),
    whichever is latest; never at `next_attempt_at`, which a retry moves forward. A lead the
    sweep has not looked at since it changed (no row, or a row older than the change) waits
    from the lead's `updated_at`, so a dead sweep shows too."""

    at: datetime
    max_age: timedelta
    events: tuple[EventHealth, ...]

    @property
    def failed(self) -> int:
        return sum(e.failed for e in self.events)

    @property
    def late(self) -> int:
        return sum(e.late for e in self.events)

    @property
    def unswept(self) -> int:
        return sum(e.unswept for e in self.events)

    @property
    def oldest(self) -> datetime | None:
        return min((e.oldest for e in self.events if e.oldest is not None), default=None)

    @property
    def healthy(self) -> bool:
        return not (self.failed or self.late or self.unswept)


async def health(db: AsyncSession, *, at: datetime | None = None) -> Health:
    """Read-only. Unhealthy when a row is failed, when an unsynced row (queued, running, failed,
    or held for a `PAUSED_HOLDS` reason) has waited longer than MARKETO_HEALTH_MAX_AGE_MINUTES,
    or when a lead of an enabled event has waited that long for the sweep. Reads no setting but
    the max age, so the extraction worker, which has no Marketo settings, gets the same answer
    as the API."""
    at = at or now()
    max_age = timedelta(minutes=settings.marketo_health_max_age_minutes)
    cutoff = at - max_age
    s = MarketoSync
    events = (
        await db.execute(
            select(Event.id, Event.name, Event.marketo_enabled)
            .where(
                or_(
                    Event.marketo_enabled.is_(True),
                    Event.id.in_(select(s.event_id).distinct()),
                )
            )
            .order_by(Event.name, Event.id)
        )
    ).all()
    if not events:
        return Health(at=at, max_age=max_age, events=())
    held: dict[uuid.UUID, dict[str, int]] = {}
    for event_id, hold, count in (
        await db.execute(
            select(s.event_id, s.hold_reason, func.count())
            .where(s.state == "held")
            .group_by(s.event_id, s.hold_reason)
        )
    ).all():
        held.setdefault(event_id, {})[hold] = count
    unsynced = or_(s.state.in_(_UNSYNCED), and_(s.state == "held", s.hold_reason.in_(PAUSED_HOLDS)))
    since = func.greatest(Lead.updated_at, s.created_at, s.queued_at)  # NULLs are ignored
    waiting = {
        row.event_id: row
        for row in (
            await db.execute(
                select(
                    s.event_id,
                    func.count().filter(s.state == "failed").label("failed"),
                    func.count()
                    .filter(s.state.in_(("queued", "running")), s.last_error.is_not(None))
                    .label("retrying"),
                    func.count().filter(s.state != "failed", since < cutoff).label("late"),
                    func.min(since).label("oldest"),
                )
                .join(Lead, Lead.id == s.lead_id)
                .where(unsynced)
                .group_by(s.event_id)
            )
        ).all()
    }
    # The sweep's own triggers for a lead it owes a look: a primary with no row, or a row the
    # lead changed after. Unsynced rows are aged above already.
    unswept = {
        row.event_id: row
        for row in (
            await db.execute(
                select(
                    Lead.event_id,
                    func.count().filter(Lead.updated_at < cutoff).label("late"),
                    func.min(Lead.updated_at).label("oldest"),
                )
                .select_from(Lead)
                .join(Event, and_(Event.id == Lead.event_id, Event.marketo_enabled.is_(True)))
                .outerjoin(s, s.lead_id == Lead.id)
                .where(
                    or_(
                        and_(s.lead_id.is_(None), Lead.dedup_state == "primary"),
                        and_(
                            s.lead_id.is_not(None),
                            not_(unsynced),
                            or_(
                                s.snapshot_lead_updated_at.is_(None),
                                Lead.updated_at > s.snapshot_lead_updated_at,
                            ),
                        ),
                    )
                )
                .group_by(Lead.event_id)
            )
        ).all()
    }
    out = []
    for event_id, name, enabled in events:
        rows, missed, holds = waiting.get(event_id), unswept.get(event_id), held.get(event_id, {})
        oldest = [r.oldest for r in (rows, missed) if r is not None and r.oldest is not None]
        out.append(
            EventHealth(
                event_id=event_id,
                name=name,
                enabled=enabled,
                failed=rows.failed if rows else 0,
                retrying=rows.retrying if rows else 0,
                paused=sum(holds.get(reason, 0) for reason in PAUSED_HOLDS),
                held=holds,
                late=rows.late if rows else 0,
                unswept=missed.late if missed else 0,
                oldest=min(oldest, default=None),
            )
        )
    return Health(at=at, max_age=max_age, events=tuple(out))


async def leads_with_notes_cut(db: AsyncSession, leads: Sequence[Lead]) -> set[uuid.UUID]:
    """The leads whose payload, built now, cuts their Conference Notes. Reads only."""
    if not settings.marketo_field_conference_notes.strip() or not leads:
        return set()
    custom = await custom_values_by_lead(db, [lead.id for lead in leads])
    cut: set[uuid.UUID] = set()
    for lead in leads:
        values = {cv.key: cv.value for cv in custom.get(lead.id, [])}
        if notes_cut(lead, values, marketo_payload(lead, values)):
            cut.add(lead.id)
    return cut


@dataclass(frozen=True)
class LeadPreview:
    """What a push of this lead would send now, rendered on demand and never stored."""

    payload: dict[str, str]
    preview: DryRunPreview
    row: MarketoSync | None
    marketo_lead_id: int | None  # the bound person's id: the record is updated by it
    notes_cut: bool  # the Conference Notes were cut to fit the byte limit


async def preview_lead(db: AsyncSession, lead: Lead) -> LeadPreview:
    """The payload the worker would build from the lead as it is now, and its partition: a
    bound person is updated by its Marketo id. Reads only; takes no client."""
    custom = {
        cv.key: cv.value for cv in (await custom_values_by_lead(db, [lead.id])).get(lead.id, [])
    }
    payload = marketo_payload(lead, custom)
    row = await db.get(MarketoSync, lead.id)
    marketo_lead_id = None
    if row is not None and row.person_id is not None:
        marketo_lead_id = (
            await db.execute(
                select(MarketoPerson.marketo_lead_id).where(MarketoPerson.id == row.person_id)
            )
        ).scalar_one_or_none()
    return LeadPreview(
        payload=payload,
        preview=dry_run_preview(payload, marketo_lead_id=marketo_lead_id),
        row=row,
        marketo_lead_id=marketo_lead_id,
        notes_cut=notes_cut(lead, custom, payload),
    )
