"""ARQ worker.

Hosts the background jobs. `extract_vision` (M1 §15) pulls a captured badge/card image
from object storage, runs the configured `ExtractionProvider` (Claude in prod, a stub in
tests), and writes the structured result back to the lead — filling only fields the rep
hasn't already edited, routing low-confidence/incomplete results to needs_review, and
retaining the original for human review. `ping` remains for broker liveness checks.

Two arq workers run from this module. `WorkerSettings` runs extraction, enrichment and the
storage sweeps. `MarketoWorkerSettings` runs only the Marketo crons, on its own queue and its
own service, so a burst of extraction work cannot hold them up.

Single-tenant: the worker reads/writes with a plain session (one deployment = one company,
no RLS), so a future GC sweep can scan all queued jobs / orphaned images freely.
"""

import asyncio
import logging
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path

from alembic.script import ScriptDirectory
from arq import Retry, cron
from arq import func as arq_func
from arq.connections import RedisSettings
from sqlalchemy import and_, func, or_, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core import storage, storage_usage
from app.core.capture_images import claim_images, finish_delete
from app.core.extraction import get_extraction_provider, review_reasons, valid_email
from app.core.guardrails import check_worker_runtime
from app.core.leads import touch
from app.core.marketo import get_marketo_client, install_log_redaction
from app.core.qualifiers import missing_required
from app.core.security import now
from app.database import SessionLocal
from app.models import CaptureImage, ExtractionJob, Lead

# ARQ configures a handler for its own "arq" logger only; without this the worker's own INFO
# lines (the sweep's only success signal) fall through to a handler-less root logger and are
# dropped. Mirror the API's format; keep arq's lines from printing twice.
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("arq").propagate = False
install_log_redaction()

logger = logging.getLogger(__name__)

PROVIDER_UNAVAILABLE = "extraction_provider_unavailable"


def arq_job_id(job_id) -> str:
    """One ARQ job per extraction job: a re-enqueue while a delivery is queued or in flight is
    a no-op (ARQ deduplicates on this id), so the sweep and an ARQ retry never race two
    deliveries. Results are not kept (WorkerSettings.keep_result = 0), so a finished job can be
    enqueued again by the sweep."""
    return f"extract:{job_id}"


# (extraction contact key -> lead column). full_name/phone map to the *_raw columns.
_FIELD_MAP = (
    ("email", "email"),
    ("first_name", "first_name"),
    ("last_name", "last_name"),
    ("full_name", "full_name_raw"),
    ("company", "company"),
    ("job_title", "job_title"),
    ("country", "country"),
    ("phone", "phone_raw"),
)


@asynccontextmanager
async def _session() -> AsyncIterator[AsyncSession]:
    """One job step = one transaction (no request to scope it)."""
    async with SessionLocal() as db:
        async with db.begin():
            yield db


async def ping(ctx: dict) -> str:
    return "pong"


def _scorable(email, first_name, last_name, full_name_raw, company) -> bool:
    has_name = bool((first_name and last_name) or full_name_raw)
    return bool(email) or (has_name and bool(company))


