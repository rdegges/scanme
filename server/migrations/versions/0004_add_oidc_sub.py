"""Add app_user.oidc_sub for OpenID Connect sign-in

Revision ID: 0004
Revises: 0003
Create Date: 2026-09-04

The identity provider's stable subject, stored as "<issuer>#<sub>" because a `sub` is only
unique within its issuer; a user is found by it first and by email second (so an existing
email-code user is linked on their first SSO sign-in).
"""
from collections.abc import Sequence

from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

DDL_UP = [
    "ALTER TABLE app_user ADD COLUMN oidc_sub VARCHAR(512) UNIQUE",
]

DDL_DOWN = [
    "ALTER TABLE app_user DROP COLUMN IF EXISTS oidc_sub",
]


def upgrade() -> None:
    for stmt in DDL_UP:
        op.execute(stmt)


def downgrade() -> None:
    for stmt in DDL_DOWN:
        op.execute(stmt)
