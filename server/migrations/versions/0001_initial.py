"""initial schema: identity, events, leads, idempotency (single-tenant)

Revision ID: 0001
Revises:
Create Date: 2026-06-24

Single-tenant: one deployment = one company. No team/tenant tables, no tenant_id
columns, no Row-Level Security. Role lives on app_user (first user -> owner).
"""
from collections.abc import Sequence

from alembic import op

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

DDL_UP = [
    # --- identity ---
    """
    CREATE TABLE app_user (
        id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        email       VARCHAR(320) NOT NULL UNIQUE,
        full_name   VARCHAR(200),
        apple_sub   VARCHAR(255) UNIQUE,
        role        VARCHAR(16) NOT NULL DEFAULT 'member'
                    CHECK (role IN ('owner','admin','member')),
        created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    # --- auth support ---
    """
    CREATE TABLE auth_request (
        id           UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        email        VARCHAR(320) NOT NULL,
        code_hash    VARCHAR(128) NOT NULL,
        attempts     INTEGER NOT NULL DEFAULT 0,
        expires_at   TIMESTAMPTZ NOT NULL,
        consumed_at  TIMESTAMPTZ,
        created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX ix_auth_request_email ON auth_request(email)",
    """
    CREATE TABLE refresh_token (
        id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        user_id     UUID NOT NULL REFERENCES app_user(id) ON DELETE CASCADE,
        token_hash  VARCHAR(128) NOT NULL UNIQUE,
        device_id   VARCHAR(128),
        rotated_at  TIMESTAMPTZ,
        expires_at  TIMESTAMPTZ NOT NULL,
        revoked_at  TIMESTAMPTZ,
        created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX ix_refresh_token_user_id ON refresh_token(user_id)",
    # --- domain (global to the deployment) ---
    """
    CREATE TABLE event (
        id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        name            VARCHAR(200) NOT NULL,
        timezone        VARCHAR(64) NOT NULL,
        starts_at       TIMESTAMPTZ NOT NULL,
        ends_at         TIMESTAMPTZ,
        location        VARCHAR(200),
        status          VARCHAR(16) NOT NULL DEFAULT 'active'
                        CHECK (status IN ('active','archived')),
        join_code       VARCHAR(16) NOT NULL,
        consent_basis   VARCHAR(24) NOT NULL DEFAULT 'legitimate_interest'
                        CHECK (consent_basis IN ('legitimate_interest','consent','none')),
        notice_version  VARCHAR(40) NOT NULL DEFAULT 'v1',
        created_by      UUID NOT NULL REFERENCES app_user(id),
        created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
        CONSTRAINT event_join_code UNIQUE (join_code)
    )
    """,
    """
    CREATE TABLE event_custom_field (
        id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        event_id    UUID NOT NULL REFERENCES event(id) ON DELETE CASCADE,
        key         VARCHAR(80) NOT NULL,
        label       VARCHAR(120) NOT NULL,
        field_type  VARCHAR(20) NOT NULL
                    CHECK (field_type IN ('text','number','single_select','multi_select','boolean')),
        options     JSONB,
        required    BOOLEAN NOT NULL DEFAULT false,
        scope       VARCHAR(8) NOT NULL DEFAULT 'lead'
                    CHECK (scope IN ('lead','event')),
        sort_order  INTEGER NOT NULL DEFAULT 0,
        deleted_at  TIMESTAMPTZ,
        created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
        CONSTRAINT event_field_key UNIQUE (event_id, key)
    )
    """,
    """
    CREATE TABLE event_membership (
        id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        event_id    UUID NOT NULL REFERENCES event(id) ON DELETE CASCADE,
        user_id     UUID NOT NULL REFERENCES app_user(id) ON DELETE CASCADE,
        created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
        CONSTRAINT event_user UNIQUE (event_id, user_id)
    )
    """,
    """
    CREATE TABLE lead (
        id                    UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        event_id              UUID NOT NULL REFERENCES event(id) ON DELETE CASCADE,
        captured_by           UUID NOT NULL REFERENCES app_user(id),
        client_uuid           UUID NOT NULL,
        email                 VARCHAR(320),
        first_name            VARCHAR(120),
        last_name             VARCHAR(120),
        full_name_raw         VARCHAR(240),
        company               VARCHAR(200),
        company_raw           VARCHAR(200),
        job_title             VARCHAR(200),
        job_title_raw         VARCHAR(200),
        phone_e164            VARCHAR(32),
        phone_raw             VARCHAR(64),
        mobile_e164           VARCHAR(32),
        country               VARCHAR(80),
        state                 VARCHAR(80),
        city                  VARCHAR(120),
        linkedin_url          VARCHAR(300),
        notes                 TEXT,
        hot_flag              BOOLEAN NOT NULL DEFAULT false,
        scorable              BOOLEAN NOT NULL DEFAULT false,
        source_type           VARCHAR(8) NOT NULL DEFAULT 'manual'
                              CHECK (source_type IN ('qr','photo','manual')),
        badge_raw_payload     TEXT,
        badge_symbology       VARCHAR(24),
        image_object_key      VARCHAR(300),
        extraction_state      VARCHAR(16)
                              CHECK (extraction_state IN ('pending','done','needs_review','failed')),
        per_field_confidence  JSONB,
        overall_confidence    DOUBLE PRECISION,
        needs_review          BOOLEAN NOT NULL DEFAULT false,
        consent_basis         VARCHAR(24) NOT NULL DEFAULT 'legitimate_interest'
                              CHECK (consent_basis IN ('legitimate_interest','consent','none')),
        consent_method        VARCHAR(20) NOT NULL DEFAULT 'event_default'
                              CHECK (consent_method IN ('event_default','explicit_toggle')),
        notice_version        VARCHAR(40),
        consent_timestamp     TIMESTAMPTZ,
        dedup_state           VARCHAR(12) NOT NULL DEFAULT 'primary'
                              CHECK (dedup_state IN ('primary','duplicate')),
        captured_at           TIMESTAMPTZ NOT NULL,
        synced_at             TIMESTAMPTZ,
        created_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at            TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX ix_lead_event_id ON lead(event_id)",
    "CREATE INDEX ix_lead_captured_by ON lead(captured_by)",
    # client_uuid is globally unique (one company), so a replayed capture dedups on ingest.
    "CREATE UNIQUE INDEX uq_lead_client_uuid ON lead (client_uuid)",
    # business dedup: one primary lead per (event, email) when email present
    """
    CREATE UNIQUE INDEX uq_lead_event_email
        ON lead (event_id, email)
        WHERE email IS NOT NULL AND dedup_state = 'primary'
    """,
    """
    CREATE TABLE lead_custom_value (
        id                     UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        lead_id                UUID NOT NULL REFERENCES lead(id) ON DELETE CASCADE,
        event_custom_field_id  UUID NOT NULL,
        key                    VARCHAR(80) NOT NULL,
        value                  JSONB,
        created_at             TIMESTAMPTZ NOT NULL DEFAULT now(),
        CONSTRAINT lead_field UNIQUE (lead_id, event_custom_field_id)
    )
    """,
    """
    CREATE TABLE extraction_job (
        id                UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        lead_id           UUID NOT NULL REFERENCES lead(id) ON DELETE CASCADE,
        image_object_key  VARCHAR(300) NOT NULL,
        state             VARCHAR(12) NOT NULL DEFAULT 'queued'
                          CHECK (state IN ('queued','running','done','failed','refused')),
        model_used        VARCHAR(80),
        attempts          INTEGER NOT NULL DEFAULT 0,
        error             TEXT,
        started_at        TIMESTAMPTZ,
        finished_at       TIMESTAMPTZ,
        created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX ix_extraction_job_lead_id ON extraction_job(lead_id)",
    """
    CREATE TABLE idempotency_key (
        id               UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        key              UUID NOT NULL,
        request_hash     VARCHAR(64) NOT NULL,
        response_status  INTEGER,
        response_body    JSONB,
        in_flight        BOOLEAN NOT NULL DEFAULT true,
        created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
        CONSTRAINT idempotency_key_key UNIQUE (key)
    )
    """,
]


def upgrade() -> None:
    for stmt in DDL_UP:
        op.execute(stmt)


def downgrade() -> None:
    for table in (
        "idempotency_key",
        "extraction_job",
        "lead_custom_value",
        "lead",
        "event_membership",
        "event_custom_field",
        "event",
        "refresh_token",
        "auth_request",
        "app_user",
    ):
        op.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
