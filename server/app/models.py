"""SQLAlchemy 2.0 models for scanme (single-tenant: one deployment = one company).

The initial Alembic migration (migrations/versions/0001_initial.py) is the
authoritative schema — it owns the CHECK-enum constraints and the partial-unique
dedup index. These models cover ORM mapping only.
"""

import uuid
from datetime import date, datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    MetaData,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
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
# What this code writes. The CHECK (migration 0019) also still accepts the pre-0019
# `explicit_toggle` until a later revision drops it; core.consent reads it as legacy_toggle.
CONSENT_METHODS = (
    "event_default",
    "legacy_toggle",
    "attendee_screen",
    "attendee_screen_later",
    "duplicate_capture_declined",
    "admin_declined",
)
CONSENT_DECISIONS = ("not_asked", "pending", "granted", "declined")
CONSENT_MODES = ("event_default", "attendee_opt_in")
DEDUP_STATES = ("primary", "duplicate")
MARKETO_SYNC_STATES = ("held", "queued", "running", "synced", "failed", "dry_run")
ENRICHMENT_STATES = ("queued", "running", "done", "no_change", "not_found", "failed", "skipped")
ENRICHMENT_DECISIONS = ("agreed", "single", "conflict", "none")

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
# Identity (single-tenant: one deployment = one company; no teams/tenancy)
# --------------------------------------------------------------------------- #
class User(Base):
    __tablename__ = "app_user"

    id: Mapped[uuid.UUID] = _pk()
    email: Mapped[str] = mapped_column(String(320), unique=True, nullable=False)
    full_name: Mapped[str | None] = mapped_column(String(200))
    # "<issuer>#<sub>" from the OIDC identity provider (a sub is unique only within its
    # issuer); the email is the fallback link.
    oidc_sub: Mapped[str | None] = mapped_column(String(512), unique=True)
    # Role lives on the user; the first user to authenticate becomes 'owner', the rest 'member'.
    role: Mapped[str] = mapped_column(String(16), default="member", nullable=False)
    # Set when an admin deactivates the account (offboarding). Every request re-reads it.
    disabled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Bumped by deactivation and account-wide logout; access tokens carry the value they were
    # minted with and are refused when it no longer matches (a legacy token means 0).
    auth_generation: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = _created()


# --------------------------------------------------------------------------- #
# Auth support
# --------------------------------------------------------------------------- #
class AuthRequest(Base):
    __tablename__ = "auth_request"

    id: Mapped[uuid.UUID] = _pk()
    email: Mapped[str] = mapped_column(String(320), nullable=False)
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
    # set when this token has been rotated; the successor stays valid during the grace window
    rotated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _created()


class WebSession(Base):
    __tablename__ = "web_session"

    id: Mapped[uuid.UUID] = _pk()
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("app_user.id", ondelete="CASCADE"))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    created_at: Mapped[datetime] = _created()
    idle_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    absolute_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Lead search terms per event, held here so attendee names never ride in URLs or logs.
    filters: Mapped[dict] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )


class WebAuthTransaction(Base):
    __tablename__ = "web_auth_transaction"

    id: Mapped[uuid.UUID] = _pk()
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    purpose: Mapped[str] = mapped_column(String(16), nullable=False)
    # Authenticated encryption protects the short-lived PKCE verifier at rest.
    # Provider tokens are never persisted, even in this encrypted payload.
    encrypted_payload: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = _created()
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class AdminActivity(Base):
    """Who did what to which object, never the object's contents (spec AUDIT-1)."""

    __tablename__ = "admin_activity"

    id: Mapped[uuid.UUID] = _pk()
    # clock_timestamp(), not now(): several rows from one request must order as recorded, and a
    # slow mutation should be stamped when it took effect rather than when its transaction began.
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.clock_timestamp(), nullable=False
    )
    actor_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("app_user.id", ondelete="SET NULL")
    )
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    target_type: Mapped[str] = mapped_column(String(32), nullable=False)
    target_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    request_id: Mapped[str | None] = mapped_column(String(64))
    changed_fields: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    outcome: Mapped[str] = mapped_column(String(16), nullable=False, default="succeeded")
    counts: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)