async def extract_vision(ctx: dict, *, job_id, lead_id, object_key: str) -> str:
    """Process one ExtractionJob."""
    job_id = uuid.UUID(str(job_id))
    lead_id = uuid.UUID(str(lead_id))

    # 1) Atomically claim the job. 'queued' is claimable; a 'running' job is only re-claimable
    #    once its started_at is older than the stale timeout (a worker that was killed or timed
    #    out mid-flight). Terminal states (done/refused/failed) are never re-run by a stray
    #    delivery; the sweep moves a job back to 'queued' first when it should run again. The
    #    single UPDATE makes the transition exclusive, so a redelivery can't double-process a
    #    FRESH running job. 0 rows means either the ingest commit hasn't landed yet (retry) or
    #    the job is terminal / actively running elsewhere.
    stale_before = now() - timedelta(seconds=settings.extraction_stale_running_seconds)
    async with _session() as db:
        claimed = (
            await db.execute(
                update(ExtractionJob)
                .where(
                    ExtractionJob.id == job_id,
                    or_(
                        ExtractionJob.state == "queued",
                        and_(
                            ExtractionJob.state == "running",
                            ExtractionJob.started_at < stale_before,
                        ),
                    ),
                )
                .values(state="running", started_at=now(), attempts=ExtractionJob.attempts + 1)
                .returning(ExtractionJob.attempts)
            )
        ).scalar_one_or_none()
        attempts = claimed
        if claimed is None:
            existing = await db.get(ExtractionJob, job_id)
            if existing is None:
                raise Retry(defer=2.0)  # ingest's commit hasn't landed; ARQ retries
            return existing.state  # done/refused, or freshly running elsewhere — don't re-run

    # 2) A cleanup may have detached this photo since the job was queued (spec STORE-2):
    #    never fetch or extract a deliberately removed original, and never reattach it. This
    #    runs before provider resolution so a stray delivery fails the same way with no AI.
    async with _session() as db:
        still_attached = (
            await db.execute(select(Lead.image_object_key).where(Lead.id == lead_id))
        ).scalar_one_or_none() == object_key
    if not still_attached:
        async with _session() as db:
            job = await db.get(ExtractionJob, job_id)
            if job is not None:
                job.state, job.error, job.finished_at = "failed", "photo_detached", now()
        return "failed"  # the lead keeps its review state; nothing is fetched or written back
    # 3) Resolve the provider, fetch the image, and extract — all OUTSIDE a DB transaction
    #    (the vision call is multi-second) and all guarded so nothing leaves the job stuck
    #    in 'running'.
    try:
        provider = get_extraction_provider()
    except Exception as exc:  # noqa: BLE001 — misconfiguration; keep image for a retry
        await _finalize(
            job_id,
            lead_id,
            lead_state="failed",
            job_state="failed",
            error=f"provider_init_failed: {type(exc).__name__}",
        )
        return "failed"
    if provider is None:
        # No AI configured (self-host without a key, or the key wasn't wired into the worker):
        # route the lead to manual review but KEEP the image; sweep_stuck_jobs re-enqueues
        # these once a provider exists. Purging here would silently destroy the only copy of
        # the capture.
        await _finalize(
            job_id,
            lead_id,
            lead_state="needs_review",
            job_state="failed",
            error=PROVIDER_UNAVAILABLE,
        )
        return "needs_review"
    try:
        image_bytes = await asyncio.to_thread(storage.get_object, object_key)
    except Exception as exc:  # noqa: BLE001 — transient/ordering; keep image for a retry
        return await _fail_or_retry(
            job_id, lead_id, f"image_fetch_failed: {type(exc).__name__}", attempts
        )
    try:
        result = await asyncio.to_thread(provider.extract, image_bytes)
    except Exception as exc:  # noqa: BLE001 — keep image for a retry/manual re-trigger
        return await _fail_or_retry(
            job_id, lead_id, f"extraction_failed: {type(exc).__name__}", attempts
        )

    if result.error and result.retryable:
        return await _fail_or_retry(job_id, lead_id, result.error, attempts)

    # 3) Write back. The original remains attached for human review, even on success.
    try:
        try:
            state = await _apply_result(job_id, lead_id, result)
        except IntegrityError as exc:
            if "uq_lead_event_email" not in str(exc.orig):
                raise
            # Two badge photos can discover the same email only AFTER ingest. Keep the
            # second capture and its notes as a duplicate, excluded from leaderboard totals.
            state = await _apply_result(job_id, lead_id, result, duplicate=True)
    except Exception as exc:  # noqa: BLE001 — database errors must not strand a running job
        return await _fail_or_retry(
            job_id, lead_id, f"writeback_failed: {type(exc).__name__}", attempts
        )
    return state


