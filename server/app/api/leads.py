import asyncio
import logging
import uuid

from botocore.exceptions import ClientError
from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import consent, enrichment_jobs, idempotency, storage
from app.core import leads as corrections
from app.core.capture_images import lock_image
from app.core.extraction import review_reasons
from app.core.lead_views import lead_out, lead_outs
from app.core.qualifiers import missing_required
from app.core.request_id import get_request_id
from app.core.security import now
from app.database import after_commit, get_db
from app.deps import CurrentUser, get_current_user
from app.models import Event, EventCustomField, ExtractionJob, Lead, LeadCustomValue
from app.schemas import (
    ExtractionStatusOut,
    LeadCreate,
    LeadListResponse,
    LeadOut,
    LeadPatch,
)
from app.worker import arq_job_id

logger = logging.getLogger(__name__)

router = APIRouter(tags=["leads"])

_ADMINS = ("admin", "owner")


def _enqueue_extraction(db: AsyncSession, request: Request, enqueue: dict | None) -> None:
    """Best-effort enqueue of the vision-extraction job, after the request commits: a worker
    must never be told about a job row that is still uncommitted (it would spin on Retry) or
    that a failed commit is about to discard. The ExtractionJob row is the durable record; if
    the ARQ pool is absent (tests) or Redis is down, the row stays 'queued' and the worker's
    periodic sweep (app.worker.sweep_stuck_jobs) enqueues it later."""
    if enqueue is None:
        return
    pool = getattr(request.app.state, "arq_pool", None)
    if pool is None:
        return

    async def send() -> None:
        try:
            await pool.enqueue_job(
                "extract_vision",
                job_id=enqueue["job_id"],
                lead_id=enqueue["lead_id"],
                object_key=enqueue["object_key"],
                _job_id=arq_job_id(enqueue["job_id"]),
            )
        except Exception:  # noqa: BLE001 — the job row remains for the worker sweep
            logger.warning("failed to enqueue extraction job %s", enqueue.get("job_id"))

    after_commit(db, send)


def _scorable(email, first_name, last_name, full_name_raw, company) -> bool:
    has_name = bool((first_name and last_name) or full_name_raw)
    return bool(email) or (has_name and bool(company))


_REVIEW_POLICY_FIELDS = frozenset({"email", "last_name", "company"})


def _needs_review_no_extraction(email, last_name, company) -> bool:
    """Same missing-field policy the extraction worker applies to photo leads (M1 §15), for a
    lead with no image — manual entry or a QR scan. No AI confidence signal exists here, so the
    threshold check is a no-op (overall_confidence/threshold both 1.0 -> never trips)."""
    return bool(
        review_reasons(
            email=email,
            last_name=last_name,
            company=company,
            overall_confidence=1.0,
            threshold=1.0,
        )
    )


def _validate_image_object_key(image_object_key: str | None, user: CurrentUser) -> None:
    """A presigned key is minted server-side as '<user_id>/<uuid>.<ext>'. Reject any
    client-supplied key not namespaced to the caller so a lead can't reference (and later
    trigger the worker to read/delete) another user's uploaded image (B1)."""
    if image_object_key is None:
        return
    if image_object_key.split("/", 1)[0] != str(user.id):
        raise HTTPException(422, "image_object_key is not owned by the caller")


