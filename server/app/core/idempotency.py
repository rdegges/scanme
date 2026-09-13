"""Transport idempotency for one-shot creates, backed by the `idempotency_key` table.

A client (or a portal form) sends a UUID `Idempotency-Key`; the first request with that key
does the work and stores the response, a retry with the same key and body gets the stored
response back, a retry with a different body is refused, and a concurrent duplicate while
the first is still running is told to wait. Lead ingest inlines the same pattern; this is
the reusable form for administrative creates such as event duplication.
"""

import hashlib
import uuid
from dataclasses import dataclass

from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import SyncReceipt


class IdempotencyConflict(Exception):
    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


@dataclass
class Claim:
    receipt_id: uuid.UUID | None  # None when this is a replay
    replay_status: int | None = None
    replay_body: dict | None = None

    @property
    def is_replay(self) -> bool:
        return self.receipt_id is None


def request_hash(payload: str) -> str:
    return hashlib.sha256(payload.encode()).hexdigest()


async def claim(db: AsyncSession, key: uuid.UUID, payload: str) -> Claim:
    digest = request_hash(payload)
    receipt_id = (
        await db.execute(
            pg_insert(SyncReceipt)
            .values(key=key, request_hash=digest, in_flight=True)
            .on_conflict_do_nothing(index_elements=["key"])
            .returning(SyncReceipt.id)
        )
    ).scalar_one_or_none()
    if receipt_id is not None:
        return Claim(receipt_id=receipt_id)
    existing = (await db.execute(select(SyncReceipt).where(SyncReceipt.key == key))).scalar_one()
    if existing.request_hash != digest:
        raise IdempotencyConflict(422, "idempotency key reused with a different body")
    if existing.in_flight:
        raise IdempotencyConflict(409, "request already in flight")
    return Claim(
        receipt_id=None, replay_status=existing.response_status, replay_body=existing.response_body
    )


async def release(db: AsyncSession, receipt_id: uuid.UUID) -> None:
    """Forget a claim whose request was refused without a rollback (a returned 409): the caller
    may retry with the same key, and a corrected body under that key is not a mismatch."""
    await db.execute(delete(SyncReceipt).where(SyncReceipt.id == receipt_id))


async def finish(db: AsyncSession, receipt_id: uuid.UUID, status_code: int, body: dict) -> None:
    await db.execute(
        update(SyncReceipt)
        .where(SyncReceipt.id == receipt_id)
        .values(in_flight=False, response_status=status_code, response_body=body)
    )
