"""Native token generations (spec USER-2).

Revision ID: 0014
Revises: 0013
"""
from alembic import op

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Existing tokens carry no claim and are read as generation 0, which matches this default,
    # so nothing signs anyone out at upgrade time.
    op.execute("ALTER TABLE app_user ADD COLUMN auth_generation INTEGER NOT NULL DEFAULT 0")


def downgrade() -> None:
    op.execute("ALTER TABLE app_user DROP COLUMN auth_generation")
