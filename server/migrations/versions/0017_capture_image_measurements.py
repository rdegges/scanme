"""Measured photo sizes and bounded measurement status (spec STORE-1).

Revision ID: 0017
Revises: 0016
"""
from alembic import op

revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE capture_image "
        "ADD COLUMN byte_size BIGINT, "
        "ADD COLUMN size_checked_at TIMESTAMPTZ, "
        "ADD COLUMN last_error VARCHAR(200), "
        "ADD COLUMN error_at TIMESTAMPTZ"
    )


def downgrade() -> None:
    op.execute(
        "ALTER TABLE capture_image "
        "DROP COLUMN byte_size, DROP COLUMN size_checked_at, "
        "DROP COLUMN last_error, DROP COLUMN error_at"
    )
