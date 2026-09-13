"""Per-session lead search terms (spec §4: attendee search strings stay out of URLs and logs).

Revision ID: 0016
Revises: 0015
"""
from alembic import op

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE web_session ADD COLUMN filters JSONB NOT NULL DEFAULT '{}'::jsonb")


def downgrade() -> None:
    op.execute("ALTER TABLE web_session DROP COLUMN filters")