async def _custom_field_keys(
    db: AsyncSession,
    event_id: uuid.UUID,
    field_ids: set[uuid.UUID],
    *,
    include_deleted: bool = False,
) -> dict[uuid.UUID, str]:
    """Return {field_id: key} for custom fields of THIS event, rejecting any unknown id.
    `include_deleted` is for ingest: a lead captured offline before an admin removed a field
    still carries a value for it, and a schema edit must never turn that lead into a permanent
    sync failure. Edits (patch) accept them too when supplied explicitly, so a queued edit from a
    phone that still shows a retired question is not lost (spec FORM-2).
    Without the id check a rep could attach an arbitrary UUID + value and earn the leaderboard
    custom-field score term (§13) without answering a real qualifier — and orphan a
    lead_custom_value row. The stored key is looked up here (never taken from the client) so it
    always matches the field's real key used as the export label (B9)."""
    if not field_ids:
        return {}
    keys = {
        fid: key
        for fid, key in (
            await db.execute(
                select(EventCustomField.id, EventCustomField.key).where(
                    EventCustomField.event_id == event_id,
                    EventCustomField.id.in_(field_ids),
                    *([] if include_deleted else [EventCustomField.deleted_at.is_(None)]),
                )
            )
        ).all()
    }
    unknown = field_ids - keys.keys()
    if unknown:
        raise HTTPException(
            422, f"unknown custom field id(s) for this event: {sorted(map(str, unknown))}"
        )
    return keys


async def _lead_out(db: AsyncSession, lead: Lead) -> dict:
    return (await lead_out(db, lead)).model_dump(mode="json")


async def _get_event(db: AsyncSession, event_id: uuid.UUID) -> Event:
    event = (await db.execute(select(Event).where(Event.id == event_id))).scalar_one_or_none()
    if event is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "event not found")
    return event


async def _fold_duplicate(
    db: AsyncSession, user: CurrentUser, request_id: str, primary: Lead, body: LeadCreate
) -> dict:
    """Business dedup returned an existing primary instead of storing this capture (spec CON-4
    Duplicates): its decline lands on the primary, under the primary's refreshed lock; a grant
    never upgrades it. A primary with this capture's own client_uuid is a replay, not a
    duplicate, so nothing is folded into it.

    Raises LeadNotFound when the primary was deleted, or no longer is this capture's primary
    (its email or dedup state changed), while the fold waited for its lock."""
    if primary.client_uuid != body.client_uuid:
        submitted = body.consent
        if submitted is not None and submitted.decision == "declined":
            matched = (primary.event_id, primary.email, primary.dedup_state)
            locked = await corrections.lock_lead(db, primary.id)  # refreshes `primary`
            if (locked.event_id, locked.email, locked.dedup_state) != matched:
                raise corrections.LeadNotFound()
        result = await consent.apply_duplicate_submission(
            db,
            actor=user,
            request_id=request_id,
            primary_id=primary.id,
            decision=submitted.decision if submitted is not None else None,
            notice_id=submitted.notice_id if submitted is not None else None,
            decided_at=submitted.decided_at if submitted is not None else None,
        )
        if result is not None:
            primary = result.lead
    return await _lead_out(db, primary)


async def _refold(
    db: AsyncSession,
    event: Event,
    user: CurrentUser,
    body: LeadCreate,
    request_id: str,
    retried: bool,
) -> tuple[int, dict, dict | None]:
    """The primary a duplicate folds into was deleted while the fold waited for its lock. Run
    the capture again once, so it becomes the new primary and keeps its own decision. A second
    miss is the in-flight 409, which the phone retries with the same bytes."""
    if retried:
        raise HTTPException(status.HTTP_409_CONFLICT, "request already in flight")
    return await _create_lead_with_dedup(db, event, user, body, request_id, retried=True)


