"""Enrichment jobs: the auto policy, the claim, the daily quota, and the write-back (ENR-2).

A provider (app.core.enrichment) is pure; this module owns everything with state. A job is
queued in the same transaction that creates or extracts a lead without an email, so the lead the
phone receives already says `queued`. The worker cron claims due jobs, reserves one quota unit
per attempt, calls the provider outside any transaction, and writes the result back under the
claim token: a worker whose claim was taken over writes nothing.

Only the query leaves the deployment (`query_for`): the lead's name and company, plus its job
title, city, state, country, and LinkedIn URL when present. A job keeps at most three ranked
candidates and never the sources a provider cited. The lead's email is the one
lead field this module writes, and only when `is_writable` says so: both providers returned the
same mailbox at or above the threshold, on an address that is not consumer mail.

Timing: one attempt is cut off after ATTEMPT_DEADLINE_SECONDS (D, 240), the cron run that holds
it after 300 seconds (T, app.worker), and only a claim older than STALE_CLAIM_SECONDS (S, 600)
may be taken over. D < T < S, so an attempt has stopped before another worker can claim its job,
and the run's write-backs fit inside T. A provider call runs in a thread, which cannot be stopped:
an attempt cut off at D keeps its job `running` (and its concurrency slot) until the claim goes
stale, by which time the provider's own deadline has ended the thread.

Locks: every write-back follows the total order lead -> capture_image -> enrichment_job ->
marketo_sync -> marketo_person (it never takes a photo). The claim takes only job rows, under
one advisory lock, so the concurrency count it reads cannot change under it.
"""

from __future__ import annotations

import asyncio
import logging
import math
import uuid
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import any_, func, literal, select, text, update
from sqlalchemy.dialects.postgresql import ARRAY, UUID, distinct_on
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core import consent
from app.core.enrichment import (
    MAX_CANDIDATES,
    REASON_ERROR,
    Candidate,
    EnrichmentProvider,
    EnrichmentQuery,
    EnrichmentResult,
    get_enrichment_provider,
    is_writable,
)
from app.core.extraction import review_reasons, valid_email
from app.core.leads import (
    LeadNotFound,
    lock_lead,
    needs_review_without_extraction,
    scorable,
    touch,
)
from app.core.qualifiers import missing_required
from app.core.security import now
from app.database import SessionLocal
from app.models import ENRICHMENT_DECISIONS, EnrichmentJob, Event, Lead
from app.schemas import LeadEnrichmentOut

logger = logging.getLogger(__name__)

# pg_advisory_xact_lock key for the claim. Above the int4 range, so neither the owner-bootstrap
# key (7723391) nor any hashtext() key in app.core.auth can equal it.
ENRICHMENT_CLAIM_LOCK_KEY = int.from_bytes(b"scanenr1", "big")
ATTEMPT_DEADLINE_SECONDS = 240
STALE_CLAIM_SECONDS = 600
# A capped attempt waits this long before it asks for quota again, so a raised cap or a new
# UTC day takes effect within minutes without polling every cron tick.
CAP_RETRY = timedelta(minutes=10)
OPEN_STATES = ("queued", "running")
# RFC 5321's limit on an address in a mail path; a longer one is no mailbox, whatever its shape.
MAX_EMAIL_LENGTH = 254


def _uuid_array(ids):
    return literal(list(ids), type_=ARRAY(UUID(as_uuid=True)))


@asynccontextmanager
async def _session() -> AsyncIterator[AsyncSession]:
    async with SessionLocal() as db:
        async with db.begin():
            yield db


def enabled() -> bool:
    return settings.enrichment_provider != "disabled"


def query_for(lead: Lead) -> EnrichmentQuery | None:
    """The lookup query from the lead's current cleaned columns (never the *_raw ones), or None
    when the name or company is missing. Phone, email, notes, answers, and anything else a rep
    typed stay in the deployment."""
    return EnrichmentQuery.build(
        lead.first_name,
        lead.last_name,
        lead.company,
        job_title=lead.job_title,
        city=lead.city,
        state=lead.state,
        country=lead.country,
        linkedin_url=lead.linkedin_url,
    )


