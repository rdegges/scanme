"""Bounded administration activity history (spec AUDIT-1).

Revision ID: 0012
Revises: 0011
"""
from alembic import op

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE admin_activity (
            id UUID PRIMARY KEY,
            -- statement time, not transaction start: rows from one request order correctly
            occurred_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
            actor_id UUID REFERENCES app_user(id) ON DELETE SET NULL,
            action VARCHAR(64) NOT NULL,
            target_type VARCHAR(32) NOT NULL,
            target_id UUID,
            request_id VARCHAR(64),
            changed_fields JSONB NOT NULL DEFAULT '[]'::jsonb,
            outcome VARCHAR(16) NOT NULL CHECK (outcome IN ('succeeded', 'failed', 'rejected')),
            counts JSONB NOT NULL DEFAULT '{}'::jsonb
        )
    """)
    op.execute("CREATE INDEX admin_activity_page ON admin_activity (occurred_at DESC, id DESC)")
    op.execute("CREATE INDEX admin_activity_target ON admin_activity (target_type, target_id)")


def downgrade() -> None:
    op.execute("DROP TABLE admin_activity")