async def _create_lead_with_dedup(
    db: AsyncSession,
    event: Event,
    user: CurrentUser,
    body: LeadCreate,
    request_id: str,
    retried: bool = False,
) -> tuple[int, dict, dict | None]:
    email = str(body.email).lower() if body.email else None
    _validate_image_object_key(body.image_object_key, user)
    # De-dupe custom values by field_id (last-wins) so a repeated field_id in one request can't
    # violate UNIQUE(lead_id, event_custom_field_id) and 500 the whole capture (B4).
    deduped_values = {cv.field_id: cv for cv in body.custom_values}
    field_keys = await _custom_field_keys(db, event.id, set(deduped_values), include_deleted=True)
    missing_answers = await missing_required(
        db, event.id, values={fid: cv.value for fid, cv in deduped_values.items()}
    )

    # Transport/idempotent dedup backstop: same capture replayed.
    existing = (
        await db.execute(select(Lead).where(Lead.client_uuid == body.client_uuid))
    ).scalar_one_or_none()
    if existing is not None:
        return status.HTTP_200_OK, await _lead_out(db, existing), None

    # Business dedup: one primary lead per (event, email).
    duplicate_photo = False
    if email:
        prim = (
            await db.execute(
                select(Lead).where(
                    Lead.event_id == event.id,
                    Lead.email == email,
                    Lead.dedup_state == "primary",
                )
            )
        ).scalar_one_or_none()
        if prim is not None:
            if not body.image_object_key:
                try:
                    out = await _fold_duplicate(db, user, request_id, prim, body)
                except corrections.LeadNotFound:
                    return await _refold(db, event, user, body, request_id, retried)
                return status.HTTP_200_OK, out, None
            # A reviewed/offline photo may already have an email at ingest. Keep the capture
            # and its original, like a duplicate discovered by OCR, rather than discarding it.
            duplicate_photo = True

    # The legacy toggle (spec CON-3): the rep's word, never an attendee's notice decision. On an
    # attendee-opt-in event it is held as pending, and the event's basis does not apply.
    if event.consent_mode == "attendee_opt_in":
        consent_basis = "none"
        consent_method, consent_decision = (
            ("legacy_toggle", "pending") if body.opted_in else ("event_default", "not_asked")
        )
    elif body.opted_in:
        consent_basis, consent_method, consent_decision = "consent", "legacy_toggle", "granted"
    else:
        consent_basis = body.consent_basis or event.consent_basis
        consent_method, consent_decision = "event_default", "not_asked"

    values = {
        "event_id": event.id,
        "captured_by": user.id,
        "client_uuid": body.client_uuid,
        "email": email,
        "first_name": body.first_name,
        "last_name": body.last_name,
        "full_name_raw": body.full_name_raw,
        "company": body.company,
        "job_title": body.job_title,
        "phone_raw": body.phone_raw,
        "country": body.country,
        "linkedin_url": body.linkedin_url,
        "notes": body.notes,
        "hot_flag": body.hot_flag,
        "scorable": _scorable(
            email, body.first_name, body.last_name, body.full_name_raw, body.company
        ),
        "source_type": body.source_type,
        "badge_raw_payload": body.badge_raw_payload,
        "badge_symbology": body.badge_symbology,
        "image_object_key": body.image_object_key,
        "dedup_state": "duplicate" if duplicate_photo else "primary",
        "extraction_state": "pending" if body.image_object_key else None,
        # A photo lead's needs_review is decided by the worker once extraction finishes; a
        # manual/QR lead gets no extraction job at all, so it must be judged now or never.
        "needs_review": (
            missing_answers
            if body.image_object_key
            else missing_answers or _needs_review_no_extraction(email, body.last_name, body.company)
        ),
        "consent_basis": consent_basis,
        "consent_method": consent_method,
        "consent_decision": consent_decision,
        "notice_version": event.notice_version,
        "consent_timestamp": now() if body.opted_in else None,
        "consent_decided_by": user.id if body.opted_in else None,
        "consent_recorded_at": now() if body.opted_in else None,
        "captured_at": body.captured_at,
        "synced_at": now(),
    }
    if body.consent is not None:
        # An attendee decision sent with the capture decides, whatever the toggle says.
        values.update(
            await consent.ingest_evidence(
                db,
                actor=user,
                decision=body.consent.decision,
                origin=body.consent.origin,
                notice_id=body.consent.notice_id,
                decided_at=body.consent.decided_at,
            )
        )
    # Insert-or-skip across BOTH unique constraints (client_uuid + the email-primary partial
    # index) in a single statement. No savepoint and no in-transaction exception recovery
    # (which is fragile under asyncpg — a failed flush poisons the outer transaction).
    image = await lock_image(db, body.image_object_key) if body.image_object_key else None
    stmt = pg_insert(Lead).values(**values).on_conflict_do_nothing().returning(Lead.id)
    new_id = (await db.execute(stmt)).scalar_one_or_none()

    if new_id is None:
        # A concurrent insert won the race between our pre-check and this insert.
        winner = (
            await db.execute(select(Lead).where(Lead.client_uuid == body.client_uuid))
        ).scalar_one_or_none()
        if winner is None and email:
            winner = (
                await db.execute(
                    select(Lead).where(
                        Lead.event_id == event.id,
                        Lead.email == email,
                        Lead.dedup_state == "primary",
                    )
                )
            ).scalar_one_or_none()
        if winner is None:
            raise HTTPException(status.HTTP_409_CONFLICT, "duplicate lead")
        if body.image_object_key and winner.client_uuid != body.client_uuid:
            # A concurrent primary won. The photo still gets its own provenance-only row.
            values["dedup_state"] = "duplicate"
            new_id = (await db.execute(
                pg_insert(Lead).values(**values).on_conflict_do_nothing().returning(Lead.id)
            )).scalar_one_or_none()
            if new_id is None:
                winner = (await db.execute(
                    select(Lead).where(Lead.client_uuid == body.client_uuid)
                )).scalar_one()
        if new_id is None:
            try:
                out = await _fold_duplicate(db, user, request_id, winner, body)
            except corrections.LeadNotFound:
                return await _refold(db, event, user, body, request_id, retried)
            return status.HTTP_200_OK, out, None

    if image is not None:
        image.delete_after = None  # keep the original for as long as its lead exists

    for field_id, cv in deduped_values.items():
        db.add(
            LeadCustomValue(
                lead_id=new_id,
                event_custom_field_id=field_id,
                key=field_keys[field_id],  # server-authoritative key, not the client's (B9)
                value=cv.value,
            )
        )
    # A photo/QR capture carries an image_object_key — record a durable ExtractionJob and
    # hand the caller an enqueue descriptor (extraction runs async, decoupled from ingest).
    job = None
    if body.image_object_key:
        job = ExtractionJob(
            lead_id=new_id,
            image_object_key=body.image_object_key,
            state="queued",
        )
        db.add(job)
    await db.flush()
    if values["consent_decision"] == "declined" and email:
        # A new decline holds the rest of its same-event email group (spec CON-6).
        await consent.mark_group_reevaluate(db, event.id, email)
    enqueue = (
        {
            "job_id": job.id,
            "lead_id": new_id,
            "object_key": body.image_object_key,
        }
        if job is not None
        else None
    )
    lead = (await db.execute(select(Lead).where(Lead.id == new_id))).scalar_one()
    if not body.image_object_key:
        # A photo lead is looked up once extraction finishes. In this transaction, so the
        # stored receipt and the response already show the job (spec ENR-2).
        await enrichment_jobs.queue_auto(db, lead)
    return status.HTTP_201_CREATED, await _lead_out(db, lead), enqueue