def _identity(query: EnrichmentQuery | None) -> tuple | None:
    """Who a query looks for. A changed hint (a corrected title) does not make the answer
    someone else's; a changed name or company does."""
    return None if query is None else (query.first_name, query.last_name, query.company)


async def _skip_reason(db: AsyncSession, lead: Lead) -> str | None:
    """Why this lead gets no provider call, or None. A lead with an email needs none; a lead
    without a full query has nothing to send; a lead whose attendee has not agreed to processing
    (a consent hold, spec CON-6) must not reach a third party."""
    if lead.email:
        return "email_present"
    if query_for(lead) is None:
        return "insufficient_input"
    return await consent.processing_hold(db, lead)


async def queue_auto(db: AsyncSession, lead: Lead) -> None:
    """The auto policy, in the caller's transaction after the lead row is written: a primary
    lead without an email on an auto-enrich event gets one job, once. A lead that ever had a job
    that was not skipped never gets another (R9), and the partial unique index makes a second
    open job a no-op. A lead that cannot be looked up gets a `skipped` job, so the phone shows
    why."""
    if not enabled() or lead.dedup_state != "primary" or lead.email:
        return
    auto = (
        await db.execute(select(Event.auto_enrich).where(Event.id == lead.event_id))
    ).scalar_one_or_none()
    if not auto:
        return
    looked_up = (
        await db.execute(
            select(EnrichmentJob.id)
            .where(EnrichmentJob.lead_id == lead.id, EnrichmentJob.state != "skipped")
            .limit(1)
        )
    ).first()
    if looked_up is not None:
        return
    reason = await _skip_reason(db, lead)
    stamp = now()
    await db.execute(
        pg_insert(EnrichmentJob)
        .values(
            id=uuid.uuid4(),
            lead_id=lead.id,
            state="skipped" if reason else "queued",
            reason=reason,
            next_attempt_at=None if reason else stamp,
            finished_at=stamp if reason else None,
        )
        .on_conflict_do_nothing()
    )


# --- the claim ----------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Claim:
    job_id: uuid.UUID
    lead_id: uuid.UUID
    token: uuid.UUID
    attempts: int


async def claim(db: AsyncSession) -> tuple[int, list[Claim]]:
    """Fail stale jobs with no attempts left, then claim due jobs: at most
    ENRICHMENT_CONCURRENCY minus the jobs still running anywhere. Returns (failed, claims).

    The advisory lock serializes every claim, so two overlapping runs cannot both read the
    same running count and together exceed the bound. SKIP LOCKED leaves a job whose write-back
    holds it for the next run."""
    await db.execute(
        text("SELECT pg_advisory_xact_lock(:key)"), {"key": ENRICHMENT_CLAIM_LOCK_KEY}
    )
    stamp = now()
    stale_before = stamp - timedelta(seconds=STALE_CLAIM_SECONDS)
    j = EnrichmentJob
    # A stale claim on its last attempt was cut off before it could finish itself, so nothing
    # else ever will: fail it here, the same end state as a last attempt that failed.
    cut_off = (
        await db.execute(
            update(j)
            .where(
                j.state == "running",
                j.claim_at < stale_before,
                j.attempts >= settings.enrichment_max_tries,
            )
            .values(
                state="failed",
                error="attempt_cut_off",
                reason=REASON_ERROR,
                claim_token=None,
                finished_at=stamp,
            )
            .returning(j.id)
        )
    ).all()
    running = (
        await db.execute(
            select(func.count()).where(j.state == "running", j.claim_at >= stale_before)
        )
    ).scalar_one()
    room = settings.enrichment_concurrency - running
    if room <= 0:
        return len(cut_off), []
    due = (
        (
            await db.execute(
                select(j)
                .where(
                    (
                        (j.state == "queued")
                        & (func.coalesce(j.next_attempt_at, j.created_at) <= stamp)
                    )
                    | ((j.state == "running") & (j.claim_at < stale_before))
                )
                .order_by(func.coalesce(j.next_attempt_at, j.created_at), j.id)
                .limit(room)
                .with_for_update(skip_locked=True)
            )
        )
        .scalars()
        .all()
    )
    claims = []
    for job in due:
        job.state, job.claim_token, job.claim_at = "running", uuid.uuid4(), stamp
        job.started_at = job.started_at or stamp
        job.attempts += 1
        claims.append(Claim(job.id, job.lead_id, job.claim_token, job.attempts))
    await db.flush()
    return len(cut_off), claims


