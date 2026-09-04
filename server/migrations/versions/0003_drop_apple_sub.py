"""Drop app_user.apple_sub (Sign in with Apple removed)

Revision ID: 0003
Revises: 0002
Create Date: 2026-09-04

Sign in with Apple is gone: it needs a paid Apple developer team to test, its Hide-My-Email
relay addresses defeat the ALLOWED_EMAIL_DOMAINS allowlist, and App Store guideline 4.8
exempts apps that use enterprise SSO or first-party sign-in. Email OTP is the sign-in
path, so the column (and its inline UNIQUE constraint, which Postgres drops
with the column) has nothing to hold.
"""
from collections.abc import Sequence

from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

DDL_UP = [
    "ALTER TABLE app_user DROP COLUMN IF EXISTS apple_sub",
]

DDL_DOWN = [
    "ALTER TABLE app_user ADD COLUMN apple_sub VARCHAR(255) UNIQUE",
]


def upgrade() -> None:
    for stmt in DDL_UP:
        op.execute(stmt)


def downgrade() -> None:
    for stmt in DDL_DOWN:
        op.execute(stmt)
