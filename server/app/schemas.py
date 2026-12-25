import uuid
from datetime import UTC, date, datetime
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    EmailStr,
    Field,
    field_validator,
    model_validator,
)

from app.core.events import campaign_for
from app.models import Event


class ORMModel(BaseModel):
    model_config = ConfigDict(from_attributes=True)


# --- auth ---
class OIDCPublicConfig(BaseModel):
    """What a client needs to start an OIDC authorization-code + PKCE flow. No secrets."""

    issuer: str
    client_id: str
    authorization_endpoint: str
    redirect_uri: str
    scopes: list[str]


class AuthConfigResponse(BaseModel):
    """Which sign-in methods this deployment offers. Public: the app renders its sign-in
    screen from it, so the build carries no identity-provider configuration."""

    org_name: str
    privacy_policy_url: str | None
    email_otp: bool
    dev_bypass: bool
    oidc: OIDCPublicConfig | None


class EmailStartRequest(BaseModel):
    email: EmailStr


class EmailStartResponse(BaseModel):
    auth_request_id: uuid.UUID


class EmailVerifyRequest(BaseModel):
    auth_request_id: uuid.UUID
    code: str = Field(min_length=4, max_length=8)
    device_id: str | None = None


class DevAuthRequest(BaseModel):
    email: EmailStr
    device_id: str | None = None


class OIDCAuthRequest(BaseModel):
    code: str = Field(min_length=1, max_length=4096)
    # RFC 7636 §4.1: 43-128 chars from the unreserved set.
    code_verifier: str = Field(pattern=r"^[A-Za-z0-9\-._~]{43,128}$")
    device_id: str | None = None


class RefreshRequest(BaseModel):
    refresh_token: str
    device_id: str | None = None


class LogoutRequest(BaseModel):
    refresh_token: str | None = None
    all_devices: bool = False


class TokenResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int


class UserOut(ORMModel):
    id: uuid.UUID
    email: str
    full_name: str | None
    role: str
    disabled_at: datetime | None
    created_at: datetime


class UserPatch(BaseModel):
    """Owner/admin actions on a teammate. `role="owner"` transfers ownership (owner only);
    `full_name` renames a non-owner teammate."""

    role: Literal["owner", "admin", "member"] | None = None
    disabled: bool | None = None
    full_name: str | None = Field(default=None, max_length=200)


class UserCreate(BaseModel):
    """Pre-create a teammate (spec USER-1). Mints no credentials; the person still signs in."""

    email: EmailStr
    full_name: str | None = Field(default=None, max_length=200)
    role: Literal["member", "admin"] = "member"


class MeResponse(BaseModel):
    id: uuid.UUID
    email: str
    full_name: str | None
    role: str
    org_name: str


# --- events ---
def _event_day_input(value):
    """Accept calendar dates; retain aware timestamp input for pre-release clients."""
    if isinstance(value, str):
        try:
            if len(value) == 10:
                return date.fromisoformat(value)
            parsed = datetime.fromisoformat(value)
            if parsed.tzinfo is not None:
                return parsed
        except ValueError:
            pass
    elif isinstance(value, datetime):
        if value.tzinfo is not None:
            return value
    elif isinstance(value, date):
        return value
    raise ValueError("use YYYY-MM-DD (or a legacy timezone-aware timestamp)")


EventDayInput = Annotated[date | AwareDatetime, BeforeValidator(_event_day_input)]


class EventCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    timezone: str = Field(min_length=1, max_length=64)
    starts_at: EventDayInput
    ends_at: EventDayInput | None = None
    location: str | None = Field(default=None, max_length=200)
    description: str | None = Field(default=None, max_length=4000)
    campaign_name: str | None = Field(default=None, max_length=200)
    consent_basis: str | None = None
    notice_version: str | None = None
    leaderboard_enabled: bool = True
    auto_enrich: bool = False