class CompanySettings(Base):
    """The one company's editable details; id is always 1 (spec COMP-2)."""

    __tablename__ = "company_settings"

    # SMALLINT with CHECK (id = 1), as migration 0013 creates it.
    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True, default=1)
    display_name: Mapped[str] = mapped_column(String(200), nullable=False)
    privacy_policy_url: Mapped[str | None] = mapped_column(String(2048))
    support_email: Mapped[str | None] = mapped_column(String(320))
    default_timezone: Mapped[str] = mapped_column(String(64), nullable=False)
    default_leaderboard_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    updated_at: Mapped[datetime] = _created()
    updated_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("app_user.id", ondelete="SET NULL")
    )


# --------------------------------------------------------------------------- #
# Domain (global to the deployment — one company)
# --------------------------------------------------------------------------- #
class Event(Base):
    __tablename__ = "event"

    id: Mapped[uuid.UUID] = _pk()
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    timezone: Mapped[str] = mapped_column(String(64), nullable=False)
    # Calendar dates, not instants. The historical API/column names are retained.
    starts_at: Mapped[date] = mapped_column(Date, nullable=False)
    ends_at: Mapped[date | None] = mapped_column(Date)
    location: Mapped[str | None] = mapped_column(String(200))
    description: Mapped[str | None] = mapped_column(Text)
    campaign_name: Mapped[str | None] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(16), default="active", nullable=False)
    consent_basis: Mapped[str] = mapped_column(
        String(24), default="legitimate_interest", nullable=False
    )
    notice_version: Mapped[str] = mapped_column(String(40), default="v1", nullable=False)
    # attendee_opt_in: the attendee decides on a regional notice and consent_basis is ignored
    # (spec CON-2). Changing it never rewrites leads.
    consent_mode: Mapped[str] = mapped_column(
        String(20), default="event_default", server_default="event_default", nullable=False
    )
    # The competitive view is per-event toggleable (BUILD_PLAN §6.7); stats are always on.
    leaderboard_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    # Bumped by every metadata or question change (spec EVT-3); portal saves send the value
    # they were built from and get a 409 instead of overwriting a colleague's change.
    configuration_revision: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    # Marketo push (spec MKT-5). Enabling needs a stored Check: a CHECK constraint refuses
    # marketo_enabled without the program, status, check time, and check digest.
    marketo_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    # One program, one event: a partial unique index (uq_event_marketo_program_id, migration
    # 0028) covers every event that has one, archived ones included.
    marketo_program_id: Mapped[int | None] = mapped_column(Integer)
    marketo_member_status: Mapped[str | None] = mapped_column(String(80))
    # A hot lead's member status; NULL: hot leads get `marketo_member_status` too.
    marketo_hot_member_status: Mapped[str | None] = mapped_column(String(80))
    marketo_dry_run: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    marketo_config_generation: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    marketo_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    marketo_check_digest: Mapped[str | None] = mapped_column(String(64))
    # The program as the last passing Check saw it; a new program id clears these. The SFDC
    # pair is NULL when Marketo had no campaign linked to the program.
    marketo_program_name: Mapped[str | None] = mapped_column(Text)
    marketo_program_type: Mapped[str | None] = mapped_column(Text)
    marketo_program_channel: Mapped[str | None] = mapped_column(Text)
    marketo_program_url: Mapped[str | None] = mapped_column(Text)
    marketo_sfdc_campaign_id: Mapped[str | None] = mapped_column(Text)
    marketo_sfdc_campaign_name: Mapped[str | None] = mapped_column(Text)
    # When Marketo refused the program or the member status in a push (a config error): the
    # event's rows hold `marketo_config` until a passing Check clears it.
    marketo_config_failed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Look up a missing work email for this event's new leads (spec ENR-2). Off by default:
    # each lookup sends the attendee's name and company to the enrichment providers.
    auto_enrich: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    created_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("app_user.id"))
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class EventCustomField(Base):
    __tablename__ = "event_custom_field"
    __table_args__ = (UniqueConstraint("event_id", "key", name="event_field_key"),)

    id: Mapped[uuid.UUID] = _pk()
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