async def ingest_lead(
    db: AsyncSession,
    event: Event,
    user: CurrentUser,
    body: LeadCreate,
    idem_key: uuid.UUID,
    request_id: str,
) -> tuple[int, dict, dict | None]:
    # A body without `consent` hashes exactly as it did before the field existed, so a capture
    # claimed by an older build and retried after the deploy still matches its receipt.
    payload = body.model_dump_json(exclude={"consent"} if body.consent is None else None)
    try:
        claimed = await idempotency.claim(db, idem_key, payload)
    except idempotency.IdempotencyConflict as exc:
        raise HTTPException(exc.status_code, exc.detail) from exc
    if claimed.is_replay:
        # Replay: the first call already created + enqueued any job; don't re-enqueue.
        return claimed.replay_status, claimed.replay_body, None

    status_code, out, enqueue = await _create_lead_with_dedup(db, event, user, body, request_id)
    await idempotency.finish(db, claimed.receipt_id, status_code, out)
    return status_code, out, enqueue


@router.post("/events/{event_id}/leads")
async def ingest(
    event_id: uuid.UUID,
    body: LeadCreate,
    request: Request,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
    request_id: str = Depends(get_request_id),
):
    if not idempotency_key:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Idempotency-Key header required")
    try:
        key = uuid.UUID(idempotency_key)
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Idempotency-Key must be a UUID") from exc
    event = await _get_event(db, event_id)
    status_code, out, enqueue = await ingest_lead(db, event, user, body, key, request_id)
    _enqueue_extraction(db, request, enqueue)
    return JSONResponse(status_code=status_code, content=out)