async def _apply_result(job_id, lead_id, result, *, duplicate: bool = False) -> str:
    async with _session() as db:
        job = await db.get(ExtractionJob, job_id)
        lead = await db.get(Lead, lead_id, with_for_update=True)
        # Integrity: never write across a job/lead mismatch.
        if job is None or lead is None or job.lead_id != lead.id:
            return "missing"
        if lead.image_object_key != job.image_object_key:
            # The photo was detached by a cleanup after this job read it (spec STORE-2): the
            # extracted fields belong to a photo the admin removed; write nothing back.
            job.state, job.error, job.finished_at = "failed", "photo_detached", now()
            return "failed"
        job.model_used = result.model_used or job.model_used
        job.finished_at = now()

        if result.error:
            lead.extraction_state, lead.needs_review = "failed", True
            job.state, job.error = "failed", result.error
            await touch(db, lead)
            return "failed"
        if result.refused:
            lead.extraction_state, lead.needs_review = "needs_review", True
            job.state, job.error = "refused", None
            await touch(db, lead)
            await _queue_enrichment(db, lead)
            return "needs_review"

        # Drop an invalid email rather than persisting garbage.
        result_email = result.email.lower() if valid_email(result.email) else None
        old_email, old_dedup = lead.email, lead.dedup_state
        if duplicate:
            lead.dedup_state = "duplicate"

        # rep-edits-win merge: fill only fields the rep hasn't set, and record confidence
        # ONLY for the fields extraction actually populated (so a kept rep value isn't
        # mislabeled with the AI's confidence in a rejected value).
        written: list[str] = []
        for contact_key, attr in _FIELD_MAP:
            value = result_email if contact_key == "email" else getattr(result, contact_key)
            if value and not getattr(lead, attr) and attr not in (lead.edited_fields or []):
                setattr(lead, attr, value)
                written.append(contact_key)
        confidence = {
            k: result.per_field_confidence[k] for k in written if k in result.per_field_confidence
        }
        lead.per_field_confidence = confidence or None
        lead.overall_confidence = result.overall_confidence
        lead.scorable = _scorable(
            lead.email, lead.first_name, lead.last_name, lead.full_name_raw, lead.company
        )
        reasons = review_reasons(
            email=lead.email,
            last_name=lead.last_name,
            company=lead.company,
            overall_confidence=result.overall_confidence,
            threshold=settings.extraction_confidence_threshold,
        )
        missing_answers = await missing_required(db, lead.event_id, lead_id=lead.id)
        if missing_answers:
            reasons.append("missing_required_event_answers")
        if lead.updated_by is not None and not lead.needs_review and not missing_answers:
            # A teammate already finished this lead by hand (and cleared review). A late
            # extraction, for example a sweep re-run after an API key was added, fills gaps
            # above but must not reopen their review.
            lead.extraction_state = "done"
        else:
            lead.needs_review = bool(reasons)
            lead.extraction_state = "needs_review" if reasons else "done"
        # Clear any stale error from a prior failed attempt (e.g. a provider-unavailable run that
        # later succeeded once the key was configured) so the poll endpoint doesn't report done +
        # a stale error (codex P2).
        job.state, job.error = "done", None
        # A worker writeback is a material change: a stale portal save must notice it.
        await touch(db, lead)
        # A new email or a new duplicate moves the lead between consent groups (spec CON-6).
        # Imported here: the consent module pulls in the API's dependencies.
        if old_email != lead.email or lead.dedup_state != old_dedup:
            from app.core import consent

            await consent.mark_group_reevaluate(
                db, lead.event_id, *(e for e in (old_email, lead.email) if e)
            )
        await _queue_enrichment(db, lead)
        return lead.extraction_state


async def _queue_enrichment(db: AsyncSession, lead: Lead) -> None:
    """Extraction finished without an email: the auto policy may queue a lookup, in this
    transaction, so the lead the phone polls next already says queued (spec ENR-2). Imported
    here for the same reason as consent above."""
    from app.core import enrichment_jobs

    await enrichment_jobs.queue_auto(db, lead)


async def _finalize(job_id, lead_id, *, lead_state, job_state, error) -> None:
    async with _session() as db:
        job = await db.get(ExtractionJob, job_id)
        lead = await db.get(Lead, lead_id, with_for_update=True)
        if job is not None:
            job.state, job.error, job.finished_at = job_state, error, now()
        if lead is not None:
            lead.extraction_state, lead.needs_review = lead_state, True
            await touch(db, lead)


async def _fail_or_retry(job_id, lead_id, error: str, attempts: int) -> str:
    """A TRANSIENT failure (image fetch / extraction call): retry via ARQ until the job's own
    attempt count (from the claim, so it survives redeliveries and sweeps) reaches
    settings.extraction_max_tries, then finalize to 'failed' so it can't loop forever (B2). On
    a retry, release the claim (running -> queued) and record the error but DON'T finalize the
    lead — it stays 'pending' so the next attempt can re-claim it. The image is retained either
    way so a retry can still read it."""
    if attempts < settings.extraction_max_tries:
        async with _session() as db:
            job = await db.get(ExtractionJob, job_id)
            if job is not None:
                job.state, job.error = "queued", error
        raise Retry(defer=min(2**attempts, 30))
    await _finalize(job_id, lead_id, lead_state="failed", job_state="failed", error=error)
    return "failed"


