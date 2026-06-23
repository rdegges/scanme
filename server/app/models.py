"""SQLAlchemy 2.0 models for scanme.

The initial Alembic migration (migrations/versions/0001_initial.py) is the
authoritative schema — it owns the CHECK-enum constraints, partial-unique dedup
index, and Row-Level Security policies. These models cover ORM mapping only.
"""

import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    MetaData,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

# Enum-like value sets (enforced as VARCHAR + CHECK in the migration).
ROLES = ("owner", "admin", "member")
FIELD_TYPES = ("text", "number", "single_select", "multi_select", "boolean")
FIELD_SCOPES = ("lead", "event")
EVENT_STATUSES = ("active", "archived")
SOURCE_TYPES = ("qr", "photo", "manual")
EXTRACTION_STATES = ("pending", "done", "needs_review", "failed")
JOB_STATES = ("queued", "running", "done", "failed", "refused")
CONSENT_BASES = ("legitimate_interest", "consent", "none")
CONSENT_METHODS = ("event_default", "explicit_toggle")
DEDUP_STATES = ("primary", "duplicate")

NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


def _pk() -> Mapped[uuid.UUID]:
    return mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)


def _created() -> Mapped[datetime]:
    return mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


# --------------------------------------------------------------------------- #
# Identity & tenancy (no RLS — global / cross-tenant)
# --------------------------------------------------------------------------- #
class User(Base):
    __tablename__ = "app_user"

    id: Mapped[uuid.UUID] = _pk()
    email: Mapped[str] = mapped_column(String(320), unique=True, nullable=False)
    full_name: Mapped[str | None] = mapped_column(String(200))
    apple_sub: Mapped[str | None] = mapped_column(String(255), unique=True)
    created_at: Mapped[datetime] = _created()


class Team(Base):
    __tablename__ = "team"

    id: Mapped[uuid.UUID] = _pk()
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    slug: Mapped[str] = mapped_column(String(80), unique=True, nullable=False)
    consent_notice_version: Mapped[str] = mapped_column(String(40), default="v1", nullable=False)
    leaderboard_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    score_weights: Mapped[dict | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = _created()


class Membership(Base):
    __tablename__ = "membership"
    __table_args__ = (UniqueConstraint("user_id", "team_id", name="user_team"),)

    id: Mapped[uuid.UUID] = _pk()
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("app_user.id", ondelete="CASCADE"))
    team_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("team.id", ondelete="CASCADE"))
    role: Mapped[str] = mapped_column(String(16), default="member", nullable=False)
    created_at: Mapped[datetime] = _created()


# --------------------------------------------------------------------------- #
# Auth support (no RLS)
# --------------------------------------------------------------------------- #
class AuthRequest(Base):
    __tablename__ = "auth_request"

    id: Mapped[uuid.UUID] = _pk()
    email: Mapped[str] = mapped_column(String(320), nullable=False)
    tenant_hint: Mapped[str | None] = mapped_column(String(80))
    code_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _created()


class RefreshToken(Base):
    __tablename__ = "refresh_token"

    id: Mapped[uuid.UUID] = _pk()
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("app_user.id", ondelete="CASCADE"))
    token_hash: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    device_id: Mapped[str | None] = mapped_column(String(128))
    tenant_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    # set when this token has been rotated; the successor stays valid during the grace window
    rotated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _created()


# --------------------------------------------------------------------------- #
# Tenant-scoped (RLS-enforced via app.current_tenant)
# --------------------------------------------------------------------------- #
class Event(Base):
    __tablename__ = "event"
    __table_args__ = (UniqueConstraint("tenant_id", "join_code", name="tenant_join_code"),)

    id: Mapped[uuid.UUID] = _pk()
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("team.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    timezone: Mapped[str] = mapped_column(String(64), nullable=False)
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    location: Mapped[str | None] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(16), default="active", nullable=False)
    join_code: Mapped[str] = mapped_column(String(16), nullable=False)
    consent_basis: Mapped[str] = mapped_column(
        String(24), default="legitimate_interest", nullable=False
    )
    notice_version: Mapped[str] = mapped_column(String(40), default="v1", nullable=False)
    created_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("app_user.id"))
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class EventCustomField(Base):
    __tablename__ = "event_custom_field"
    __table_args__ = (UniqueConstraint("event_id", "key", name="event_field_key"),)

    id: Mapped[uuid.UUID] = _pk()
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("team.id", ondelete="CASCADE"))
    event_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("event.id", ondelete="CASCADE"))
    key: Mapped[str] = mapped_column(String(80), nullable=False)
    label: Mapped[str] = mapped_column(String(120), nullable=False)
    field_type: Mapped[str] = mapped_column(String(20), nullable=False)
    options: Mapped[list | None] = mapped_column(JSONB)
    required: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    scope: Mapped[str] = mapped_column(String(8), default="lead", nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _created()


class EventMembership(Base):
    __tablename__ = "event_membership"
    __table_args__ = (UniqueConstraint("event_id", "user_id", name="event_user"),)

    id: Mapped[uuid.UUID] = _pk()
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("team.id", ondelete="CASCADE"))
    event_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("event.id", ondelete="CASCADE"))
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("app_user.id", ondelete="CASCADE"))
    created_at: Mapped[datetime] = _created()


