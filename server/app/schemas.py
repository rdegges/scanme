import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, EmailStr, Field


class ORMModel(BaseModel):
    model_config = ConfigDict(from_attributes=True)


# --- auth ---
class EmailStartRequest(BaseModel):
    email: EmailStr
    tenant_hint: str | None = None


class EmailStartResponse(BaseModel):
    auth_request_id: uuid.UUID


class EmailVerifyRequest(BaseModel):
    auth_request_id: uuid.UUID
    code: str = Field(min_length=4, max_length=8)
    device_id: str | None = None


class AppleAuthRequest(BaseModel):
    identity_token: str
    authorization_code: str | None = None
    raw_nonce: str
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


class MembershipOut(BaseModel):
    team_id: uuid.UUID
    name: str
    slug: str
    role: str


class MeResponse(BaseModel):
    id: uuid.UUID
    email: str
    full_name: str | None
    active_tenant_id: uuid.UUID | None
    memberships: list[MembershipOut]


# --- teams ---
class TeamCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)


class TeamOut(ORMModel):
    id: uuid.UUID
    name: str
    slug: str
    leaderboard_enabled: bool


class TeamCreateResponse(BaseModel):
    team: TeamOut
    role: str
    # fresh access token scoped to the new tenant so the client can act immediately
    access_token: str
    expires_in: int


class TeamUpdate(BaseModel):
    name: str | None = None
    leaderboard_enabled: bool | None = None
    score_weights: dict[str, float] | None = None


class MemberAdd(BaseModel):
    email: EmailStr
    role: str = "member"


# --- events ---
class EventCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    timezone: str = Field(min_length=1, max_length=64)
    starts_at: datetime
    ends_at: datetime | None = None
    location: str | None = None
    consent_basis: str | None = None
    notice_version: str | None = None


class CustomFieldCreate(BaseModel):
    key: str = Field(min_length=1, max_length=80)
    label: str = Field(min_length=1, max_length=120)
    field_type: str
    options: list[str] | None = None
    required: bool = False
    scope: str = "lead"
    sort_order: int = 0


class CustomFieldOut(ORMModel):
    id: uuid.UUID
    key: str
    label: str
    field_type: str
    options: list[str] | None
    required: bool
    scope: str
    sort_order: int


class EventOut(ORMModel):
    id: uuid.UUID
    name: str
    timezone: str
    starts_at: datetime
    ends_at: datetime | None
    location: str | None
    status: str
    join_code: str
    consent_basis: str
    notice_version: str
    created_by: uuid.UUID
    created_at: datetime


class EventDetail(EventOut):
    custom_fields: list[CustomFieldOut] = []


class JoinResponse(BaseModel):
    event_id: uuid.UUID
    joined: bool


# --- uploads ---
class UploadRequest(BaseModel):
    content_type: str = "image/jpeg"
    ext: str = "jpg"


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
    image_object_key: str | None = None
    consent_basis: str | None = None
    opted_in: bool = False
    custom_values: list[LeadCustomValueIn] = []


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
    custom_values: list[LeadCustomValueIn] | None = None


class LeadOut(ORMModel):
    id: uuid.UUID
    client_uuid: uuid.UUID
    event_id: uuid.UUID
    captured_by: uuid.UUID
    email: str | None
    first_name: str | None
    last_name: str | None
    company: str | None
    job_title: str | None
    country: str | None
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


class LeadListResponse(BaseModel):
    leads: list[LeadOut]
    count: int