class EventPatch(BaseModel):
    """Owner/admin edits. Omitted fields stay; `status="archived"` moves the event to Past.
    Archiving never blocks lead sync: an offline capture from before the archive still lands."""

    name: str | None = Field(default=None, min_length=1, max_length=200)
    timezone: str | None = Field(default=None, min_length=1, max_length=64)
    starts_at: EventDayInput | None = None
    ends_at: EventDayInput | None = None
    location: str | None = Field(default=None, max_length=200)
    description: str | None = Field(default=None, max_length=4000)
    campaign_name: str | None = Field(default=None, max_length=200)
    status: Literal["active", "archived"] | None = None
    leaderboard_enabled: bool | None = None
    auto_enrich: bool | None = None
    # Consent settings (spec CON-2): the mode, and the complete ordered notice list (the first
    # is the default region). Changing them never rewrites a lead's evidence.
    consent_mode: Literal["event_default", "attendee_opt_in"] | None = None
    consent_notice_ids: list[uuid.UUID] | None = None
    # Optional precondition (spec EVT-3): the configuration revision this edit was built from.
    expected_revision: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def _required_columns_cannot_be_cleared(self) -> "EventPatch":
        # Omitted means "leave it"; null clears optional fields, including the end date.
        for name in (
            "name", "timezone", "starts_at", "status", "leaderboard_enabled", "consent_mode",
            "consent_notice_ids", "auto_enrich",
        ):
            if name in self.model_fields_set and getattr(self, name) is None:
                raise ValueError(f"{name} cannot be null")
        return self


class EventDuplicate(BaseModel):
    """Create a new event from another's setup (spec EVT-2). Dates and a name are reviewed
    explicitly; the campaign name starts empty unless supplied; consent settings come from the
    server defaults, never from the source."""

    source_revision: int = Field(ge=1)
    name: str = Field(min_length=1, max_length=200)
    starts_at: EventDayInput
    ends_at: EventDayInput | None = None
    timezone: str | None = Field(default=None, min_length=1, max_length=64)
    campaign_name: str | None = Field(default=None, max_length=200)


class CustomFieldCreate(BaseModel):
    key: str = Field(min_length=1, max_length=80)
    label: str = Field(min_length=1, max_length=120)
    field_type: str
    options: list[str] | None = None
    required: bool = False
    scope: str = "lead"
    sort_order: int = 0
    expected_revision: int | None = Field(default=None, ge=1)


class CustomFieldOut(ORMModel):
    id: uuid.UUID
    key: str
    label: str
    field_type: str
    options: list[str] | None
    required: bool
    scope: str
    sort_order: int
    deleted_at: datetime | None = None  # set for retired questions (admin listing only)


class EventOut(ORMModel):
    id: uuid.UUID
    name: str
    timezone: str
    starts_at: date
    ends_at: date | None
    location: str | None
    description: str | None = None
    campaign_name: str | None = None
    configuration_revision: int = 1
    status: str
    consent_basis: str
    notice_version: str
    consent_mode: str = "event_default"
    leaderboard_enabled: bool
    auto_enrich: bool = False
    created_by: uuid.UUID
    created_at: datetime

    @model_validator(mode="wrap")
    @classmethod
    def _campaign_for(cls, data: Any, handler):
        # Every event response is built from the row here, so no route can show the stored text
        # where the Marketo program names the campaign.
        out = handler(data)
        if isinstance(data, Event):
            out.campaign_name = campaign_for(data)
        return out


class ConsentNoticeOut(ORMModel):
    """A notice version as the attendee sees it (spec CON-1). Immutable, so a phone may cache
    it by id forever."""

    id: uuid.UUID
    region_key: str
    title: str
    body: str
    agree_label: str
    privacy_url: str
    version: str
    privacy_notice_version: str


class EventDetail(EventOut):
    custom_fields: list[CustomFieldOut] = []
    # The event's unretired notices in display order; the first is the default region.
    consent_notices: list[ConsentNoticeOut] = []


# --- uploads ---
class UploadRequest(BaseModel):
    content_type: str = "image/jpeg"
    # Bounded, alphanumeric-only so a hostile ext can't inject '/' into the key path or push the
    # minted key past lead.image_object_key's column width (a later ingest would 500) (B5).
    ext: str = Field(default="jpg", min_length=1, max_length=10, pattern=r"^[A-Za-z0-9]+$")

    @field_validator("content_type")
    @classmethod
    def _image_only(cls, v: str) -> str:
        # Only image uploads are ever legitimate here; reject anything else so a presigned URL
        # can't be minted for arbitrary content the worker would then fetch (B5).
        if not v.lower().startswith("image/"):
            raise ValueError("content_type must be an image/* type")
        return v


