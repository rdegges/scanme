"""initial schema: identity, tenancy, events, leads, idempotency + RLS

Revision ID: 0001
Revises:
Create Date: 2026-06-23
"""
from collections.abc import Sequence

from alembic import op

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Tenant-scoped tables get RLS: a row is visible/writable only when its
# tenant_id matches the per-transaction GUC app.current_tenant (set via
# set_config in the request session). FORCE makes the policy apply even to the
# table owner, so a self-host running as the DB owner is still isolated.
TENANT_TABLES = (
    "event",
    "event_custom_field",
    "event_membership",
    "lead",
    "lead_custom_value",
    "extraction_job",
    "idempotency_key",
)

DDL_UP = [
    # --- identity & tenancy (no RLS) ---
    """
    CREATE TABLE app_user (
        id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        email       VARCHAR(320) NOT NULL UNIQUE,
        full_name   VARCHAR(200),
        apple_sub   VARCHAR(255) UNIQUE,
        created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE team (
        id                      UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        name                    VARCHAR(200) NOT NULL,
        slug                    VARCHAR(80) NOT NULL UNIQUE,
        consent_notice_version  VARCHAR(40) NOT NULL DEFAULT 'v1',
        leaderboard_enabled     BOOLEAN NOT NULL DEFAULT true,
        score_weights           JSONB,
        created_at              TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE membership (
        id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        user_id     UUID NOT NULL REFERENCES app_user(id) ON DELETE CASCADE,
        team_id     UUID NOT NULL REFERENCES team(id) ON DELETE CASCADE,
        role        VARCHAR(16) NOT NULL DEFAULT 'member'
                    CHECK (role IN ('owner','admin','member')),
        created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
        CONSTRAINT uq_membership_user_id UNIQUE (user_id, team_id)
    )
    """,
    "CREATE INDEX ix_membership_team_id ON membership(team_id)",
    # --- auth support (no RLS) ---
    """
    CREATE TABLE auth_request (
        id           UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        email        VARCHAR(320) NOT NULL,
        tenant_hint  VARCHAR(80),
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
        tenant_id   UUID,
        rotated_at  TIMESTAMPTZ,
        expires_at  TIMESTAMPTZ NOT NULL,
        revoked_at  TIMESTAMPTZ,
        created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX ix_refresh_token_user_id ON refresh_token(user_id)",
    # --- tenant-scoped ---
    """
    CREATE TABLE event (
        id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        tenant_id       UUID NOT NULL REFERENCES team(id) ON DELETE CASCADE,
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
        CONSTRAINT uq_event_tenant_id UNIQUE (tenant_id, join_code)
    )
    """,
    "CREATE INDEX ix_event_tenant_id ON event(tenant_id)",
    """
    CREATE TABLE event_custom_field (
        id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        tenant_id   UUID NOT NULL REFERENCES team(id) ON DELETE CASCADE,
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
        CONSTRAINT uq_event_custom_field_event_id UNIQUE (event_id, key)
    )
    """,
    "CREATE INDEX ix_event_custom_field_tenant_id ON event_custom_field(tenant_id)",
    """
    CREATE TABLE event_membership (
        id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        tenant_id   UUID NOT NULL REFERENCES team(id) ON DELETE CASCADE,
        event_id    UUID NOT NULL REFERENCES event(id) ON DELETE CASCADE,
        user_id     UUID NOT NULL REFERENCES app_user(id) ON DELETE CASCADE,
        created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
        CONSTRAINT uq_event_membership_event_id UNIQUE (event_id, user_id)
    )
    """,
    "CREATE INDEX ix_event_membership_tenant_id ON event_membership(tenant_id)",
    """
    CREATE TABLE lead (
        id                    UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        tenant_id             UUID NOT NULL REFERENCES team(id) ON DELETE CASCADE,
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
    "CREATE INDEX ix_lead_tenant_id ON lead(tenant_id)",
    "CREATE INDEX ix_lead_event_id ON lead(event_id)",
    "CREATE INDEX ix_lead_captured_by ON lead(captured_by)",
    # client_uuid is unique PER TENANT (not global), so a reused UUID in one tenant can't
    # block ingest in another; the per-tenant pre-check + RLS already scope dedup.
    "CREATE UNIQUE INDEX uq_lead_client_uuid ON lead (tenant_id, client_uuid)",
    # business dedup: one primary lead per (tenant, event, email) when email present
    """
    CREATE UNIQUE INDEX uq_lead_event_email
        ON lead (tenant_id, event_id, email)
        WHERE email IS NOT NULL AND dedup_state = 'primary'
    """,
    """
    CREATE TABLE lead_custom_value (
        id                     UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        tenant_id              UUID NOT NULL REFERENCES team(id) ON DELETE CASCADE,
        lead_id                UUID NOT NULL REFERENCES lead(id) ON DELETE CASCADE,
        event_custom_field_id  UUID NOT NULL,
        key                    VARCHAR(80) NOT NULL,
        value                  JSONB,
        created_at             TIMESTAMPTZ NOT NULL DEFAULT now(),
        CONSTRAINT uq_lead_custom_value_lead_id UNIQUE (lead_id, event_custom_field_id)
    )
    """,
    "CREATE INDEX ix_lead_custom_value_tenant_id ON lead_custom_value(tenant_id)",
    """
    CREATE TABLE extraction_job (
        id                UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        tenant_id         UUID NOT NULL REFERENCES team(id) ON DELETE CASCADE,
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
    "CREATE INDEX ix_extraction_job_tenant_id ON extraction_job(tenant_id)",
    """
    CREATE TABLE idempotency_key (
        id               UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        tenant_id        UUID NOT NULL REFERENCES team(id) ON DELETE CASCADE,
        key              UUID NOT NULL,
        request_hash     VARCHAR(64) NOT NULL,
        response_status  INTEGER,
        response_body    JSONB,
        in_flight        BOOLEAN NOT NULL DEFAULT true,
        created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
        CONSTRAINT uq_idempotency_key_tenant_id UNIQUE (tenant_id, key)
    )
    """,
]


def upgrade() -> None:
    for stmt in DDL_UP:
        op.execute(stmt)
    # Row-Level Security on every tenant-scoped table.
    for table in TENANT_TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"""
            CREATE POLICY {table}_tenant_isolation ON {table}
              USING (tenant_id = current_setting('app.current_tenant', true)::uuid)
              WITH CHECK (tenant_id = current_setting('app.current_tenant', true)::uuid)
            """
        )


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
        "membership",
        "team",
        "app_user",
    ):
        op.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