async def sweep_stuck_jobs(ctx: dict) -> int:
    """Re-enqueue extraction jobs that would otherwise sit forever.

    Three cases. (1) 'queued' and untouched for extraction_stale_running_seconds: the API's
    enqueue is best-effort, so a Redis blip at ingest time leaves a durable job row with no
    queue entry. (2) 'running' past the same threshold: ARQ's job timeout cancelled the
    delivery after the claim and dropped the queue entry; the claim's stale-running rule lets a
    fresh delivery take it over. (3) 'failed' with PROVIDER_UNAVAILABLE: a self-host that
    captured badges before an API key was configured; once a provider exists the kept images
    can finally be read, and the attempts spent on that configuration problem are reset. Jobs
    that exhausted their real attempts stay failed.

    A job stale in 'running' with no attempts left had its last attempt cut off before it
    could finalize itself, so nothing else ever will: the sweep fails it here and sends the
    lead to review with its photo kept, the same end state as a last attempt that failed.

    `started_at` doubles as "last touched" for queued jobs: the sweep stamps it on re-enqueue
    so the same job is not re-enqueued on every run while it waits for a worker. Bounded per
    run; returns how many were handed to the queue (jobs cut off on their last attempt are
    failed and logged, not counted)."""
    cutoff = now() - timedelta(seconds=settings.extraction_stale_running_seconds)
    cut_off = and_(
        ExtractionJob.state == "running",
        ExtractionJob.started_at < cutoff,
        ExtractionJob.attempts >= settings.extraction_max_tries,
    )
    async with _session() as db:
        # The conditional UPDATE is the same exclusive transition as the claim, so a stray
        # delivery that re-claims the job first wins and this skips it.
        lead_ids = (
            (
                await db.execute(
                    update(ExtractionJob)
                    .where(
                        cut_off,
                        ExtractionJob.id.in_(
                            select(ExtractionJob.id)
                            .where(cut_off)
                            .order_by(ExtractionJob.created_at)
                            .limit(settings.extraction_sweep_batch_size)
                        ),
                    )
                    .values(state="failed", error="attempt_cut_off", finished_at=now())
                    .returning(ExtractionJob.lead_id)
                )
            )
            .scalars()
            .all()
        )
        for lead_id in lead_ids:
            lead = await db.get(Lead, lead_id, with_for_update=True)
            if lead is not None:
                lead.extraction_state, lead.needs_review = "failed", True
                await touch(db, lead)
    if lead_ids:
        logger.warning(
            "sweep: %d job(s) cut off on their last attempt; sent to review", len(lead_ids)
        )
    try:
        provider_ready = get_extraction_provider() is not None
    except Exception as exc:  # noqa: BLE001 — a bad EXTRACTION_PROVIDER must not stop cases 1-2
        logger.warning("sweep: extraction provider misconfigured (%s); skipping re-runs", exc)
        provider_ready = False
    conditions = [
        and_(
            ExtractionJob.state == "queued",
            func.coalesce(ExtractionJob.started_at, ExtractionJob.created_at) < cutoff,
            ExtractionJob.attempts < settings.extraction_max_tries,
        ),
        and_(
            ExtractionJob.state == "running",
            ExtractionJob.started_at < cutoff,
            ExtractionJob.attempts < settings.extraction_max_tries,
        ),
    ]
    if provider_ready:
        conditions.append(
            and_(ExtractionJob.state == "failed", ExtractionJob.error == PROVIDER_UNAVAILABLE)
        )
    async with _session() as db:
        jobs = (
            (
                await db.execute(
                    select(ExtractionJob)
                    .where(or_(*conditions))
                    .order_by(ExtractionJob.created_at)
                    .limit(settings.extraction_sweep_batch_size)
                )
            )
            .scalars()
            .all()
        )
        touched = now()
        for job in jobs:
            if job.state == "running":
                continue  # the claim re-takes a stale running job; only the delivery is missing
            if job.error == PROVIDER_UNAVAILABLE:
                job.attempts = 0
            job.state, job.error, job.started_at = "queued", None, touched
        picked = [(j.id, j.lead_id, j.image_object_key) for j in jobs]
    redis = ctx["redis"]
    enqueued = 0
    for job_id, lead_id, object_key in picked:
        job = await redis.enqueue_job(
            "extract_vision",
            job_id=str(job_id),
            lead_id=str(lead_id),
            object_key=object_key,
            _job_id=arq_job_id(job_id),
        )
        enqueued += job is not None  # None: a delivery for this job is already queued/running
    if picked:
        logger.info("sweep: %d stuck job(s) found, %d handed to the queue", len(picked), enqueued)
    return enqueued