class UploadResponse(BaseModel):
    upload_url: str
    object_key: str
    expires_in: int


# --- leads ---
class LeadCustomValueIn(BaseModel):
    field_id: uuid.UUID
    key: str
    value: Any = None


class LeadCustomValueOut(BaseModel):
    field_id: uuid.UUID
    key: str
    value: Any = None


def _naive_is_utc(value: datetime | None) -> datetime | None:
    # Never reject a capture over its evidence (spec CON-3): read a zoneless time as UTC.
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


class ConsentIn(BaseModel):
    """An attendee decision as the phone recorded it (spec CON-3). `origin` is data, not
    transport: a decision taken after capture stays `later_screen` even when it reaches the
    server in the first POST. Missing or unknown evidence never rejects the request."""

    decision: Literal["pending", "granted", "declined"]
    notice_id: uuid.UUID | None = None
    decided_at: Annotated[datetime | None, AfterValidator(_naive_is_utc)] = None
    origin: Literal["capture_screen", "later_screen"]


class LeadCreate(BaseModel):
    client_uuid: uuid.UUID
    captured_at: datetime
    source_type: str = "manual"
    email: EmailStr | None = None
    first_name: str | None = None
    last_name: str | None = None
    full_name_raw: str | None = None
    company: str | None = None
    job_title: str | None = None
    phone_raw: str | None = None
    country: str | None = None
    linkedin_url: str | None = None
    notes: str | None = None
    hot_flag: bool = False
    badge_raw_payload: str | None = None
    badge_symbology: str | None = None
    image_object_key: str | None = Field(default=None, min_length=1, max_length=300)
    consent_basis: str | None = None
    opted_in: bool = False
    custom_values: list[LeadCustomValueIn] = []
    # When present it decides the lead's consent and `opted_in` is ignored.
    consent: ConsentIn | None = None

    @model_validator(mode="after")
    def _photo_requires_original(self) -> "LeadCreate":
        if self.source_type == "photo" and not self.image_object_key:
            raise ValueError("photo captures must include the original image_object_key")
        return self


class LeadPatch(BaseModel):
    email: EmailStr | None = None
    first_name: str | None = None
    last_name: str | None = None
    company: str | None = None
    job_title: str | None = None
    phone_raw: str | None = None
    country: str | None = None
    linkedin_url: str | None = None
    notes: str | None = None
    hot_flag: bool | None = None
    # A rep reviewing an extracted lead can clear the flag server-side too.
    needs_review: bool | None = None
    custom_values: list[LeadCustomValueIn] | None = None
    # The portal sends the `updated_at` it last read; a mismatch is `409 lead_changed` instead of
    # a silent overwrite (spec LEAD-1). Phones omit it and keep last-writer behavior.
    expected_updated_at: datetime | None = None
    # A later decision (spec CON-4). A decision after a decline is `409 consent_declined`.
    consent: ConsentIn | None = None

    @model_validator(mode="after")
    def _booleans_cannot_be_cleared(self) -> "LeadPatch":
        # Omitting a field means "leave it"; sending null means "clear it". The two flags are
        # NOT NULL columns, so an explicit null is a client error, not a 500. A decision cannot
        # be cleared either.
        for name in ("hot_flag", "needs_review", "consent"):
            if name in self.model_fields_set and getattr(self, name) is None:
                raise ValueError(f"{name} cannot be null")
        return self


class LeadWarning(BaseModel):
    """Something a teammate should know before following up (spec CON-6, MKT-5), observed
    `as_of`."""

    code: str  # prior_decline | consent_evidence_incomplete | marketo_suppressed
    as_of: datetime


class LeadEnrichmentOut(BaseModel):
    """The lead's email lookup (spec ENR-2): the job that wrote its email, else the latest one.
    Only the best candidate ships; a consumer-mail address never does (`email` is null).
    `written` is true while the lead's email is the one this job wrote; `simulated` marks the
    offline stub provider."""

    state: str  # queued | running | done | no_change | not_found | failed | skipped
    decision: str | None = None  # agreed | single | conflict | none
    email: str | None = None
    confidence: float | None = None
    providers: list[str] = []
    reason: str | None = None
    written: bool = False
    simulated: bool = False
    finished_at: datetime | None = None