class Lead(Base):
    __tablename__ = "lead"
    __table_args__ = (UniqueConstraint("tenant_id", "client_uuid", name="tenant_client_uuid"),)

    id: Mapped[uuid.UUID] = _pk()  # == server_lead_id
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("team.id", ondelete="CASCADE"))
    event_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("event.id", ondelete="CASCADE"))
    captured_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("app_user.id"))
    client_uuid: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)

    email: Mapped[str | None] = mapped_column(String(320))
    first_name: Mapped[str | None] = mapped_column(String(120))
    last_name: Mapped[str | None] = mapped_column(String(120))
    full_name_raw: Mapped[str | None] = mapped_column(String(240))
    company: Mapped[str | None] = mapped_column(String(200))
    company_raw: Mapped[str | None] = mapped_column(String(200))
    job_title: Mapped[str | None] = mapped_column(String(200))
    job_title_raw: Mapped[str | None] = mapped_column(String(200))
    phone_e164: Mapped[str | None] = mapped_column(String(32))
    phone_raw: Mapped[str | None] = mapped_column(String(64))
    mobile_e164: Mapped[str | None] = mapped_column(String(32))
    country: Mapped[str | None] = mapped_column(String(80))
    state: Mapped[str | None] = mapped_column(String(80))
    city: Mapped[str | None] = mapped_column(String(120))
    linkedin_url: Mapped[str | None] = mapped_column(String(300))
    notes: Mapped[str | None] = mapped_column(Text)
    hot_flag: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    scorable: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    source_type: Mapped[str] = mapped_column(String(8), default="manual", nullable=False)
    badge_raw_payload: Mapped[str | None] = mapped_column(Text)
    badge_symbology: Mapped[str | None] = mapped_column(String(24))
    image_object_key: Mapped[str | None] = mapped_column(String(300))
    extraction_state: Mapped[str | None] = mapped_column(String(16))
    per_field_confidence: Mapped[dict | None] = mapped_column(JSONB)
    overall_confidence: Mapped[float | None] = mapped_column(Float)
    needs_review: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    consent_basis: Mapped[str] = mapped_column(
        String(24), default="legitimate_interest", nullable=False
    )
    consent_method: Mapped[str] = mapped_column(String(20), default="event_default", nullable=False)
    notice_version: Mapped[str | None] = mapped_column(String(40))
    consent_timestamp: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    dedup_state: Mapped[str] = mapped_column(String(12), default="primary", nullable=False)
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class LeadCustomValue(Base):
    __tablename__ = "lead_custom_value"
    __table_args__ = (UniqueConstraint("lead_id", "event_custom_field_id", name="lead_field"),)

    id: Mapped[uuid.UUID] = _pk()
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("team.id", ondelete="CASCADE"))
    lead_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("lead.id", ondelete="CASCADE"))
    event_custom_field_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    key: Mapped[str] = mapped_column(String(80), nullable=False)
    value: Mapped[dict | list | str | int | float | bool | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = _created()


class ExtractionJob(Base):
    __tablename__ = "extraction_job"

    id: Mapped[uuid.UUID] = _pk()
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("team.id", ondelete="CASCADE"))
    lead_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("lead.id", ondelete="CASCADE"))
    image_object_key: Mapped[str] = mapped_column(String(300), nullable=False)
    state: Mapped[str] = mapped_column(String(12), default="queued", nullable=False)
    model_used: Mapped[str | None] = mapped_column(String(80))
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    error: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _created()


class SyncReceipt(Base):
    """Backs transport idempotency: idempotency_keys table."""

    __tablename__ = "idempotency_key"
    __table_args__ = (UniqueConstraint("tenant_id", "key", name="tenant_key"),)

    id: Mapped[uuid.UUID] = _pk()
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("team.id", ondelete="CASCADE"))
    key: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    response_status: Mapped[int | None] = mapped_column(Integer)
    response_body: Mapped[dict | None] = mapped_column(JSONB)
    in_flight: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = _created()


# Tables that carry tenant_id and must enforce Row-Level Security.
TENANT_SCOPED_TABLES = (
    "event",
    "event_custom_field",
    "event_membership",
    "lead",
    "lead_custom_value",
    "extraction_job",
    "idempotency_key",
)
