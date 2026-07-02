"""ARQ worker.

Hosts the background jobs. `extract_vision` (M1 §15) pulls a captured badge/card image
from object storage, runs the configured `ExtractionProvider` (Claude in prod, a stub in
tests), and writes the structured result back to the lead — filling only fields the rep
hasn't already edited, routing low-confidence/incomplete results to needs_review, and
purging the image afterward (PII default). `ping` remains for broker liveness checks.

Single-tenant: the worker reads/writes with a plain session (one deployment = one company,
no RLS), so a future GC sweep can scan all queued jobs / orphaned images freely.
"""

import asyncio
import logging
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta

from arq import Retry
from arq.connections import RedisSettings
from sqlalchemy import and_, or_, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core import storage
from app.core.extraction import get_extraction_provider, review_reasons, valid_email
from app.core.security import now
from app.database import SessionLocal
from app.models import ExtractionJob, Lead

logger = logging.getLogger(__name__)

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


async def _maybe_purge(object_key: str) -> None:
    """Purge the capture image (PII default). Best-effort — a TTL sweep is the backstop."""
    if settings.retain_capture_image:
        return
    try:
        await asyncio.to_thread(storage.delete_object, object_key)
    except Exception:  # noqa: BLE001
        logger.warning("failed to purge capture image %s", object_key)


async def extract_vision(ctx: dict, *, job_id, lead_id, object_key: str) -> str:
    """Process one ExtractionJob."""
    job_id = uuid.UUID(str(job_id))
    lead_id = uuid.UUID(str(lead_id))

    # 1) Atomically claim the job. queued/failed are always claimable; a 'running' job is only
    #    re-claimable once its started_at is older than the stale timeout (a worker that was
    #    killed/timed-out mid-flight). The single UPDATE makes the transition exclusive, so a
    #    redelivery can't double-process a FRESH running job. 0 rows means either the ingest
    #    commit hasn't landed yet (retry) or the job is done/refused/actively running elsewhere.
    stale_before = now() - timedelta(seconds=settings.extraction_stale_running_seconds)
    async with _session() as db:
        claimed = (
            await db.execute(
                update(ExtractionJob)
                .where(
                    ExtractionJob.id == job_id,
                    or_(
                        ExtractionJob.state.in_(("queued", "failed")),
                        and_(
                            ExtractionJob.state == "running",
                            ExtractionJob.started_at < stale_before,
                        ),
                    ),
                )
                .values(state="running", started_at=now(), attempts=ExtractionJob.attempts + 1)
                .returning(ExtractionJob.id)
            )
        ).scalar_one_or_none()
        if claimed is None:
            existing = await db.get(ExtractionJob, job_id)
            if existing is None:
                raise Retry(defer=2.0)  # ingest's commit hasn't landed; ARQ retries
            return existing.state  # done/refused, or freshly running elsewhere — don't re-run

    # 2) Resolve the provider, fetch the image, and extract — all OUTSIDE a DB transaction
    #    (the vision call is multi-second) and all guarded so nothing leaves the job stuck
    #    in 'running'.
    try:
        provider = get_extraction_provider()
    except Exception as exc:  # noqa: BLE001 — misconfiguration; keep image for a retry
        await _finalize(job_id, lead_id, lead_state="failed",
                        job_state="failed", error=f"provider_init_failed: {exc}")
        return "failed"
    if provider is None:
        # No AI configured (self-host without a key, or the key wasn't wired into the worker):
        # route the lead to manual review but KEEP the image and leave the job re-runnable
        # (state 'failed' is re-claimable) so extraction can complete once a key is configured.
        # Purging here would silently destroy the only copy of the capture (ELEVATION_PLAN C1).
        await _finalize(job_id, lead_id, lead_state="needs_review",
                        job_state="failed", error="extraction_provider_unavailable")
        return "needs_review"
    try:
        image_bytes = await asyncio.to_thread(storage.get_object, object_key)
    except Exception as exc:  # noqa: BLE001 — transient/ordering; keep image for a retry
        return await _fail_or_retry(ctx, job_id, lead_id, f"image_fetch_failed: {exc}")
    try:
        result = await asyncio.to_thread(provider.extract, image_bytes)
    except Exception as exc:  # noqa: BLE001 — keep image for a retry/manual re-trigger
        return await _fail_or_retry(ctx, job_id, lead_id, f"extraction_failed: {exc}")

    # 3) Write back, then purge — we got what we needed from the image.
    state = await _apply_result(job_id, lead_id, result)
    await _maybe_purge(object_key)
    return state