async def sweep_capture_images(ctx: dict) -> int:
    from app.core import photo_cleanup

    async with _session() as db:
        keys = await claim_images(db)
    count = 0
    for key in keys:
        try:
            await asyncio.to_thread(storage.delete_object, key)
        except Exception as exc:  # noqa: BLE001 — the durable claim remains scheduled for retry
            logger.warning("capture image deletion failed; will retry")
            async with _session() as db:
                await storage_usage.record_measurement(
                    db, key, size=None, error=storage_usage.sanitize_error(exc)
                )
                await photo_cleanup.note_failure(db, key, storage_usage.sanitize_error(exc))
            continue
        async with _session() as db:
            op_id = (
                await db.execute(
                    select(CaptureImage.cleanup_id).where(CaptureImage.object_key == key)
                )
            ).scalar_one_or_none()
            await finish_delete(db, key)
            if op_id is not None:
                await photo_cleanup.refresh(db, op_id)
        count += 1
    return count


async def sweep_storage_measurements(ctx: dict) -> int:
    """Measure a bounded batch of photo objects against storage (spec STORE-1): register any
    legacy attachments first, pick unmeasured then stalest keys, HEAD each outside a
    transaction, and record the size, absence, or a sanitized failure."""
    async with _session() as db:
        await storage_usage.register_legacy_attachments(db)
    async with _session() as db:
        keys = await storage_usage.keys_to_measure(db)
    measured = 0
    for key in keys:
        try:
            size = await asyncio.wait_for(
                asyncio.to_thread(storage.object_size, key), timeout=storage_usage.HEAD_TIMEOUT
            )
            error = None
        except TimeoutError:
            size, error = None, "Timeout"  # the provider hung: degraded, and visibly so
        except Exception as exc:  # noqa: BLE001 — recorded, never raised into the cron
            size = None
            try:
                error = storage_usage.sanitize_error(exc)
            except Exception:  # noqa: BLE001 — the sanitizer itself must never end the run
                error = type(exc).__name__
        async with _session() as db:
            await storage_usage.record_measurement(db, key, size=size, error=error)
        measured += error is None
    return measured


async def sweep_browser_credentials(ctx: dict) -> int:
    from app.core.web_sessions import expire_browser_credentials

    async with _session() as db:
        return await expire_browser_credentials(db)


# Per hourly run: up to 25 batches of 200 rows, each its own short transaction, stopping early
# once a batch comes back short. 5,000 rows/hour clears any plausible administration volume,
# so retention converges instead of trailing a busy day forever.
ACTIVITY_EXPIRY_BATCH = 200
ACTIVITY_EXPIRY_MAX_BATCHES = 25


async def sweep_admin_activity(ctx: dict) -> int:
    from app.core.activity import expire_activity

    total = 0
    for _ in range(ACTIVITY_EXPIRY_MAX_BATCHES):
        async with _session() as db:
            removed = await expire_activity(
                db,
                retention_days=settings.admin_activity_retention_days,
                batch_size=ACTIVITY_EXPIRY_BATCH,
            )
        total += removed
        if removed < ACTIVITY_EXPIRY_BATCH:
            break
    return total


async def alert_marketo_health(ctx: dict) -> str:
    """Every 5 minutes, post the Marketo sync's health to ALERT_WEBHOOK_URL (spec MKT-5
    amendment). It runs here, not on the Marketo worker it watches. Without a URL this is a
    no-op: no session, no statement."""
    if not settings.alert_webhook_url.strip():
        return "off"
    from app.core import marketo_alert

    return await marketo_alert.run(ctx["redis"])


# The Marketo sweep of each tick converges, so 25 batches of 200 per run is enough. The hourly
# backstop re-reads every synced and held row, so it walks the whole table, however long, under
# its own job timeout; a cap would leave the rows past it unexamined forever.
MARKETO_SWEEP_MAX_BATCHES = 25
MARKETO_BACKSTOP_TIMEOUT_SECONDS = 30 * 60


async def _purge_retired_marketo_persons() -> int:
    """Delete the Marketo persons of connections retired more than 30 days ago (spec MKT-3),
    batch by batch. Only connections that were already retired that long ago are purged. It
    runs while Marketo is off too, so that those purges still happen."""
    from app.core import marketo_sync

    deleted = 0
    while True:
        async with _session() as db:
            batch = await marketo_sync.purge_retired_persons(db)
        deleted += batch.deleted
        if max(batch.unbound, batch.deleted) < marketo_sync.PURGE_BATCH:
            break
    if deleted:
        logger.info("marketo purge: %d retired person binding(s) deleted", deleted)
    return deleted


