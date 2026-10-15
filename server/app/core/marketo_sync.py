"""Marketo sync rows, the connection registry, and the eligibility sweep (spec MKT-2–MKT-4).

Nothing here reaches Marketo. The sweep decides, from scanme's own data, which primary leads of
an enabled event may be pushed (`queued`) and which wait with a reason (`held`); the worker
that claims queued rows and calls Marketo comes later. With `MARKETO_PROVIDER=disabled` the
registry and the sweep write nothing at all.

Locks: the sweep never waits on a lock. It takes events (key share), then leads (share), then
sync rows (update), each with SKIP LOCKED, so a row someone else is changing is simply left
for the next run. Everyone else follows the total order lead -> capture_image -> marketo_sync
-> marketo_person, and several sync rows are always locked in lead id order.

Holds the sweep derives: disabled, connection_changed, duplicate, no_email, the consent holds,
review, extraction_pending. Holds only the worker can decide (it needs a Marketo lookup or the
person bindings it maintains) stay until the lead or its group changes: `WORKER_HOLDS`.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy import and_, any_, case, delete, exists, func, literal, not_, or_, select, update
from sqlalchemy.dialects.postgresql import ARRAY, UUID, insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core import consent, export
from app.core.extraction import valid_email
from app.core.lead_views import custom_values_by_lead
from app.core.marketo import connection_fingerprint
from app.core.security import now
from app.models import (
    MARKETO_SYNC_STATES,
    Event,
    ExtractionJob,
    Lead,
    MarketoConnection,
    MarketoPerson,
    MarketoSync,
)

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
_GATE_HOLDS = ("disabled", "connection_changed")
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
SWEEP_BATCH = 200


def _uuid_array(ids):
    return literal(list(ids), type_=ARRAY(UUID(as_uuid=True)))


# --- digests and the payload (MKT-2, MKT-5) ------------------------------------------------- #


def check_digest(connection_fp: str, program_id: int, member_status: str) -> str:
    """What a passing Check stores (MKT-5): it binds the connection, the program, and the
    status, so a change to any of them makes the stored Check stale."""
    return hashlib.sha256(f"{connection_fp}\n{program_id}\n{member_status}".encode()).hexdigest()


def event_live(event: Event, connection_fp: str) -> bool:
    """Enabled, and the stored Check is for this connection, program, and status."""
    return bool(
        event.marketo_enabled
        and event.marketo_checked_at is not None
        and event.marketo_program_id is not None
        and event.marketo_member_status is not None
        and event.marketo_check_digest
        == check_digest(connection_fp, event.marketo_program_id, event.marketo_member_status)
    )


def marketo_payload(lead: Lead, custom: dict[str, Any]) -> dict[str, str]:
    """The upsert record for one eligible lead: the CSV's values, raw (no spreadsheet
    neutralizing), under Marketo's REST names. A field with no configured API name is not
    sent, and neither is an empty value, so a push never blanks what Marketo already holds.
    Only eligible leads are pushed, so the opt-in is always Yes."""
    names = dict(_REST_FIELDS)
    if settings.marketo_field_conference_notes.strip():
        names["Conference Notes"] = settings.marketo_field_conference_notes.strip()
    if settings.marketo_field_list_upload_opt_in.strip():
        names["List Upload Opt-In"] = settings.marketo_field_list_upload_opt_in.strip()
    values = export.marketo_values(lead, custom, "Yes")
    return {names[column]: value for column, value in values.items() if column in names and value}


def payload_digest(payload: dict[str, str]) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


# --- what an eligible row still needs (MKT-4 rules a-d) ------------------------------------- #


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


def _gate(event: Event, connection_id: uuid.UUID, connection: Connection) -> str | None:
    if not event.marketo_enabled:
        return "disabled"
    if connection_id != connection.id:
        return "connection_changed"  # until a Check adopts the event's rows
    if not event_live(event, connection.fp):
        return "disabled"  # unchecked, or checked for another connection/program/status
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


# --- the connection registry (MKT-3) -------------------------------------------------------- #


@dataclass(frozen=True)
class Connection:
    id: uuid.UUID
    fp: str


async def register_connection(db: AsyncSession) -> Connection | None:
    """Record the configured connection as current and every other one as retired; None,
    with no write, when Marketo is disabled. Switching back to an earlier connection makes it
    current again: the same instance, so its bindings are still true."""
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
    await db.execute(
        update(MarketoConnection)
        .where(MarketoConnection.connection_fp != fp, MarketoConnection.retired_at.is_(None))
        .values(retired_at=func.now())
    )
    connection_id = (
        await db.execute(
            select(MarketoConnection.id).where(MarketoConnection.connection_fp == fp)
        )
    ).scalar_one()
    return Connection(id=connection_id, fp=fp)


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
    holds = await consent.processing_holds(db, leads)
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
    stamp = now()
    evaluated = created = 0
    for lead in leads:
        event = events[lead.event_id]
        row = rows.get(lead.id)
        hold = _gate(event, row.connection_id if row else connection.id, connection) or _hold(
            lead, holds[lead.id], lead.id in open_jobs
        )
        if row is None:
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
        kind = None
        if hold is None:
            digest = payload_digest(marketo_payload(lead, custom.get(lead.id, {})))
            kind = run_kind(row, event, digest)
        changed = row.snapshot_lead_updated_at is None or lead.updated_at > (
            row.snapshot_lead_updated_at
        )
        state, reason = _next(
            row,
            hold,
            kind,
            lead_changed=changed,
            changed_since_attempt=row.claim_at is None or lead.updated_at > row.claim_at,
            reevaluate=row.reevaluate_at is not None,
        )
        if (state, reason) != (row.state, row.hold_reason):
            if state == "queued":
                row.next_attempt_at = stamp
            row.state, row.hold_reason, row.updated_at = state, reason, stamp
        row.reevaluate_at = None
        row.snapshot_lead_updated_at = lead.updated_at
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
        await consent.mark_group_reevaluate(db, lead.event_id, lead.email.lower())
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
