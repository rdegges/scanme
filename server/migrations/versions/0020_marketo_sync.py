"""Marketo: connection registry, person bindings, sync rows, and event controls (MKT-3–MKT-5).

The whole Marketo schema lands here; later changes add code only. Every event starts with
Marketo off. `marketo_enabled` cannot be true without a stored Check (time, digest, program,
and status), so no event is sendable by a migration or a partial write.

A sync row is `held` exactly when it has a hold reason. `marketo_sync.person_id` refuses to
point at a deleted person: lead deletion removes the binding only when no other row uses it.

Revision ID: 0020
Revises: 0019
"""

from alembic import op

revision = "0020"
down_revision = "0019"
branch_labels = None
depends_on = None

_HOLD_REASONS = (
    "'no_email','consent','consent_pending','consent_not_asked','consent_declined',"
    "'consent_declined_group','review','extraction_pending','duplicate','marketo_suppressed',"
    "'marketo_ambiguous','marketo_person_collision','marketo_email_conflict',"
    "'connection_changed','disabled'"
)


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE marketo_connection (
            id UUID PRIMARY KEY,
            connection_fp VARCHAR(64) NOT NULL,
            first_seen_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            retired_at TIMESTAMPTZ,
            CONSTRAINT marketo_connection_fp UNIQUE (connection_fp)
        )
        """
    )
    op.execute(
        """
        CREATE TABLE marketo_person (
            id UUID PRIMARY KEY,
            connection_id UUID NOT NULL REFERENCES marketo_connection(id),
            email_lower VARCHAR(320) NOT NULL CHECK (email_lower = lower(email_lower)),
            marketo_lead_id INTEGER,
            lease_token UUID,
            lease_expires_at TIMESTAMPTZ,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            CONSTRAINT marketo_person_connection_email UNIQUE (connection_id, email_lower)
        )
        """
    )
    op.execute(
        f"""
        CREATE TABLE marketo_sync (
            lead_id UUID PRIMARY KEY REFERENCES lead(id) ON DELETE CASCADE,
            event_id UUID NOT NULL REFERENCES event(id) ON DELETE CASCADE,
            person_id UUID REFERENCES marketo_person(id),
            connection_id UUID NOT NULL REFERENCES marketo_connection(id),
            state VARCHAR(12) NOT NULL
                CHECK (state IN ('held','queued','running','synced','failed','dry_run')),
            hold_reason VARCHAR(32) CHECK (hold_reason IN ({_HOLD_REASONS})),
            attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
            claim_token UUID,
            claim_at TIMESTAMPTZ,
            started_at TIMESTAMPTZ,
            next_attempt_at TIMESTAMPTZ,
            reevaluate_at TIMESTAMPTZ,
            phase VARCHAR(12) CHECK (phase IN ('upserted','complete')),
            snapshot_lead_updated_at TIMESTAMPTZ,
            snapshot_payload_digest VARCHAR(64),
            sent_lead_updated_at TIMESTAMPTZ,
            sent_payload_digest VARCHAR(64),
            upsert_outcome VARCHAR(16) CHECK (upsert_outcome IN ('created','updated','failed')),
            upsert_code INTEGER,
            membership_outcome VARCHAR(20)
                CHECK (membership_outcome IN ('applied','already_at_or_past','failed')),
            membership_code INTEGER,
            target_generation INTEGER,
            sent_mode VARCHAR(8) CHECK (sent_mode IN ('live','dry_run')),
            last_error VARCHAR(200),
            last_attempt_at TIMESTAMPTZ,
            synced_at TIMESTAMPTZ,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            CONSTRAINT marketo_sync_held_has_reason
                CHECK ((state = 'held') = (hold_reason IS NOT NULL))
        )
        """
    )
    op.execute("CREATE INDEX ix_marketo_sync_event_state ON marketo_sync (event_id, state)")
    op.execute(
        "CREATE INDEX ix_marketo_sync_claim ON marketo_sync (next_attempt_at) "
        "WHERE state = 'queued'"
    )
    op.execute(
        "CREATE INDEX ix_marketo_sync_person ON marketo_sync (person_id) "
        "WHERE person_id IS NOT NULL"
    )
    op.execute(
        """
        ALTER TABLE event
          ADD COLUMN marketo_enabled BOOLEAN NOT NULL DEFAULT false,
          ADD COLUMN marketo_program_id INTEGER,
          ADD COLUMN marketo_member_status VARCHAR(80),
          ADD COLUMN marketo_dry_run BOOLEAN NOT NULL DEFAULT false,
          ADD COLUMN marketo_config_generation INTEGER NOT NULL DEFAULT 0,
          ADD COLUMN marketo_checked_at TIMESTAMPTZ,
          ADD COLUMN marketo_check_digest VARCHAR(64),
          ADD CONSTRAINT event_marketo_enabled_checked CHECK (
            NOT marketo_enabled OR (
              marketo_program_id IS NOT NULL AND marketo_member_status IS NOT NULL
              AND marketo_checked_at IS NOT NULL AND marketo_check_digest IS NOT NULL
            )
          )
        """
    )


def downgrade() -> None:
    op.execute(
        """
        ALTER TABLE event
          DROP CONSTRAINT event_marketo_enabled_checked,
          DROP COLUMN marketo_check_digest,
          DROP COLUMN marketo_checked_at,
          DROP COLUMN marketo_config_generation,
          DROP COLUMN marketo_dry_run,
          DROP COLUMN marketo_member_status,
          DROP COLUMN marketo_program_id,
          DROP COLUMN marketo_enabled
        """
    )
    op.execute("DROP TABLE marketo_sync")
    op.execute("DROP TABLE marketo_person")
    op.execute("DROP TABLE marketo_connection")