@router.post("/events/{event_id}/leads:batch")
async def ingest_batch(
    event_id: uuid.UUID,
    items: list[LeadCreate],
    request: Request,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
    request_id: str = Depends(get_request_id),
):
    event = await _get_event(db, event_id)
    results = []
    for item in items:
        # client_uuid is the per-item idempotency key for an offline flush (§18).
        status_code, out, enqueue = await ingest_lead(
            db, event, user, item, item.client_uuid, request_id
        )
        _enqueue_extraction(db, request, enqueue)
        results.append({"status": status_code, "lead": out})
    return {"results": results}


@router.get("/events/{event_id}/leads", response_model=LeadListResponse)
async def list_leads(
    event_id: uuid.UUID,
    needs_review: bool | None = None,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    await _get_event(db, event_id)
    # Primary leads only, like stats and export: the phone's list, its totals, and the CSV must
    # agree. A duplicate absent from this complete list is removed from the phone on the next pull.
    q = select(Lead).where(Lead.event_id == event_id, Lead.dedup_state == "primary")
    if needs_review is not None:
        q = q.where(Lead.needs_review == needs_review)
    rows = (await db.execute(q.order_by(Lead.captured_at.desc()))).scalars().all()
    return LeadListResponse(leads=await lead_outs(db, list(rows)), count=len(rows))


async def _load_lead(db: AsyncSession, lead_id: uuid.UUID, *, for_update: bool = False) -> Lead:
    q = select(Lead).where(Lead.id == lead_id)
    if for_update:
        # Edits recompute scorable/needs_review from the row, so two concurrent patches must
        # serialize or one recomputes from a stale snapshot.
        q = q.with_for_update()
    lead = (await db.execute(q)).scalar_one_or_none()
    if lead is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "lead not found")
    return lead


async def _load_lead_for_delete(db: AsyncSession, lead_id: uuid.UUID, user: CurrentUser) -> Lead:
    """Editing is open to every teammate (single-tenant, shared lead list); deleting stays with
    the capturer and admins because it is the one edit nobody else can see or undo."""
    lead = await _load_lead(db, lead_id)
    if not (lead.captured_by == user.id or user.role in ("admin", "owner")):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "only the capturing user or an org admin/owner can delete this lead",
        )
    return lead


