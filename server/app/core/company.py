"""Effective company settings (spec COMP-1/COMP-2).

One company per deployment, so one row with id 1. Until an administrator saves, the effective
values come from the environment (`ORGANIZATION_NAME`, `PRIVACY_POLICY_URL`) plus fixed
defaults, reported as revision 0. The first save stores every effective value atomically and
becomes revision 1; later saves patch only the submitted fields and bump the revision. Once a
row exists, database values win: clearing an optional value stores NULL rather than quietly
falling back to the environment again.

Every reader of the company name or privacy link — `/v1/auth/config`, `/v1/me`, `/v1/company`,
and the portal templates — goes through `effective()`.
"""

import unicodedata
import uuid
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import EmailStr, TypeAdapter, ValidationError
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core import activity
from app.core.security import now
from app.models import CompanySettings

EDITABLE = (
    "display_name",
    "privacy_policy_url",
    "support_email",
    "default_timezone",
    "default_leaderboard_enabled",
)
# Shown before sign-in (the portal marks these "Public" on the Company page).
PUBLIC = ("display_name", "privacy_policy_url")
# The one checkbox; every other editable field is text. The portal derives its form from these.
BOOLEAN = ("default_leaderboard_enabled",)
_EMAIL = TypeAdapter(EmailStr)  # the same validator the sign-in and user endpoints use


@dataclass(frozen=True)
class Company:
    display_name: str
    privacy_policy_url: str | None
    support_email: str | None
    default_timezone: str
    default_leaderboard_enabled: bool
    revision: int
    updated_at: datetime | None


class CompanyChanged(Exception):
    """The caller's expected_revision is stale; carries the current one."""

    def __init__(self, current_revision: int):
        super().__init__(f"company settings changed (revision {current_revision})")
        self.current_revision = current_revision


def fallback() -> Company:
    return Company(
        display_name=settings.organization_name,
        privacy_policy_url=settings.privacy_policy_url.strip() or None,
        support_email=None,
        default_timezone="UTC",
        default_leaderboard_enabled=True,
        revision=0,
        updated_at=None,
    )


def _from_row(row: CompanySettings) -> Company:
    return Company(
        display_name=row.display_name,
        privacy_policy_url=row.privacy_policy_url,
        support_email=row.support_email,
        default_timezone=row.default_timezone,
        default_leaderboard_enabled=row.default_leaderboard_enabled,
        revision=row.revision,
        updated_at=row.updated_at,
    )


async def effective(db: AsyncSession) -> Company:
    row = (
        await db.execute(select(CompanySettings).where(CompanySettings.id == 1))
    ).scalar_one_or_none()
    return _from_row(row) if row is not None else fallback()


def _text(value, *, what: str) -> str:
    """Trim, and refuse control and invisible format characters (NUL, newlines, zero-width
    spaces): they would 500 in Postgres, render as blank, or split a public heading."""
    text = ("" if value is None else str(value)).strip()
    if any(unicodedata.category(ch) in ("Cc", "Cf") for ch in text):
        raise ValueError(f"{what} contains unsupported control characters")
    return text