async def _apply_result(job_id, lead_id, result) -> str:
    async with _session() as db:
        job = await db.get(ExtractionJob, job_id)
        lead = await db.get(Lead, lead_id)
        # Integrity: never write across a job/lead mismatch.
        if job is None or lead is None or job.lead_id != lead.id:
            return "missing"
        job.model_used = result.model_used or job.model_used
        job.finished_at = now()

        if result.error:
            lead.extraction_state, lead.needs_review = "failed", True
            job.state, job.error = "failed", result.error
            return "failed"
        if result.refused:
            lead.extraction_state, lead.needs_review = "needs_review", True
            job.state, job.error = "refused", None
            return "needs_review"

        # Drop an invalid email rather than persisting garbage.
        result_email = result.email.lower() if valid_email(result.email) else None

        # rep-edits-win merge: fill only fields the rep hasn't set, and record confidence
        # ONLY for the fields extraction actually populated (so a kept rep value isn't
        # mislabeled with the AI's confidence in a rejected value).
        written: list[str] = []
        for contact_key, attr in _FIELD_MAP:
            value = result_email if contact_key == "email" else getattr(result, contact_key)
            if value and not getattr(lead, attr):
                setattr(lead, attr, value)
                written.append(contact_key)
        confidence = {
            k: result.per_field_confidence[k]
            for k in written
            if k in result.per_field_confidence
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
        lead.needs_review = bool(reasons)
        lead.extraction_state = "needs_review" if reasons else "done"
        # Clear any stale error from a prior failed attempt (e.g. a provider-unavailable run that
        # later succeeded once the key was configured) so the poll endpoint doesn't report done +
        # a stale error (codex P2).
        job.state, job.error = "done", None
        return lead.extraction_state


async def _finalize(job_id, lead_id, *, lead_state, job_state, error) -> None:
    async with _session() as db:
        job = await db.get(ExtractionJob, job_id)
        lead = await db.get(Lead, lead_id)
        if job is not None:
            job.state, job.error, job.finished_at = job_state, error, now()
        if lead is not None:
            lead.extraction_state, lead.needs_review = lead_state, True


async def _fail_or_retry(ctx: dict, job_id, lead_id, error: str) -> str:
    """A TRANSIENT failure (image fetch / extraction call): retry via ARQ until the try count
    reaches settings.extraction_max_tries, then finalize to 'failed' on the last attempt so it
    can't loop forever (B2). On a retry, release the claim (running -> queued) and record the
    error but DON'T finalize the lead — it stays 'pending' so the next attempt can re-claim it.
    The image is retained either way so a retry/manual re-trigger can still read it."""
    job_try = ctx.get("job_try", 1)
    if job_try < settings.extraction_max_tries:
        async with _session() as db:
            job = await db.get(ExtractionJob, job_id)
            if job is not None:
                job.state, job.error = "queued", error
        raise Retry(defer=min(2**job_try, 30))
    await _finalize(job_id, lead_id, lead_state="failed", job_state="failed", error=error)
    return "failed"


class WorkerSettings:
    functions = [ping, extract_vision]
    redis_settings = RedisSettings.from_dsn(settings.redis_url)
    max_tries = settings.extraction_max_tries
    # Bound a single attempt so a hung vision call can't hold a job 'running' forever; a job
    # exceeding this is picked up again once it passes the stale-running threshold (B2).
    job_timeout = settings.extraction_job_timeout_seconds
