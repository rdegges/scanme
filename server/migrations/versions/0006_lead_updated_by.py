"""Add lead.updated_by

Revision ID: 0006
Revises: 0005
Create Date: 2026-09-04

Every teammate may now edit every lead, so the row records who edited it last (the capturer
stays in captured_by). Nullable: unedited leads have no editor.
"""
from collections.abc import Sequence

from alembic import op

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

DDL_UP = [
    "ALTER TABLE lead ADD COLUMN updated_by UUID REFERENCES app_user(id)",
]

DDL_DOWN = [
    "ALTER TABLE lead DROP COLUMN IF EXISTS updated_by",
]


def upgrade() -> None:
    for stmt in DDL_UP:
        op.execute(stmt)


def downgrade() -> None:
    for stmt in DDL_DOWN:
        op.execute(stmt)