class LeadOut(ORMModel):
    has_capture_image: bool = False
    id: uuid.UUID
    client_uuid: uuid.UUID
    event_id: uuid.UUID
    captured_by: uuid.UUID
    email: str | None
    first_name: str | None
    last_name: str | None
    company: str | None
    job_title: str | None
    phone_raw: str | None = None
    country: str | None
    linkedin_url: str | None = None
    notes: str | None
    hot_flag: bool
    scorable: bool
    source_type: str
    extraction_state: str | None
    needs_review: bool
    consent_basis: str
    consent_method: str
    dedup_state: str
    captured_at: datetime
    created_at: datetime
    updated_at: datetime
    # Who last edited the lead (any teammate may). Filled by app.core.lead_views together
    # with the display names and the custom values, which live outside the lead row.
    updated_by: uuid.UUID | None = None
    captured_by_name: str | None = None
    updated_by_name: str | None = None
    custom_values: list[LeadCustomValueOut] = []
    # Consent evidence (spec CON-3), filled by app.core.lead_views. The decision is the one the
    # consent rules act on; `consent_method` stays the stored value.
    consent_decision: str = "not_asked"
    consent_notice_id: uuid.UUID | None = None
    consent_decided_at: datetime | None = None  # the device's decision time
    consent_recorded_at: datetime | None = None  # the server's
    consent_decided_by: uuid.UUID | None = None
    # Marketo pipeline status (spec MKT-5), filled by app.core.lead_views from the lead's sync
    # row; all null when the lead has none. `pipeline_updated_at` is the sync row's own clock:
    # merge these fields by it, not by `updated_at`.
    marketo_state: str | None = None
    marketo_hold_reason: str | None = None
    marketo_last_attempt_at: datetime | None = None
    pipeline_updated_at: datetime | None = None
    warnings: list[LeadWarning] = []
    # Email lookup status, filled by app.core.lead_views; null when the lead never had a job.
    enrichment: LeadEnrichmentOut | None = None


class LeadListResponse(BaseModel):
    leads: list[LeadOut]
    count: int


class ExtractionStatusOut(BaseModel):
    lead_id: uuid.UUID
    job_id: uuid.UUID | None = None
    extraction_state: str | None = None
    needs_review: bool = False
    overall_confidence: float | None = None
    per_field_confidence: dict[str, float] | None = None
    job_state: str | None = None
    model_used: str | None = None
    attempts: int = 0
    error: str | None = None


# --- stats & leaderboard (M2, BUILD_PLAN §6.7) ---
class TeammateStat(BaseModel):
    """Per-rep rollup row — the single source of truth shared by /stats and /leaderboard."""

    user_id: uuid.UUID
    display_name: str
    total_leads: int
    scorable_leads: int
    leads_with_notes: int
    hot_leads: int
    leads_with_custom_fields: int
    score: int
    note_rate: float | None


class LeadsOverTimeBucket(BaseModel):
    hour: datetime  # event-local hour (naive wall-clock, via captured_at AT TIME ZONE event.tz)
    count: int


class EventStats(BaseModel):
    event_id: uuid.UUID
    total_leads: int
    unique_reps: int
    hot_leads: int
    leads_with_notes: int
    note_rate: float | None  # None when there are no leads (undefined, not zero)
    leads_over_time: list[LeadsOverTimeBucket]
    by_teammate: list[TeammateStat]
    computed_at: datetime


class PersonalStats(BaseModel):
    event_id: uuid.UUID
    user_id: uuid.UUID
    my_leads: int
    my_leads_today: int  # event-local calendar day, by captured_at
    my_notes: int
    my_hot_leads: int
    note_rate: float | None
    computed_at: datetime


class LeaderboardStanding(TeammateStat):
    rank: int


class LeaderboardWeightsOut(BaseModel):
    scorable: int
    notes: int
    hot: int
    custom: int


class LeaderboardResponse(BaseModel):
    event_id: uuid.UUID
    enabled: bool  # the competitive view is per-event toggleable (BUILD_PLAN §6.7); stats stay on
    weights: LeaderboardWeightsOut
    my_rank: int | None  # the caller's rank on the primary (most-leads) board
    most_leads: list[LeaderboardStanding]
    best_notes: list[LeaderboardStanding]
    most_hot: list[LeaderboardStanding]
    computed_at: datetime


