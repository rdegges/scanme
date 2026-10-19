"""Enrichment: one job row per lookup, the daily attempt quota, and the per-event switch (ENR-2).

Every event starts with auto-enrich off. A lead has at most one open (queued or running) job:
a partial unique index refuses a second, so a queue that races itself inserts nothing. A job
stores the ranked candidates (at most three) and never the sources a provider cited. Jobs go
with their lead.

`enrichment_quota` counts provider attempts per UTC day; the worker reserves one before each
attempt, so a run can never start more attempts than the cap allows.

Revision ID: 0021
Revises: 0020
"""

from alembic import op

revision = "0021"
down_revision = "0020"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE enrichment_job (
            id UUID PRIMARY KEY,
            lead_id UUID NOT NULL REFERENCES lead(id) ON DELETE CASCADE,
            state VARCHAR(12) NOT NULL CHECK (state IN (
                'queued','running','done','no_change','not_found','failed','skipped'
            )),
            reason VARCHAR(40),
            attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
            error VARCHAR(200),
            decision VARCHAR(12) CHECK (decision IN ('agreed','single','conflict','none')),
            email VARCHAR(320),
            confidence DOUBLE PRECISION CHECK (confidence >= 0 AND confidence <= 1),
            candidates JSONB NOT NULL DEFAULT '[]'::jsonb
                CHECK (jsonb_typeof(candidates) = 'array' AND jsonb_array_length(candidates) <= 3),
            written_email VARCHAR(320),
            provider VARCHAR(16),
            provider_version VARCHAR(80),
            requested_by UUID REFERENCES app_user(id) ON DELETE SET NULL,
            claim_token UUID,
            claim_at TIMESTAMPTZ,
            started_at TIMESTAMPTZ,
            next_attempt_at TIMESTAMPTZ,
            finished_at TIMESTAMPTZ,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        "CREATE UNIQUE INDEX uq_enrichment_job_open ON enrichment_job (lead_id) "
        "WHERE state IN ('queued','running')"
    )
    op.execute("CREATE INDEX ix_enrichment_job_lead ON enrichment_job (lead_id, created_at)")
    op.execute(
        "CREATE INDEX ix_enrichment_job_due ON enrichment_job (next_attempt_at) "
        "WHERE state = 'queued'"
    )
    op.execute(
        """
        CREATE TABLE enrichment_quota (
            day DATE PRIMARY KEY,
            used INTEGER NOT NULL DEFAULT 0 CHECK (used >= 0)
        )
        """
    )
    op.execute("ALTER TABLE event ADD COLUMN auto_enrich BOOLEAN NOT NULL DEFAULT false")


def downgrade() -> None:
    op.execute("ALTER TABLE event DROP COLUMN auto_enrich")
    op.execute("DROP TABLE enrichment_quota")
    op.execute("DROP TABLE enrichment_job")
