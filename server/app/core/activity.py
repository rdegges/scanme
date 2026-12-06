"""Bounded administration activity (spec AUDIT-1).

One row per administrative mutation: who, which action, which object, when, under which
request, which field *names* changed, and relevant counts. Never the object's contents: no
attendee data, email addresses, notes, answers, tokens, or image keys. The writer enforces
that by shape rather than by reviewer vigilance — actions and target types come from fixed
sets, changed fields are bare identifiers, counts are non-negative integers, and the table
has no free-text column.

`record` adds the row to the caller's session and flushes it, so it commits with the mutation
it describes or rolls back with it, and an insert failure fails the mutation (the request
transaction in `get_db` never partially commits). This is an operator aid, not a tamper-proof
ledger; rows expire after `ADMIN_ACTIVITY_RETENTION_DAYS` via the worker.
"""

import base64
import re
import uuid
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta

from sqlalchemy import and_, delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import now
from app.models import AdminActivity

ACTIONS = frozenset(
    {
        "company.updated",
        "event.created",
        "event.updated",
        "event.duplicated",
        "event.consent_changed",
        "event.marketo_settings_changed",
        "event.marketo_checked",
        "custom_field.created",
        "custom_field.restored",
        "custom_field.updated",
        "custom_field.reordered",
        "custom_field.retired",
        "user.created",
        "user.renamed",
        "user.role_changed",
        "user.ownership_transferred",
        "user.deactivated",
        "user.reactivated",
        "lead.corrected",
        "lead.deleted",
        "lead.consent_declined",
        "marketo.retry_requested",
        "consent_notice.created",
        "consent_notice.retired",
        "export.csv_generated",
        "export.json_generated",
        "export.dashboard_csv_generated",
        "photo_cleanup.previewed",
        "photo_cleanup.confirmed",
        "photo_cleanup.completed",
    }
)
TARGET_TYPES = frozenset({"company", "event", "custom_field", "user", "lead", "consent_notice"})
# `failed`/`rejected` are reserved for durable multi-step operations (photo cleanup) whose
# failure is itself committed state; a rejected request rolls its row back with the request.
OUTCOMES = frozenset({"succeeded", "failed", "rejected"})

_IDENTIFIER = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
MAX_CHANGED_FIELDS = 64
MAX_COUNTS = 16


def _identifiers(values: Iterable[str], *, what: str, limit: int) -> list[str]:
    values = list(values)
    if any(not isinstance(v, str) for v in values):
        raise ValueError(f"{what} must be strings")
    names = sorted(set(values))
    if len(names) > limit:
        raise ValueError(f"too many {what} ({len(names)} > {limit})")
    for name in names:
        if not _IDENTIFIER.fullmatch(name):
            raise ValueError(f"{what} must be identifiers, got {name!r}")
    return names


async def record(
    db: AsyncSession,
    *,
    actor_id: uuid.UUID | None,
    action: str,
    target_type: str,
    target_id: uuid.UUID | None,
    request_id: str | None,
    changed_fields: Iterable[str] = (),
    counts: Mapping[str, int] | None = None,
    outcome: str = "succeeded",
) -> AdminActivity:
    """Add one activity row to the current transaction and flush it.

    Raises ValueError for anything outside the allowed shapes. Callers do not catch it: a
    malformed record fails the mutation instead of writing a half-record that looks sane."""
    if action not in ACTIONS:
        raise ValueError(f"unknown activity action {action!r}")
    if target_type not in TARGET_TYPES:
        raise ValueError(f"unknown activity target type {target_type!r}")
    if outcome not in OUTCOMES:
        raise ValueError(f"unknown activity outcome {outcome!r}")
    if request_id is not None and not _REQUEST_ID.fullmatch(request_id):
        raise ValueError("request_id must be a short opaque identifier")
    fields = _identifiers(changed_fields, what="changed_fields", limit=MAX_CHANGED_FIELDS)
    clean_counts: dict[str, int] = {}
    if counts:
        for key in _identifiers(counts.keys(), what="count keys", limit=MAX_COUNTS):
            value = counts[key]
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"count {key!r} must be a non-negative integer")
            clean_counts[key] = value
    row = AdminActivity(
        actor_id=actor_id,
        action=action,
        target_type=target_type,
        target_id=target_id,
        request_id=request_id,
        changed_fields=fields,
        outcome=outcome,
        counts=clean_counts,
    )
    db.add(row)
    await db.flush()
    return row


# --- paging ------------------------------------------------------------------- #


_CURSOR_CHARS = re.compile(r"[A-Za-z0-9_-]+")


def encode_cursor(row: AdminActivity) -> str:
    raw = f"{row.occurred_at.isoformat()}|{row.id}".encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[datetime, uuid.UUID]:
    """Raises ValueError for anything this module did not produce."""
    try:
        # encode_cursor emits only the URL-safe alphabet. Python 3.15 warns that a future release
        # rejects '+' and '/' here, and the decoder silently drops other characters today, so
        # refuse anything outside the alphabet before decoding.
        if not _CURSOR_CHARS.fullmatch(cursor):
            raise ValueError("cursor outside the URL-safe alphabet")
        padded = cursor + "=" * (-len(cursor) % 4)
        raw = base64.urlsafe_b64decode(padded.encode()).decode()
        stamp, _, ident = raw.partition("|")
        occurred_at = datetime.fromisoformat(stamp)
        if occurred_at.tzinfo is None:
            raise ValueError("naive cursor timestamp")
        return occurred_at, uuid.UUID(ident)
    except (ValueError, UnicodeDecodeError) as exc:  # binascii.Error is a ValueError
        raise ValueError("invalid cursor") from exc


async def list_activity(
    db: AsyncSession, *, limit: int, cursor: str | None = None
) -> tuple[list[AdminActivity], str | None]:
    """Newest first, keyed on (occurred_at, id) so equal timestamps page without gaps or repeats."""
    q = (
        select(AdminActivity)
        .order_by(AdminActivity.occurred_at.desc(), AdminActivity.id.desc())
        .limit(limit + 1)
    )
    if cursor is not None:
        occurred_at, ident = decode_cursor(cursor)
        q = q.where(
            or_(
                AdminActivity.occurred_at < occurred_at,
                and_(AdminActivity.occurred_at == occurred_at, AdminActivity.id < ident),
            )
        )
    rows = list((await db.execute(q)).scalars().all())
    next_cursor = encode_cursor(rows[limit - 1]) if len(rows) > limit else None
    return rows[:limit], next_cursor


# --- retention ---------------------------------------------------------------- #


async def expire_activity(db: AsyncSession, *, retention_days: int, batch_size: int = 200) -> int:
    """Delete one bounded batch of rows older than the retention window; returns the count.

    Only this table expires here. Image tombstones and cleanup records have their own
    correctness lifecycle and are never touched by activity retention (spec AUDIT-1)."""
    cutoff = now() - timedelta(days=retention_days)
    ids = (
        select(AdminActivity.id)
        .where(AdminActivity.occurred_at < cutoff)
        .order_by(AdminActivity.occurred_at)
        .limit(batch_size)
        .with_for_update(skip_locked=True)
    )
    result = await db.execute(delete(AdminActivity).where(AdminActivity.id.in_(ids)))
    return result.rowcount