async def _sweep_marketo(backstop: bool) -> int:
    from app.core import marketo_sync

    async with _session() as db:
        connection = await marketo_sync.register_connection(db)
    if backstop:
        # After the registry: it may un-retire one. A purge failure must never skip the
        # re-evaluation below, which is what keeps a missed mark from leaving a stale green.
        try:
            await _purge_retired_marketo_persons()
        except Exception:  # noqa: BLE001 — logged; the next hourly run tries again
            logger.exception("marketo purge failed")
    if connection is None:
        return 0  # Marketo is disabled: no registry row and no sync rows
    evaluated, after, batches = 0, None, 0
    while backstop or batches < MARKETO_SWEEP_MAX_BATCHES:
        async with _session() as db:
            batch = await marketo_sync.sweep_marketo_eligibility(
                db, connection, backstop=backstop, after=after, limit=marketo_sync.SWEEP_BATCH
            )
        evaluated, batches = evaluated + batch.evaluated, batches + 1
        if batch.candidates < marketo_sync.SWEEP_BATCH:
            break
        after = batch.last  # strictly increasing, so the walk ends
    if evaluated:
        logger.info(
            "marketo sweep%s: %d row(s) evaluated", " (hourly backstop)" if backstop else "",
            evaluated,
        )
    return evaluated


async def sweep_marketo_eligibility(ctx: dict) -> int:
    """Create and re-evaluate Marketo sync rows (spec MKT-4). No network."""
    return await _sweep_marketo(backstop=False)


async def sweep_marketo_backstop(ctx: dict) -> int:
    """Once an hour, purge retired connections' persons (spec MKT-3), then re-evaluate every
    synced and held row too (spec MKT-4 backstop)."""
    return await _sweep_marketo(backstop=True)


# The tick's sweep stops after MARKETO_SWEEP_TIMEOUT_SECONDS (the limit the per-minute sweep
# had), its sync run starts no call after its 20-minute deadline
# (marketo_sync.RUN_DEADLINE_SECONDS), and each call takes at most 30 s (spec MKT-1). The tick's
# timeout is above their sum and below the 30-minute stale-claim age, so a run that is cut off
# has stopped before another worker may take over its claims.
MARKETO_SYNC_TIMEOUT_SECONDS = 25 * 60
MARKETO_SWEEP_TIMEOUT_SECONDS = 120
# The program refresh starts no request after the sync run's 20-minute deadline; its lease
# outlasts this (app.core.marketo_assets.RUN_TIMEOUT_SECONDS).
MARKETO_REFRESH_TIMEOUT_SECONDS = 30 * 60


async def sync_marketo_leads(ctx: dict) -> int:
    """Push due Marketo sync rows with the worker's client (spec MKT-4). Without a client
    (`MARKETO_PROVIDER=disabled`) this is a no-op: no session, no statement, no write."""
    client = ctx.get("marketo")
    if client is None:
        return 0
    from app.core import marketo_sync

    async with _session() as db:
        connection = await marketo_sync.register_connection(db)
    if connection is None:
        return 0
    run = await marketo_sync.sync_marketo_leads(client, connection)
    if run.claimed:
        logger.info(
            "marketo sync: %d row(s) claimed, %d synced, %d call(s)",
            run.claimed, run.synced, run.calls,
        )
    return run.synced


async def refresh_marketo_programs(ctx: dict) -> int:
    """Refresh the program cache (app.core.marketo_assets): resume the run in progress, or start
    a full one. Nightly, and on demand from the Company page. With Marketo disabled: no client,
    no session, no call."""
    from app.core import marketo_assets

    return (await marketo_assets.run_refresh(start=True)).kept


async def resume_marketo_programs(ctx: dict) -> int:
    """Resume a refresh that stopped at its page cap or on a call budget; start none."""
    from app.core import marketo_assets

    return (await marketo_assets.run_refresh(start=False)).kept


async def marketo_tick(ctx: dict) -> int:
    """Every MARKETO_SYNC_INTERVAL_SECONDS (spec MKT-4): the eligibility sweep, then a sync run,
    so a lead that becomes eligible is sent by the next tick. One tick at a time on the
    database (BDFL M3): arq starts a tick on schedule while the last one still runs, and that
    tick finds the push lock held and returns 0. With `MARKETO_PROVIDER=disabled` this is a
    no-op: no session, no statement."""
    if ctx.get("marketo") is None:
        return 0
    from app.core import marketo_sync

    async with marketo_sync.push_lock() as held:
        if not held:
            return 0
        try:
            async with asyncio.timeout(MARKETO_SWEEP_TIMEOUT_SECONDS):
                await _sweep_marketo(backstop=False)
        except Exception as exc:  # noqa: BLE001 — the rows already queued still go out
            # By class only: a database error's text can carry a lead's values.
            logger.error("marketo sweep failed (%s); the sync runs", type(exc).__name__)
        return await sync_marketo_leads(ctx)


