"""Singleton company settings (spec COMP-2).

Revision ID: 0013
Revises: 0012
"""
from alembic import op

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE company_settings (
            id SMALLINT PRIMARY KEY CHECK (id = 1),
            display_name VARCHAR(200) NOT NULL,
            privacy_policy_url VARCHAR(2048),
            support_email VARCHAR(320),
            default_timezone VARCHAR(64) NOT NULL,
            default_leaderboard_enabled BOOLEAN NOT NULL,
            revision INTEGER NOT NULL DEFAULT 0,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_by UUID REFERENCES app_user(id) ON DELETE SET NULL
        )
    """)


def downgrade() -> None:
    op.execute("DROP TABLE company_settings")
