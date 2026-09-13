"""Explicit archived-event photo cleanup operations and the deletion fence (spec STORE-2).

Revision ID: 0018
Revises: 0017
"""
from alembic import op

revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE photo_cleanup (
            id UUID PRIMARY KEY,
            event_id UUID NOT NULL REFERENCES event(id) ON DELETE CASCADE,
            requested_by UUID NOT NULL REFERENCES app_user(id),
            confirmed_by UUID REFERENCES app_user(id),
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            expires_at TIMESTAMPTZ NOT NULL,
            confirmed_at TIMESTAMPTZ,
            completed_at TIMESTAMPTZ,
            cutoff TIMESTAMPTZ NOT NULL,
            event_revision INTEGER NOT NULL,
            digest VARCHAR(64) NOT NULL,
            state VARCHAR(16) NOT NULL,
            eligible_count INTEGER NOT NULL DEFAULT 0,
            eligible_bytes BIGINT NOT NULL DEFAULT 0,
            unknown_count INTEGER NOT NULL DEFAULT 0,
            skipped JSONB NOT NULL DEFAULT '{}'::jsonb,
            detached_count INTEGER NOT NULL DEFAULT 0,
            deleted_count INTEGER NOT NULL DEFAULT 0,
            pending_count INTEGER NOT NULL DEFAULT 0,
            last_error VARCHAR(200),
            error_at TIMESTAMPTZ
        )
        """
    )
    op.execute("CREATE INDEX ix_photo_cleanup_event ON photo_cleanup (event_id, created_at DESC)")
    op.execute(
        "ALTER TABLE capture_image "
        "ADD COLUMN cleanup_id UUID REFERENCES photo_cleanup(id) ON DELETE SET NULL, "
        "ADD COLUMN detached_at TIMESTAMPTZ"
    )
    op.execute("CREATE INDEX ix_capture_image_cleanup ON capture_image (cleanup_id)")


def downgrade() -> None:
    op.execute("ALTER TABLE capture_image DROP COLUMN cleanup_id, DROP COLUMN detached_at")
    op.execute("DROP TABLE photo_cleanup")