class _QuietTicks(logging.Filter):
    """Drops arq's INFO start and finish lines of the tick, two every few seconds. Every other
    arq line of the tick (a failure, a cancel, an abort), and the tick's own line when it sweeps
    or claims rows, still log."""

    # arq.worker.Worker.run_job's start and finish lines (arq 0.28.0), verbatim.
    _DROPPED = frozenset({"%6.2fs → %s(%s)%s", "%6.2fs ← %s ● %s"})

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args if isinstance(record.args, tuple) else ()
        return not (
            record.levelno == logging.INFO
            and record.msg in self._DROPPED
            and len(args) > 1
            and args[1] == "cron:marketo_tick"
        )


# One enrichment run claims at most ENRICHMENT_CONCURRENCY attempts and runs them at once, each
# cut off at its deadline D (app.core.enrichment_jobs, 240 s). The run's timeout T is above D, so
# the write-backs finish, and below the stale-claim age S (600 s), so a run that is cut off has
# stopped before another worker may take over its claims: D < T < S.
ENRICHMENT_RUN_TIMEOUT_SECONDS = 300


async def enrich_leads(ctx: dict) -> int:
    """Run due email lookups (spec ENR-2). With `ENRICHMENT_PROVIDER=disabled` this is a no-op:
    no session, no statement, no write. Logs counts only, never a name or an address."""
    if settings.enrichment_provider == "disabled":
        return 0
    from app.core import enrichment_jobs

    run = await enrichment_jobs.run_due()
    if run.claimed:
        logger.info(
            "enrichment: %d job(s) claimed, %d written, %d for review, %d not found",
            run.claimed, run.count("written"), run.count("review"), run.count("not_found"),
        )
    failed = run.count("failed") + run.count("error") + run.cut_off
    if failed or run.count("timed_out") or run.count("capped"):
        logger.warning(
            "enrichment: %d job(s) failed, %d timed out, %d held by ENRICHMENT_DAILY_CAP",
            failed, run.count("timed_out"), run.count("capped"),
        )
    return run.count("written")


async def startup(ctx: dict) -> None:
    """Refuse to run with integration settings this process cannot honor (spec MKT-1). The arq
    CLI configures its own logger after importing this module, so its handler gets the
    redaction filter here: arq's job-failure lines (the exception text and traceback) never
    reach the root handler."""
    install_log_redaction(logging.getLogger("arq"))
    check_worker_runtime(settings)


# The Marketo worker can start before the API's preDeployCommand has migrated the database.
MIGRATION_POLL_SECONDS = 5
_MIGRATIONS = Path(__file__).resolve().parents[1] / "migrations"


async def _database_revisions() -> set[str]:
    async with SessionLocal() as db:
        return set((await db.execute(text("SELECT version_num FROM alembic_version"))).scalars())


async def wait_for_migrations() -> None:
    """Wait until the database is at this code's migration head, checking every
    MIGRATION_POLL_SECONDS with a log line. It never exits: a worker that exits at startup can
    fail its Render deploy. A revision this code does not know means the database is ahead (a
    newer API migrated it): the worker runs, with a warning."""
    script = ScriptDirectory(str(_MIGRATIONS))
    heads = set(script.get_heads())
    known = {revision.revision for revision in script.walk_revisions()}
    while True:
        try:
            current = await _database_revisions()
            seen = ", ".join(sorted(current)) or "no revision"
        except Exception as exc:  # noqa: BLE001 — not migrated or not reachable yet: wait
            current, seen = set(), f"unreadable ({type(exc).__name__})"
        if current == heads:
            return
        if current - known:
            logger.warning(
                "marketo worker: database at %s, unknown to this code (head %s); assuming the "
                "database is ahead and starting",
                seen, ", ".join(sorted(heads)),
            )
            return
        logger.info(
            "marketo worker: waiting for migrations (database at %s, code at %s); next check "
            "in %d s",
            seen, ", ".join(sorted(heads)), MIGRATION_POLL_SECONDS,
        )
        await asyncio.sleep(MIGRATION_POLL_SECONDS)


