import hashlib
import uuid

from fastapi import APIRouter, Depends, Header, HTTPException, status
from fastapi.responses import JSONResponse
from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import now
from app.deps import CurrentUser, get_tenant_db, require_tenant
from app.models import Event, Lead, LeadCustomValue, SyncReceipt
from app.schemas import LeadCreate, LeadListResponse, LeadOut, LeadPatch

router = APIRouter(tags=["leads"])


def _scorable(email, first_name, last_name, full_name_raw, company) -> bool:
    has_name = bool((first_name and last_name) or full_name_raw)
    return bool(email) or (has_name and bool(company))


def _lead_out(lead: Lead) -> dict:
    return LeadOut.model_validate(lead).model_dump(mode="json")


async def _get_event(db: AsyncSession, event_id: uuid.UUID) -> Event:
    event = (await db.execute(select(Event).where(Event.id == event_id))).scalar_one_or_none()
    if event is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "event not found")
    return event


async def _create_lead_with_dedup(
    db: AsyncSession, event: Event, user: CurrentUser, body: LeadCreate
) -> tuple[int, dict]:
    email = str(body.email).lower() if body.email else None

    # An object_key must have been minted for this tenant (presign namespaces by tenant),
    # so a client can't attach a guessed/leaked key pointing at another tenant's object.
    if body.image_object_key and not body.image_object_key.startswith(f"{event.tenant_id}/"):
        raise HTTPException(422, "image_object_key does not belong to this tenant")

    # Transport/idempotent dedup backstop: same capture replayed.
    existing = (
        await db.execute(select(Lead).where(Lead.client_uuid == body.client_uuid))
    ).scalar_one_or_none()
    if existing is not None:
        return status.HTTP_200_OK, _lead_out(existing)

    # Business dedup: one primary lead per (tenant, event, email).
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
            return status.HTTP_200_OK, _lead_out(prim)

    if body.opted_in:
        consent_basis, consent_method = "consent", "explicit_toggle"
    else:
        consent_basis, consent_method = (body.consent_basis or event.consent_basis), "event_default"

    values = {
        "tenant_id": event.tenant_id,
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
        "extraction_state": "pending" if body.image_object_key else None,
        "consent_basis": consent_basis,
        "consent_method": consent_method,
        "notice_version": event.notice_version,
        "consent_timestamp": now() if body.opted_in else None,
        "captured_at": body.captured_at,
        "synced_at": now(),
    }
    # Insert-or-skip across BOTH unique constraints (per-tenant client_uuid + the email-primary
    # partial index) in a single statement. No savepoint and no in-transaction exception
    # recovery (which is fragile under asyncpg — a failed flush poisons the outer transaction).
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
        return status.HTTP_200_OK, _lead_out(winner)

    for cv in body.custom_values:
        db.add(
            LeadCustomValue(
                tenant_id=event.tenant_id,
                lead_id=new_id,
                event_custom_field_id=cv.field_id,
                key=cv.key,
                value=cv.value,
            )
        )
    await db.flush()
    lead = (await db.execute(select(Lead).where(Lead.id == new_id))).scalar_one()
    return status.HTTP_201_CREATED, _lead_out(lead)


async def ingest_lead(
    db: AsyncSession, event: Event, user: CurrentUser, body: LeadCreate, idem_key: uuid.UUID
) -> tuple[int, dict]:
    req_hash = hashlib.sha256(body.model_dump_json().encode()).hexdigest()
    ins = (
        pg_insert(SyncReceipt)
        .values(tenant_id=event.tenant_id, key=idem_key, request_hash=req_hash, in_flight=True)
        .on_conflict_do_nothing(index_elements=["tenant_id", "key"])
        .returning(SyncReceipt.id)
    )
    receipt_id = (await db.execute(ins)).scalar_one_or_none()

    if receipt_id is None:
        existing = (
            await db.execute(
                select(SyncReceipt).where(
                    SyncReceipt.tenant_id == event.tenant_id, SyncReceipt.key == idem_key
                )
            )
        ).scalar_one()
        if existing.request_hash != req_hash:
            raise HTTPException(422, "idempotency key reused with a different body")
        if existing.in_flight:
            raise HTTPException(status.HTTP_409_CONFLICT, "request already in flight")
        return existing.response_status, existing.response_body

    status_code, out = await _create_lead_with_dedup(db, event, user, body)
    await db.execute(
        update(SyncReceipt)
        .where(SyncReceipt.id == receipt_id)
        .values(in_flight=False, response_status=status_code, response_body=out)
    )
    return status_code, out