@router.get("/leads/{lead_id}", response_model=LeadOut)
async def get_lead(
    lead_id: uuid.UUID,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    return await lead_out(db, await _load_lead(db, lead_id))


@router.get("/leads/{lead_id}/image")
async def get_lead_image(
    lead_id: uuid.UUID,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """The original, behind the same active-account checks as the shared lead record.

    No public or transferable signed read URL. Binary/no-sniff avoids serving an uploaded
    SVG/HTML as active web content; native clients decode supported image formats locally.
    """
    lead = await _load_lead(db, lead_id)
    if not lead.image_object_key:
        raise HTTPException(404, "no captured photo is attached to this lead")
    try:
        data = await asyncio.to_thread(storage.get_object, lead.image_object_key)
    except storage.ObjectTooLarge as exc:
        raise HTTPException(413, "captured photo exceeds the size limit") from exc
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code")
        if code in {"NoSuchKey", "NotFound", "404"}:
            raise HTTPException(404, "captured photo is no longer available") from exc
        raise HTTPException(503, "captured photo is temporarily unavailable") from exc
    except Exception as exc:  # noqa: BLE001 — never expose credentials/storage details
        raise HTTPException(503, "captured photo is temporarily unavailable") from exc
    return Response(data, media_type="application/octet-stream", headers={
        "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
        "Content-Disposition": 'attachment; filename="capture"',
    })


@router.get("/leads/{lead_id}/extraction", response_model=ExtractionStatusOut)
async def get_extraction_status(
    lead_id: uuid.UUID,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """Poll the lead's extraction status — the lead's own state/confidence plus the latest
    ExtractionJob's progress (clients poll this after capture until it leaves 'pending')."""
    lead = (await db.execute(select(Lead).where(Lead.id == lead_id))).scalar_one_or_none()
    if lead is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "lead not found")
    job = (
        (
            await db.execute(
                select(ExtractionJob)
                .where(ExtractionJob.lead_id == lead_id)
                .order_by(ExtractionJob.created_at.desc())
            )
        )
        .scalars()
        .first()
    )
    return ExtractionStatusOut(
        lead_id=lead_id,
        job_id=job.id if job else None,
        extraction_state=lead.extraction_state,
        needs_review=lead.needs_review,
        overall_confidence=lead.overall_confidence,
        per_field_confidence=lead.per_field_confidence,
        job_state=job.state if job else None,
        model_used=job.model_used if job else None,
        attempts=job.attempts if job else 0,
        error=job.error if job else None,
    )


@router.patch("/leads/{lead_id}", response_model=LeadOut)
async def patch_lead(
    lead_id: uuid.UUID,
    body: LeadPatch,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
    request_id: str = Depends(get_request_id),
):
    """Field-level correction (spec LEAD-1) through the operation the portal shares. An optional
    `expected_updated_at` (the `updated_at` last read) makes a stale save `409 lead_changed`
    with the current value instead of a silent overwrite; phones omit it.

    `consent` records a later decision (spec CON-4) before the field changes. After a decline,
    a grant or pending is `409 consent_declined` with the current lead, and nothing in the
    request is applied: the decline is terminal, so the phone adopts the server state."""
    data = body.model_dump(exclude_unset=True)
    custom_values = data.pop("custom_values", None)
    expected = data.pop("expected_updated_at", None)
    data.pop("consent", None)
    try:
        if body.consent is not None:
            # Check the precondition before the decision moves `updated_at`; the returned 409s
            # below commit, so they must come before any write.
            await corrections.lock_lead(db, lead_id, expected_updated_at=expected)
            expected = None
            try:
                await consent.record_decision(
                    db,
                    actor=user,
                    request_id=request_id,
                    lead_id=lead_id,
                    decision=body.consent.decision,
                    method=consent.ORIGIN_METHODS[body.consent.origin],
                    notice_id=body.consent.notice_id,
                    decided_at=body.consent.decided_at,
                )
            except consent.ConsentDeclined as exc:
                current = await lead_out(db, exc.lead)
                return JSONResponse(
                    {"detail": "consent_declined", "lead": current.model_dump(mode="json")},
                    status_code=status.HTTP_409_CONFLICT,
                )
        lead = await corrections.correct(
            db,
            actor=user,
            request_id=request_id,
            lead_id=lead_id,
            expected_updated_at=expected,
            changes=data,
            custom_values=custom_values,
        )
    except corrections.LeadNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "lead not found") from exc
    except corrections.LeadChanged as exc:
        return JSONResponse(
            {
                "detail": "lead_changed",
                "current_updated_at": corrections.iso(exc.current_updated_at),
            },
            status_code=status.HTTP_409_CONFLICT,
        )
    except corrections.EmailTaken as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    except corrections.LeadInvalid as exc:
        raise HTTPException(422, str(exc)) from exc
    return await lead_out(db, lead)


@router.delete("/leads/{lead_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_lead(
    lead_id: uuid.UUID,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
    request_id: str = Depends(get_request_id),
):
    lead = await _load_lead_for_delete(db, lead_id, user)
    try:
        await corrections.remove(db, actor=user, request_id=request_id, lead=lead)
    except corrections.LeadNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "lead not found") from exc