def validate(changes: dict) -> dict:
    """Normalize and check submitted fields. Raises ValueError with a user-facing message.

    Keys present with value None are explicit clears (allowed for optional fields only)."""
    clean: dict = {}
    for key, value in changes.items():
        if key not in EDITABLE:
            raise ValueError(f"unknown field {key!r}")
        if key == "display_name":
            name = _text(value, what="display_name")
            if not 1 <= len(name) <= 200:
                raise ValueError("display_name must be 1-200 characters")
            clean[key] = name
        elif key == "privacy_policy_url":
            url = _text(value, what="privacy_policy_url") or None
            if url is not None:
                parts = urlsplit(url)
                if (
                    parts.scheme != "https"
                    or not parts.netloc
                    or len(url) > 2048
                    or any(ch.isspace() for ch in url)
                ):
                    raise ValueError(
                        "privacy_policy_url must be an https URL of at most 2048 characters"
                    )
            clean[key] = url
        elif key == "support_email":
            email = _text(value, what="support_email").lower() or None
            if email is not None:
                if len(email) > 320:
                    raise ValueError("support_email must be a valid email address")
                # A bare address, not a mailbox spec: pydantic would quietly extract the address
                # from "Name <addr>", which is not what an admin typed into an email field.
                if any(ch in email for ch in '<>",; '):
                    raise ValueError("support_email must be a valid email address")
                try:
                    email = _EMAIL.validate_python(email)
                except ValidationError as exc:
                    raise ValueError("support_email must be a valid email address") from exc
            clean[key] = email
        elif key == "default_timezone":
            zone = _text(value, what="default_timezone")
            # Bound the text before it reaches a filesystem lookup (the longest IANA key is 30).
            if not zone or len(zone) > 64:
                raise ValueError("default_timezone must be a valid IANA time zone")
            try:
                ZoneInfo(zone)
            except (ZoneInfoNotFoundError, ValueError, TypeError) as exc:
                raise ValueError("default_timezone must be a valid IANA time zone") from exc
            clean[key] = zone
        elif key == "default_leaderboard_enabled":
            if not isinstance(value, bool):
                raise ValueError("default_leaderboard_enabled must be true or false")
            clean[key] = value
    return clean


async def save(
    db: AsyncSession,
    *,
    actor_id: uuid.UUID,
    request_id: str,
    expected_revision: int,
    changes: dict,
) -> Company:
    """Validate, apply, and record in one place; the API and the portal both call this.

    Raises ValueError (invalid input) or CompanyChanged (stale expected_revision). Staleness
    is reported before validation, so a form that is both out of date and mistyped shows the
    conflict rather than a correction that would then overwrite a colleague; `update()`
    repeats the check under the row lock, which is the authoritative one."""
    current = await effective(db)
    if current.revision != expected_revision:
        raise CompanyChanged(current.revision)
    clean = validate(changes)
    value, changed = await update(
        db, actor_id=actor_id, expected_revision=expected_revision, changes=clean
    )
    await activity.record(
        db,
        actor_id=actor_id,
        action="company.updated",
        target_type="company",
        target_id=None,
        request_id=request_id,
        changed_fields=changed,
    )
    return value


async def update(
    db: AsyncSession, *, actor_id: uuid.UUID, expected_revision: int, changes: dict
) -> tuple[Company, list[str]]:
    """Apply validated changes under the row lock; the first save materializes the row.

    The revision is checked BEFORE anything is written: a stale expected_revision against an
    unsaved deployment must leave it unsaved (still revision 0, still following the
    environment). Two first saves race on the singleton insert: the loser's insert is a no-op,
    it then waits on the winner's row lock and sees revision 1 instead of 0, so it gets
    CompanyChanged rather than silently overwriting."""
    locked = select(CompanySettings).where(CompanySettings.id == 1).with_for_update()
    row = (await db.execute(locked)).scalar_one_or_none()
    if row is None:
        if expected_revision != 0:
            raise CompanyChanged(0)
        base = fallback()
        await db.execute(
            pg_insert(CompanySettings)
            .values(
                id=1,
                display_name=base.display_name,
                privacy_policy_url=base.privacy_policy_url,
                support_email=base.support_email,
                default_timezone=base.default_timezone,
                default_leaderboard_enabled=base.default_leaderboard_enabled,
                revision=0,
                updated_by=actor_id,
            )
            .on_conflict_do_nothing(index_elements=["id"])
        )
        row = (await db.execute(locked)).scalar_one()
    if row.revision != expected_revision:
        raise CompanyChanged(row.revision)
    changed = [key for key, value in changes.items() if getattr(row, key) != value]
    for key, value in changes.items():
        setattr(row, key, value)
    row.revision += 1
    row.updated_at = now()
    row.updated_by = actor_id
    await db.flush()
    await db.refresh(row)
    return _from_row(row), sorted(changed)