@router.post("/events/{event_id}/leads")
async def ingest(
    event_id: uuid.UUID,
    body: LeadCreate,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user: CurrentUser = Depends(require_tenant),
    db: AsyncSession = Depends(get_tenant_db),
):
    if not idempotency_key:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Idempotency-Key header required")
    try:
        key = uuid.UUID(idempotency_key)
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Idempotency-Key must be a UUID") from exc
    event = await _get_event(db, event_id)
    status_code, out = await ingest_lead(db, event, user, body, key)
    return JSONResponse(status_code=status_code, content=out)


@router.post("/events/{event_id}/leads:batch")
async def ingest_batch(
    event_id: uuid.UUID,
    items: list[LeadCreate],
    user: CurrentUser = Depends(require_tenant),
    db: AsyncSession = Depends(get_tenant_db),
):
    event = await _get_event(db, event_id)
    results = []
    for item in items:
        # client_uuid is the per-item idempotency key for an offline flush (§18).
        status_code, out = await ingest_lead(db, event, user, item, item.client_uuid)
        results.append({"status": status_code, "lead": out})
    return {"results": results}


@router.get("/events/{event_id}/leads", response_model=LeadListResponse)
async def list_leads(
    event_id: uuid.UUID,
    needs_review: bool | None = None,
    user: CurrentUser = Depends(require_tenant),
    db: AsyncSession = Depends(get_tenant_db),
):
    await _get_event(db, event_id)
    q = select(Lead).where(Lead.event_id == event_id)
    if needs_review is not None:
        q = q.where(Lead.needs_review == needs_review)
    rows = (await db.execute(q.order_by(Lead.captured_at.desc()))).scalars().all()
    return LeadListResponse(leads=[LeadOut.model_validate(r) for r in rows], count=len(rows))


async def _load_lead_for_write(db: AsyncSession, lead_id: uuid.UUID, user: CurrentUser) -> Lead:
    lead = (await db.execute(select(Lead).where(Lead.id == lead_id))).scalar_one_or_none()
    if lead is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "lead not found")
    if not (lead.captured_by == user.id or user.role in ("admin", "owner")):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "only the capturing user or an org admin/owner can modify this lead",
        )
    return lead


@router.get("/leads/{lead_id}", response_model=LeadOut)
async def get_lead(
    lead_id: uuid.UUID,
    user: CurrentUser = Depends(require_tenant),
    db: AsyncSession = Depends(get_tenant_db),
):
    lead = (await db.execute(select(Lead).where(Lead.id == lead_id))).scalar_one_or_none()
    if lead is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "lead not found")
    return LeadOut.model_validate(lead)


@router.patch("/leads/{lead_id}", response_model=LeadOut)
async def patch_lead(
    lead_id: uuid.UUID,
    body: LeadPatch,
    user: CurrentUser = Depends(require_tenant),
    db: AsyncSession = Depends(get_tenant_db),
):
    lead = await _load_lead_for_write(db, lead_id, user)
    data = body.model_dump(exclude_unset=True)
    custom_values = data.pop("custom_values", None)
    if data.get("email"):
        data["email"] = str(data["email"]).lower()
    for field, value in data.items():
        setattr(lead, field, value)
    lead.scorable = _scorable(
        lead.email, lead.first_name, lead.last_name, lead.full_name_raw, lead.company
    )
    if custom_values is not None:
        await db.execute(delete(LeadCustomValue).where(LeadCustomValue.lead_id == lead.id))
        for cv in custom_values:
            db.add(
                LeadCustomValue(
                    tenant_id=lead.tenant_id,
                    lead_id=lead.id,
                    event_custom_field_id=cv["field_id"],
                    key=cv["key"],
                    value=cv["value"],
                )
            )
    await db.flush()
    await db.refresh(lead)
    return LeadOut.model_validate(lead)


@router.delete("/leads/{lead_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_lead(
    lead_id: uuid.UUID,
    user: CurrentUser = Depends(require_tenant),
    db: AsyncSession = Depends(get_tenant_db),
):
    lead = await _load_lead_for_write(db, lead_id, user)
    await db.delete(lead)
