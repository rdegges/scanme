"""Build the API view of a lead: the row plus its custom values, the names of the reps who
captured and last edited it, its consent warnings, its Marketo pipeline status, and its email
lookup. One batched query per relation, so a list of N leads costs a fixed number of queries,
not N+1. Id sets are bound as one Postgres array (`= ANY(...)`), not one parameter per id, so a
large event cannot hit asyncpg's 32767-parameter limit."""

from __future__ import annotations

import uuid
from collections.abc import Iterable

from sqlalchemy import any_, literal, select
from sqlalchemy.dialects.postgresql import ARRAY, UUID
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.users import display_name
from app.models import Lead, LeadCustomValue, User
from app.schemas import LeadCustomValueOut, LeadOut, LeadWarning


def _uuid_array(ids: Iterable[uuid.UUID]):
    return literal(list(ids), type_=ARRAY(UUID(as_uuid=True)))


async def custom_values_by_lead(
    db: AsyncSession, lead_ids: Iterable[uuid.UUID]
) -> dict[uuid.UUID, list[LeadCustomValue]]:
    ids = list(lead_ids)
    if not ids:
        return {}
    rows = (
        await db.execute(
            select(LeadCustomValue)
            .where(LeadCustomValue.lead_id == any_(_uuid_array(ids)))
            .order_by(LeadCustomValue.key)
        )
    ).scalars()
    out: dict[uuid.UUID, list[LeadCustomValue]] = {}
    for cv in rows:
        out.setdefault(cv.lead_id, []).append(cv)
    return out


async def user_names(
    db: AsyncSession, user_ids: Iterable[uuid.UUID | None]
) -> dict[uuid.UUID, str]:
    ids = {u for u in user_ids if u is not None}
    if not ids:
        return {}
    q = select(User.id, User.full_name, User.email).where(User.id == any_(_uuid_array(ids)))
    rows = (await db.execute(q)).all()
    return {uid: display_name(full_name, email) for uid, full_name, email in rows}


def _pipeline_fields(pipeline) -> dict:
    if pipeline is None:
        return {}
    return {
        "marketo_state": pipeline.state,
        "marketo_hold_reason": pipeline.hold_reason,
        "marketo_last_attempt_at": pipeline.last_attempt_at,
        "pipeline_updated_at": pipeline.updated_at,
    }


async def lead_outs(db: AsyncSession, leads: list[Lead]) -> list[LeadOut]:
    # Imported here: app.core.consent imports app.core.leads, which imports this module,
    # app.core.marketo_sync imports this module, and app.core.enrichment_jobs imports both.
    from app.core import consent
    from app.core.enrichment_jobs import lead_enrichments
    from app.core.marketo_sync import lead_pipelines

    custom = await custom_values_by_lead(db, (lead.id for lead in leads))
    names = await user_names(db, [u for lead in leads for u in (lead.captured_by, lead.updated_by)])
    warnings = await consent.lead_warnings(db, leads)
    pipelines = await lead_pipelines(db, [lead.id for lead in leads])
    enrichments = await lead_enrichments(db, leads)
    return [
        LeadOut.model_validate(lead).model_copy(
            update={
                "captured_by_name": names.get(lead.captured_by),
                "updated_by_name": names.get(lead.updated_by) if lead.updated_by else None,
                "custom_values": [
                    LeadCustomValueOut(
                        field_id=cv.event_custom_field_id, key=cv.key, value=cv.value
                    )
                    for cv in custom.get(lead.id, [])
                ],
                "consent_decision": consent.effective(
                    lead.consent_method, lead.consent_decision
                )[1],
                "consent_decided_at": lead.consent_timestamp,
                **_pipeline_fields(pipelines.get(lead.id)),
                "enrichment": enrichments.get(lead.id),
                # Consent warnings first, then the Marketo ones: one list, one shape.
                "warnings": [
                    LeadWarning(code=code, as_of=as_of)
                    for code, as_of in [
                        *warnings[lead.id],
                        *(pipelines[lead.id].warnings if lead.id in pipelines else ()),
                    ]
                ],
            }
        )
        for lead in leads
    ]


async def lead_out(db: AsyncSession, lead: Lead) -> LeadOut:
    return (await lead_outs(db, [lead]))[0]