# --- event dashboard (portal spec DASH-1) ---
class DashboardRep(TeammateStat):
    review_open: int  # primary leads with needs_review still set


class DashboardDay(BaseModel):
    date: date  # event-local calendar date
    count: int


class DashboardDays(BaseModel):
    """Event-local days over the event's date range. With the two outside buckets, the counts
    sum to the dashboard's total_leads."""

    before_event: int
    days: list[DashboardDay]
    after_event: int


class DashboardHotLead(BaseModel):
    lead_id: uuid.UUID
    first_name: str | None
    last_name: str | None
    email: str | None
    company: str | None
    job_title: str | None
    captured_by: uuid.UUID
    captured_by_name: str
    captured_at: datetime


class DashboardCompany(BaseModel):
    company: str
    leads: int


class DashboardConsent(BaseModel):
    consent_basis: str
    leads: int


class DashboardBucket(BaseModel):
    label: str
    # option: a current option (Yes/No for boolean); value: an observed number; other: an
    # answer outside the current options; unanswered: no meaningful answer.
    kind: Literal["option", "value", "other", "unanswered"]
    leads: int


class DashboardQuestion(BaseModel):
    field_id: uuid.UUID
    key: str
    label: str
    field_type: str
    denominator: int  # primary leads in the event
    buckets: list[DashboardBucket]


class EventDashboard(BaseModel):
    event_id: uuid.UUID
    total_leads: int
    unique_reps: int
    hot_leads: int
    leads_with_notes: int
    note_rate: float | None
    reps: list[DashboardRep]
    days: DashboardDays
    recent_hot_leads: list[DashboardHotLead]  # newest first, at most HOT_LEAD_LIMIT
    top_companies: list[DashboardCompany]
    consent: list[DashboardConsent]
    questions: list[DashboardQuestion]
    computed_at: datetime


# --- administration activity (spec AUDIT-1) ---
class AdminActivityOut(ORMModel):
    id: uuid.UUID
    occurred_at: datetime
    actor_id: uuid.UUID | None
    action: str
    target_type: str
    target_id: uuid.UUID | None
    request_id: str | None
    changed_fields: list[str]
    outcome: str
    counts: dict[str, int]


class AdminActivityPage(BaseModel):
    items: list[AdminActivityOut]
    next_cursor: str | None


# --- company settings (spec COMP-1/COMP-2) ---
class CompanyOut(BaseModel):
    display_name: str
    privacy_policy_url: str | None
    support_email: str | None
    default_timezone: str
    default_leaderboard_enabled: bool
    revision: int  # 0 = environment/default fallback, nothing saved yet
    updated_at: datetime | None


class CompanyPatch(BaseModel):
    """Only fields that are set change; an explicit null clears an optional field. Unknown
    keys are refused, so a client that PATCHes back a whole `CompanyOut` (with `revision`,
    `updated_at`) or misspells a field learns about it instead of getting a silent 200."""

    model_config = ConfigDict(extra="forbid")

    expected_revision: int = Field(ge=0)
    display_name: str | None = None
    privacy_policy_url: str | None = None
    support_email: str | None = None
    default_timezone: str | None = None
    default_leaderboard_enabled: bool | None = None


class ConfigurationChanged(BaseModel):
    """409 body for a stale event-configuration precondition (spec EVT-3)."""

    detail: Literal["configuration_changed"] = "configuration_changed"
    current_revision: int


class CustomFieldPatch(BaseModel):
    """Edit a question (spec FORM-1). Key, type, and scope are immutable; use a new key."""

    model_config = ConfigDict(extra="forbid")

    label: str | None = Field(default=None, min_length=1, max_length=120)
    required: bool | None = None
    options: list[str] | None = None
    expected_revision: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def _nothing_can_be_cleared(self) -> "CustomFieldPatch":
        # Omitting a field means "leave it". None of these can be cleared, so an explicit null
        # is a client error rather than a silent no-op that the caller would read as "saved".
        for name in ("label", "required", "options"):
            if name in self.model_fields_set and getattr(self, name) is None:
                raise ValueError(f"{name} cannot be null")
        return self


class CustomFieldOrder(BaseModel):
    """The complete order of active questions, saved atomically under the event revision."""

    model_config = ConfigDict(extra="forbid")

    expected_revision: int = Field(ge=1)
    field_ids: list[uuid.UUID]