class Lead(Base):
    __tablename__ = "lead"
    __table_args__ = (UniqueConstraint("client_uuid", name="lead_client_uuid"),)

    id: Mapped[uuid.UUID] = _pk()  # == server_lead_id
    event_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("event.id", ondelete="CASCADE"))
    captured_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("app_user.id"))
    # Last rep to edit the lead (any teammate may); None until the first edit.
    updated_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("app_user.id"))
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

    @property
    def has_capture_image(self) -> bool:
        return self.image_object_key is not None

    extraction_state: Mapped[str | None] = mapped_column(String(16))
    per_field_confidence: Mapped[dict | None] = mapped_column(JSONB)
    overall_confidence: Mapped[float | None] = mapped_column(Float)
    needs_review: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    edited_fields: Mapped[list[str]] = mapped_column(JSONB, default=list, nullable=False)

    consent_basis: Mapped[str] = mapped_column(
        String(24), default="legitimate_interest", nullable=False
    )
    consent_method: Mapped[str] = mapped_column(String(32), default="event_default", nullable=False)
    notice_version: Mapped[str | None] = mapped_column(String(40))
    # Device decision time; consent_recorded_at is the server's (spec CON-3).
    consent_timestamp: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    consent_decision: Mapped[str] = mapped_column(
        String(12), default="not_asked", server_default="not_asked", nullable=False
    )
    consent_notice_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("consent_notice.id"))
    consent_decided_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("app_user.id"))
    consent_recorded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    dedup_state: Mapped[str] = mapped_column(String(12), default="primary", nullable=False)
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class ConsentNotice(Base):
    """One version of a regional attendee notice (spec CON-1). Immutable except retired_at; a
    database trigger refuses any other update and every delete, because leads and exports
    resolve the notice they name forever."""

    __tablename__ = "consent_notice"
    __table_args__ = (
        UniqueConstraint("region_key", "version", name="consent_notice_region_version"),
    )

    id: Mapped[uuid.UUID] = _pk()
    region_key: Mapped[str] = mapped_column(String(24), nullable=False)
    title: Mapped[str] = mapped_column(String(120), nullable=False)
    body: Mapped[str] = mapped_column(String(4000), nullable=False)
    agree_label: Mapped[str] = mapped_column(String(200), nullable=False)
    # The resolved URL, stored so a later company-settings edit cannot change what was shown.
    privacy_url: Mapped[str] = mapped_column(String(2048), nullable=False)
    version: Mapped[str] = mapped_column(String(40), nullable=False)
    privacy_notice_version: Mapped[str] = mapped_column(String(40), nullable=False)
    created_at: Mapped[datetime] = _created()
    created_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("app_user.id"), nullable=False)
    retired_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class EventConsentNotice(Base):
    __tablename__ = "event_consent_notice"
    __table_args__ = (
        UniqueConstraint("event_id", "sort_order", name="event_consent_notice_order"),
    )

    event_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("event.id", ondelete="CASCADE"), primary_key=True
    )
    notice_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("consent_notice.id"), primary_key=True
    )
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False)


class LeadCustomValue(Base):
    __tablename__ = "lead_custom_value"
    __table_args__ = (UniqueConstraint("lead_id", "event_custom_field_id", name="lead_field"),)

    id: Mapped[uuid.UUID] = _pk()
    lead_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("lead.id", ondelete="CASCADE"))
    event_custom_field_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    key: Mapped[str] = mapped_column(String(80), nullable=False)
    value: Mapped[dict | list | str | int | float | bool | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = _created()


class ExtractionJob(Base):
    __tablename__ = "extraction_job"

    id: Mapped[uuid.UUID] = _pk()
    lead_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("lead.id", ondelete="CASCADE"))
    image_object_key: Mapped[str] = mapped_column(String(300), nullable=False)
    state: Mapped[str] = mapped_column(String(12), default="queued", nullable=False)
    model_used: Mapped[str | None] = mapped_column(String(80))
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    error: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _created()