async def marketo_startup(ctx: dict) -> None:
    """The same checks, then hold one client for the worker's lifetime and record its
    connection as the current one (MKT-3), once the database is migrated. With Marketo
    disabled it reads nothing and stays up, idle: a worker that exits is restarted by Render
    in a loop."""
    await startup(ctx)
    arq_worker = logging.getLogger("arq.worker")
    if not any(isinstance(f, _QuietTicks) for f in arq_worker.filters):
        arq_worker.addFilter(_QuietTicks())
    if settings.marketo_provider != "disabled":
        await wait_for_migrations()
    ctx["marketo"] = get_marketo_client()
    if ctx["marketo"] is not None:
        from app.core import marketo_sync

        async with _session() as db:
            await marketo_sync.register_connection(db)


async def shutdown(ctx: dict) -> None:
    client = ctx.pop("marketo", None)
    if client is not None:
        await client.aclose()


class WorkerSettings:
    functions = [ping, extract_vision]
    on_startup = startup
    cron_jobs = [
        cron(sweep_stuck_jobs, minute={0, 5, 10, 15, 20, 25, 30, 35, 40, 45, 50, 55}),
        cron(sweep_capture_images, minute=set(range(60)), second=30),
        cron(sweep_browser_credentials, minute=set(range(0, 60, 5)), second=45),
        cron(sweep_storage_measurements, minute=set(range(2, 60, 10)), second=15),
        cron(sweep_admin_activity, minute={12}, second=30),
        cron(alert_marketo_health, minute=set(range(1, 60, 5)), second=5, timeout=60, max_tries=1),
        # Like the Marketo push: each job's `attempts` is the retry budget, never ARQ's.
        cron(
            enrich_leads,
            second={0, 20, 40},
            timeout=ENRICHMENT_RUN_TIMEOUT_SECONDS,
            max_tries=1,
        ),
    ]
    redis_settings = RedisSettings.from_dsn(settings.redis_url)
    max_tries = settings.extraction_max_tries
    # Results are never read, and a kept result would block the sweep from re-enqueueing a
    # finished job under its stable id (see arq_job_id).
    keep_result = 0
    # Bound a single attempt so a hung vision call can't hold a job 'running' forever; a job
    # exceeding this is picked up again once it passes the stale-running threshold if it has
    # attempts left; if it was cut off on its last attempt, the sweep fails it and sends the
    # lead to review (B2).
    job_timeout = settings.extraction_job_timeout_seconds


class MarketoWorkerSettings:
    """The Marketo tick (sweep, then sync), backstop (with the purge), and program refresh crons,
    the Refresh list job, and the Marketo client. Run one instance. The `marketo_sync` rows in
    Postgres are the queue; arq only schedules the runs, so a lost Redis job loses no work. With
    Marketo disabled the worker stays up and the crons find nothing to do."""

    queue_name = "arq:marketo"
    on_startup = marketo_startup
    on_shutdown = shutdown
    # "Refresh list" on the Company page queues this one (app.core.marketo_assets).
    functions = [
        arq_func(
            refresh_marketo_programs,
            timeout=MARKETO_REFRESH_TIMEOUT_SECONDS,
            max_tries=1,
        ),
    ]
    cron_jobs = [
        cron(
            sweep_marketo_backstop,
            minute={37},
            second=20,
            timeout=MARKETO_BACKSTOP_TIMEOUT_SECONDS,
        ),
        # The durable retry budget is each row's `attempts`, enforced by the claim; ARQ never
        # retries a run.
        cron(
            marketo_tick,
            second=set(range(0, 60, settings.marketo_sync_interval_seconds)),
            timeout=MARKETO_SYNC_TIMEOUT_SECONDS,
            max_tries=1,
        ),
        # The full refresh runs after Marketo's daily quota resets (00:00 CST, 06:00 UTC); a run
        # that stopped early resumes at the next hour's run.
        cron(
            refresh_marketo_programs,
            hour={7},
            minute={23},
            second=0,
            timeout=MARKETO_REFRESH_TIMEOUT_SECONDS,
            max_tries=1,
        ),
        cron(
            resume_marketo_programs,
            minute={53},
            second=35,
            timeout=MARKETO_REFRESH_TIMEOUT_SECONDS,
            max_tries=1,
        ),
    ]
    redis_settings = RedisSettings.from_dsn(settings.redis_url)
    # No job's result is read.
    keep_result = 0
