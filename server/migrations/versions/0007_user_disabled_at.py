"""Add app_user.disabled_at and enforce one owner

Revision ID: 0007
Revises: 0006
Create Date: 2026-09-04

Admins deactivate teammates in-app when they leave. Authorization reads the user row on every
request, so a deactivated user loses access immediately, not at token expiry.

The partial unique index makes "exactly one owner" a database fact, not only an API rule.
"""
from collections.abc import Sequence

from alembic import op

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

DDL_UP = [
    "ALTER TABLE app_user ADD COLUMN disabled_at TIMESTAMPTZ",
    "CREATE UNIQUE INDEX app_user_one_owner ON app_user ((role)) WHERE role = 'owner'",
]

DDL_DOWN = [
    "DROP INDEX IF EXISTS app_user_one_owner",
    "ALTER TABLE app_user DROP COLUMN IF EXISTS disabled_at",
]


def upgrade() -> None:
    for stmt in DDL_UP:
        op.execute(stmt)


def downgrade() -> None:
    for stmt in DDL_DOWN:
        op.execute(stmt)