class CaptureImage(Base):
    """Durable photo lifecycle. Unattached uploads expire; attached photos live with leads.

    Deleted markers prevent a delayed ingest from adopting a photo already cleaned up.
    They contain only an opaque storage key, never the image bytes or a public URL.
    """

    __tablename__ = "capture_image"
    object_key: Mapped[str] = mapped_column(String(300), primary_key=True)
    created_at: Mapped[datetime] = _created()
    upload_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    delete_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    deletion_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Measured against storage by the worker (spec STORE-1). NULL size means unmeasured, never
    # zero; a failed measurement keeps the last size and records a sanitized reason.
    byte_size: Mapped[int | None] = mapped_column(BigInteger)
    size_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(String(200))
    error_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # The cleanup that detached this object (spec STORE-2). Set, it fences the key: no attachment
    # and no extraction may use it again, whatever arrives late.
    cleanup_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("photo_cleanup.id", ondelete="SET NULL"), index=True
    )
    detached_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PhotoCleanup(Base):
    """One previewed (and maybe confirmed) removal of an archived event's server originals.

    Holds a server cutoff, the event revision, and a digest of the exact eligible object set:
    enough to refuse a confirmation when anything moved, and nothing about attendees."""

    __tablename__ = "photo_cleanup"

    id: Mapped[uuid.UUID] = _pk()
    event_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("event.id", ondelete="CASCADE"))
    requested_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("app_user.id"))
    confirmed_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("app_user.id"))
    created_at: Mapped[datetime] = _created()
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cutoff: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    event_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    digest: Mapped[str] = mapped_column(String(64), nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    eligible_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    eligible_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    unknown_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    skipped: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    detached_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    deleted_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    pending_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error: Mapped[str | None] = mapped_column(String(200))
    error_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class MarketoConnection(Base):
    """A Marketo instance and API user scanme has pushed under (spec MKT-3). `retired_at` is
    when it stopped being the configured one; every remote fact names its connection."""

    __tablename__ = "marketo_connection"

    id: Mapped[uuid.UUID] = _pk()
    connection_fp: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    retired_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class MarketoPerson(Base):
    """One Marketo person under one connection: the id binding and the creation lease only.
    No suppression flags: suppression is checked live before every push (spec MKT-3)."""

    __tablename__ = "marketo_person"
    __table_args__ = (
        UniqueConstraint("connection_id", "email_lower", name="marketo_person_connection_email"),
    )

    id: Mapped[uuid.UUID] = _pk()
    connection_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("marketo_connection.id"), nullable=False
    )
    email_lower: Mapped[str] = mapped_column(String(320), nullable=False)  # as last sent
    marketo_lead_id: Mapped[int | None] = mapped_column(Integer)
    lease_token: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = _created()


class MarketoSync(Base):
    """One primary lead's push to Marketo (spec MKT-4). Eligibility (state/hold_reason), the
    payload version (digests), the target generation, the mode, and the phase are separate
    facts. `snapshot_lead_updated_at` is the lead version the row was last evaluated or
    claimed from. `updated_at` moves only when the state or hold changes. `retries` counts the
    Marketo-side transient errors in a row; `queued_at` is when the row last started to wait
    in `queued` again (NULL: it waits since `created_at`)."""

    __tablename__ = "marketo_sync"

    lead_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("lead.id", ondelete="CASCADE"), primary_key=True
    )
    event_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("event.id", ondelete="CASCADE"), nullable=False
    )
    person_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("marketo_person.id"))
    connection_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("marketo_connection.id"), nullable=False
    )
    state: Mapped[str] = mapped_column(String(12), nullable=False)
    hold_reason: Mapped[str | None] = mapped_column(String(32))
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    retries: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    claim_token: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    claim_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    queued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reevaluate_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    phase: Mapped[str | None] = mapped_column(String(12))  # None | upserted | complete
    snapshot_lead_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    snapshot_payload_digest: Mapped[str | None] = mapped_column(String(64))
    sent_lead_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sent_payload_digest: Mapped[str | None] = mapped_column(String(64))
    upsert_outcome: Mapped[str | None] = mapped_column(String(16))
    upsert_code: Mapped[int | None] = mapped_column(Integer)
    membership_outcome: Mapped[str | None] = mapped_column(String(20))
    membership_code: Mapped[int | None] = mapped_column(Integer)
    # The program and member status of the last membership call on this connection (written
    # only by a live send); NULL: no call on record, so the next run makes one.
    sent_program_id: Mapped[int | None] = mapped_column(Integer)
    sent_member_status: Mapped[str | None] = mapped_column(String(80))
    # The hot status Marketo applied in `sent_program_id`: the row never goes below it.
    kept_member_status: Mapped[str | None] = mapped_column(String(80))
    target_generation: Mapped[int | None] = mapped_column(Integer)
    sent_mode: Mapped[str | None] = mapped_column(String(8))
    last_error: Mapped[str | None] = mapped_column(String(200))
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = _created()