async def _owned(db: AsyncSession, claim: Claim) -> EnrichmentJob | None:
    """The job, locked, if this claim still holds it."""
    return (
        await db.execute(
            select(EnrichmentJob)
            .where(
                EnrichmentJob.id == claim.job_id,
                EnrichmentJob.claim_token == claim.token,
                EnrichmentJob.state == "running",
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


# --- the quota ----------------------------------------------------------------------------- #


async def reserve_quota(db: AsyncSession, cap: int, when: datetime) -> bool:
    """Take one attempt from `when`'s UTC day, atomically: the row lock of the upsert makes two
    reservations at cap - 1 take one unit between them. A cap of 0 writes nothing."""
    reserved = await db.execute(
        text(
            "INSERT INTO enrichment_quota (day, used) "
            "SELECT CAST(:day AS DATE), 1 WHERE CAST(:cap AS INTEGER) > 0 "
            "ON CONFLICT (day) DO UPDATE SET used = enrichment_quota.used + 1 "
            "WHERE enrichment_quota.used < CAST(:cap AS INTEGER) RETURNING used"
        ),
        {"day": when.date(), "cap": cap},
    )
    return reserved.first() is not None


# --- one attempt --------------------------------------------------------------------------- #


def _backoff(attempts: int) -> timedelta:
    return timedelta(seconds=min(60 * 2 ** (attempts - 1), 900))


async def _prepare(claim: Claim, provider: EnrichmentProvider | None):
    """Before any provider call: skip a lead that needs none (no quota spent), then reserve
    one unit. A capped attempt goes back to the queue and gets its attempt back."""
    async with _session() as db:
        lead = await db.get(Lead, claim.lead_id)
        if lead is None:
            return None, "missing"
        reason = await _skip_reason(db, lead)
        if reason is None and provider is None:
            reason = "provider_unavailable"  # a provider without its keys (spec ENR-1)
        if reason is not None:
            await db.execute(
                update(EnrichmentJob)
                .where(EnrichmentJob.id == claim.job_id, EnrichmentJob.claim_token == claim.token)
                .values(state="skipped", reason=reason, claim_token=None, finished_at=now())
            )
            return None, "skipped"
        if not await reserve_quota(db, settings.enrichment_daily_cap or 0, now()):
            await db.execute(
                update(EnrichmentJob)
                .where(EnrichmentJob.id == claim.job_id, EnrichmentJob.claim_token == claim.token)
                .values(
                    state="queued",
                    reason="daily_cap",
                    attempts=EnrichmentJob.attempts - 1,
                    claim_token=None,
                    next_attempt_at=now() + CAP_RETRY,
                )
            )
            return None, "capped"
        return query_for(lead), None


async def run_one(claim: Claim, provider: EnrichmentProvider | None) -> str:
    """One claimed attempt. Returns what happened: written, review, not_found, no_change,
    queued (a retry), timed_out (retried once its claim is stale), failed, skipped, capped,
    stale (the claim was taken over), or missing."""
    query, outcome = await _prepare(claim, provider)
    if query is None:
        return outcome
    try:
        result = await asyncio.wait_for(
            asyncio.to_thread(provider.enrich, query), timeout=ATTEMPT_DEADLINE_SECONDS
        )
    except TimeoutError:
        # The thread may still be calling the provider: keep the slot, let the claim go stale.
        async with _session() as db:
            await db.execute(
                update(EnrichmentJob)
                .where(EnrichmentJob.id == claim.job_id, EnrichmentJob.claim_token == claim.token)
                .values(error="attempt_deadline", reason=REASON_ERROR)
            )
        return "timed_out"
    except Exception as exc:  # noqa: BLE001 — a provider should return errors; retry if it raises
        result = EnrichmentResult(
            reason=REASON_ERROR, error=f"provider_raised: {type(exc).__name__}", retryable=True
        )
    try:
        try:
            return await apply_result(claim, query, result, provider.name)
        except IntegrityError as exc:
            if "uq_lead_event_email" not in str(exc.orig):
                raise
            # Another capture took the address between the check and the write.
            return await apply_result(claim, query, result, provider.name, collided=True)
    except Exception as exc:  # noqa: BLE001 — the claim goes stale and is retried or failed
        # The type only: a database error's text can carry the address.
        logger.warning("enrichment write-back failed (%s); retried once stale", type(exc).__name__)
        return "error"


def _stored(candidate: Candidate) -> dict:
    return {
        "email": candidate.email.lower(),
        "confidence": candidate.confidence,
        "providers": list(candidate.providers),
        "method": candidate.method,
        "gate": candidate.gate,
    }


async def apply_result(
    claim: Claim,
    query: EnrichmentQuery,
    result: EnrichmentResult,
    provider_name: str,
    *,
    collided: bool = False,
) -> str:
    """Record the result under the lead lock and the claim token (lead, then job, in the
    total order). A claim that was taken over writes nothing at all, and neither does a result
    for a name or company a rep has changed since the query was sent: its candidates belong to
    someone else."""
    async with _session() as db:
        try:
            lead = await lock_lead(db, claim.lead_id)
        except LeadNotFound:
            return "missing"  # deleted; the job went with it
        job = await _owned(db, claim)
        if job is None:
            return "stale"
        stamp = now()
        job.provider = provider_name
        job.provider_version = (result.provider_version or "")[:80] or None
        job.reason = (result.reason or "")[:40] or None
        job.claim_token = None
        if _identity(query_for(lead)) != _identity(query):
            job.state, job.reason, job.finished_at = "no_change", "input_changed", stamp
            return "no_change"
        if result.error:
            job.error = result.error[:200]
            if result.retryable and job.attempts < settings.enrichment_max_tries:
                job.state, job.next_attempt_at = "queued", stamp + _backoff(job.attempts)
                return "queued"
            job.state, job.finished_at = "failed", stamp
            return "failed"
        if result.decision not in ENRICHMENT_DECISIONS:
            # A decision the job row cannot store would fail every write-back and hold the slot
            # until the claim went stale; a retry gets the same answer, so it ends here.
            job.state, job.reason, job.error = "failed", REASON_ERROR, "unknown_decision"
            job.finished_at = stamp
            return "failed"
        # Invalid, overlong, or out-of-range-confidence candidates are dropped before storing
        # (never clamped): the job row could not store them.
        candidates = [
            c for c in result.candidates
            if valid_email(c.email)
            and len(c.email) <= MAX_EMAIL_LENGTH
            and math.isfinite(c.confidence)
            and 0 <= c.confidence <= 1
        ][:MAX_CANDIDATES]
        best = candidates[0] if candidates else None
        job.error, job.finished_at = None, stamp
        job.decision = result.decision if best else "none"
        job.candidates = [_stored(c) for c in candidates]
        job.email = best.email.lower() if best else None
        job.confidence = best.confidence if best else None
        if best is None:
            job.state = "not_found"
            return "not_found"
        writable = (
            is_writable(result, settings.enrichment_confidence_threshold)
            and best is result.candidates[0]
        )
        if not writable:
            job.state = "done"  # a review candidate: shown, never written
            return "review"
        return await _write(db, lead, job, best.email.lower(), collided=collided)


async def _write(
    db: AsyncSession, lead: Lead, job: EnrichmentJob, email: str, *, collided: bool
) -> str:
    """Write the email, unless the lead has one, a rep owns the field, or another primary of
    the event holds the address (case-folded; the unique index is the backstop)."""
    reason = None
    if lead.email:
        reason = "email_present"
    elif "email" in (lead.edited_fields or []):
        reason = "rep_edited"  # a rep cleared it on purpose
    elif lead.dedup_state != "primary":
        reason = "not_primary"
    elif collided or (
        await db.execute(
            select(Lead.id).where(
                Lead.event_id == lead.event_id,
                Lead.id != lead.id,
                Lead.dedup_state == "primary",
                func.lower(Lead.email) == email,
            )
        )
    ).first() is not None:
        reason = "email_in_use"
    if reason is not None:
        job.state, job.reason = "no_change", reason
        return "no_change"
    # Every read before the first assignment: a dirty email must not be autoflushed into the
    # unique index by a later SELECT.
    still_review = await _needs_review_with(db, lead, email)
    lead.email = email
    lead.scorable = scorable(
        lead.email, lead.first_name, lead.last_name, lead.full_name_raw, lead.company
    )
    # Lower only: the address can clear the missing-email reason, but a found email never opens
    # a review, and a rep's own review flag stays theirs.
    if lead.needs_review and not still_review and "needs_review" not in (lead.edited_fields or []):
        lead.needs_review = False
    job.state, job.written_email = "done", email
    await touch(db, lead)
    # The lead joins an email group (spec CON-6), and Marketo re-checks it: no_email lifts.
    await consent.mark_group_reevaluate(db, lead.event_id, email)
    return "written"


async def _needs_review_with(db: AsyncSession, lead: Lead, email: str) -> bool:
    """The existing review derivation, as if the lead had this email: extraction's policy for a
    photo lead (its confidence included), the manual policy otherwise, and required answers."""
    if lead.image_object_key is not None:
        reasons = review_reasons(
            email=email,
            last_name=lead.last_name,
            company=lead.company,
            overall_confidence=lead.overall_confidence or 0.0,
            threshold=settings.extraction_confidence_threshold,
        )
        flagged = bool(reasons)
    else:
        flagged = needs_review_without_extraction(email, lead.last_name, lead.company)
    return flagged or await missing_required(db, lead.event_id, lead_id=lead.id)


# --- the run ------------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Run:
    claimed: int
    cut_off: int
    outcomes: tuple[str, ...]

    def count(self, outcome: str) -> int:
        return self.outcomes.count(outcome)


async def run_due(provider: EnrichmentProvider | None = ...) -> Run:
    """One cron run: claim, then run the claimed attempts concurrently."""
    async with _session() as db:
        cut_off, claims = await claim(db)
    if not claims:
        return Run(claimed=0, cut_off=cut_off, outcomes=())
    if provider is ...:
        try:
            provider = get_enrichment_provider()
        except Exception as exc:  # noqa: BLE001 — misconfiguration: skip, never strand a claim
            logger.warning("enrichment provider misconfigured (%s)", type(exc).__name__)
            provider = None
    outcomes = await asyncio.gather(*(run_one(c, provider) for c in claims))
    return Run(claimed=len(claims), cut_off=cut_off, outcomes=tuple(outcomes))


# --- the view ------------------------------------------------------------------------------ #


async def lead_enrichments(
    db: AsyncSession, leads: Sequence[Lead]
) -> dict[uuid.UUID, LeadEnrichmentOut]:
    """{lead id: enrichment view} for the leads that have a job, in one DISTINCT ON query. The
    job shown is the one that wrote the lead's email (its provenance), else the latest. Only the
    best candidate ships, and a consumer-mail address never does."""
    if not leads:
        return {}
    j = EnrichmentJob
    rows = (
        await db.execute(
            select(j)
            .where(j.lead_id == any_(_uuid_array(lead.id for lead in leads)))
            .ext(distinct_on(j.lead_id))
            .order_by(j.lead_id, j.written_email.is_(None), j.created_at.desc(), j.id.desc())
        )
    ).scalars()
    by_lead = {lead.id: lead for lead in leads}
    out = {}
    for job in rows:
        lead = by_lead[job.lead_id]
        best = job.candidates[0] if job.candidates else None
        hidden = best is not None and best.get("gate") == "consumer_mail"
        out[job.lead_id] = LeadEnrichmentOut(
            state=job.state,
            decision=job.decision,
            email=None if hidden or best is None else best["email"],
            confidence=best["confidence"] if best else None,
            providers=best["providers"] if best else [],
            reason=job.reason,
            written=job.written_email is not None
            and (lead.email or "").lower() == job.written_email,
            simulated=job.provider == "stub",
            finished_at=job.finished_at,
        )
    return out
