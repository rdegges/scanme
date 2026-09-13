"""Required event questions flag incomplete captures without rejecting offline ingest."""

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import EventCustomField, LeadCustomValue


def answered(value: object) -> bool:
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, dict)):
        return bool(value)
    # False and zero are real answers, not missing values.
    return value is not None


async def missing_required(
    db: AsyncSession, event_id: uuid.UUID, *,
    values: dict[uuid.UUID, object] | None = None, lead_id: uuid.UUID | None = None,
) -> bool:
    required = list((await db.scalars(select(EventCustomField.id).where(
        EventCustomField.event_id == event_id,
        EventCustomField.deleted_at.is_(None),
        EventCustomField.scope == "lead",
        EventCustomField.required.is_(True),
    ))).all())
    if not required:
        return False
    if values is None:
        values = dict((await db.execute(select(
            LeadCustomValue.event_custom_field_id, LeadCustomValue.value,
        ).where(LeadCustomValue.lead_id == lead_id))).all())
    return any(not answered(values.get(field_id)) for field_id in required)