class MarketoCallUsage(Base):
    """Marketo requests reserved on one budget day (UTC-06:00); kept only while
    MARKETO_DAILY_CALL_BUDGET is set (app.core.marketo_budget)."""

    __tablename__ = "marketo_call_usage"

    day: Mapped[date] = mapped_column(Date, primary_key=True)
    used: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class MarketoProgram(Base):
    """A cached Marketo program (app.core.marketo_assets): metadata only, no personal data.
    `updated_at` is Marketo's; `fetched_at` is when scanme last read the program; `listed_at` is
    when a refresh last kept it from Browse (NULL for a program only a Check stored). Browse
    sends no sfdc fields, so only a Check writes them."""

    __tablename__ = "marketo_program"

    connection_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("marketo_connection.id", ondelete="CASCADE"), primary_key=True
    )
    program_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    type: Mapped[str] = mapped_column(Text, nullable=False)
    channel: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str | None] = mapped_column(Text)
    folder_id: Mapped[int] = mapped_column(Integer, nullable=False)
    folder_path: Mapped[str | None] = mapped_column(Text)
    url: Mapped[str | None] = mapped_column(Text)
    sfdc_id: Mapped[str | None] = mapped_column(Text)
    sfdc_name: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    listed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class MarketoChannel(Base):
    """A cached channel: its statuses as [{name, step, success, hidden}], in Marketo's order."""

    __tablename__ = "marketo_channel"

    connection_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("marketo_connection.id", ondelete="CASCADE"), primary_key=True
    )
    name: Mapped[str] = mapped_column(Text, primary_key=True)
    statuses: Mapped[list] = mapped_column(JSONB, nullable=False)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class MarketoProgramRefresh(Base):
    """The program cache's refresh, per connection. `run_started_at` is set while a full run is
    under way (`next_offset` is where it resumes); `refreshed_at` is when the last complete run
    started, so every cached row is at least that fresh. The lease keeps two runs apart.
    `failures` counts the runs in a row that ended on an error."""

    __tablename__ = "marketo_program_refresh"

    connection_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("marketo_connection.id", ondelete="CASCADE"), primary_key=True
    )
    folders: Mapped[str] = mapped_column(Text, nullable=False, default="")
    lease_token: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    run_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_offset: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    run_outside: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    refreshed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    outside: Mapped[int | None] = mapped_column(Integer)
    stop: Mapped[str | None] = mapped_column(String(40))
    stopped_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    failures: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class EnrichmentJob(Base):
    """One email lookup for one lead (spec ENR-2). `claim_token` names the worker attempt that
    may write; `candidates` holds at most three ranked candidates and never their sources.
    `written_email` is set only on the job that wrote the lead's email."""

    __tablename__ = "enrichment_job"

    id: Mapped[uuid.UUID] = _pk()
    lead_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("lead.id", ondelete="CASCADE"))
    state: Mapped[str] = mapped_column(String(12), nullable=False, default="queued")
    reason: Mapped[str | None] = mapped_column(String(40))
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error: Mapped[str | None] = mapped_column(String(200))
    decision: Mapped[str | None] = mapped_column(String(12))
    email: Mapped[str | None] = mapped_column(String(320))
    confidence: Mapped[float | None] = mapped_column(Float)
    candidates: Mapped[list] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    written_email: Mapped[str | None] = mapped_column(String(320))
    provider: Mapped[str | None] = mapped_column(String(16))
    provider_version: Mapped[str | None] = mapped_column(String(80))
    requested_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("app_user.id", ondelete="SET NULL")
    )
    claim_token: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    claim_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _created()


class EnrichmentQuota(Base):
    """Provider attempts started on one UTC day; the worker reserves one per attempt."""

    __tablename__ = "enrichment_quota"

    day: Mapped[date] = mapped_column(Date, primary_key=True)
    used: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class SyncReceipt(Base):
    """Backs transport idempotency: idempotency_keys table."""

    __tablename__ = "idempotency_key"
    __table_args__ = (UniqueConstraint("key", name="idempotency_key_key"),)

    id: Mapped[uuid.UUID] = _pk()
    key: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    response_status: Mapped[int | None] = mapped_column(Integer)
    response_body: Mapped[dict | None] = mapped_column(JSONB)
    in_flight: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = _created()
