"""Drop event.join_code and the event_membership table

Revision ID: 0005
Revises: 0004
Create Date: 2026-09-04

Single-tenant: every authenticated user of a deployment already sees every event, so a
join step had nothing to grant. Membership rows were written and never read.
"""
from collections.abc import Sequence

from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

DDL_UP = [
    "DROP TABLE IF EXISTS event_membership",
    "ALTER TABLE event DROP COLUMN IF EXISTS join_code",
]

DDL_DOWN = [
    # Existing rows need a value; the original codes are gone. 16 hex chars of the id fill the
    # column and are collision-free in practice (6 would collide at a few hundred events).
    "ALTER TABLE event ADD COLUMN join_code VARCHAR(16)",
    "UPDATE event SET join_code = upper(substr(replace(id::text, '-', ''), 1, 16))",
    "ALTER TABLE event ALTER COLUMN join_code SET NOT NULL",
    "ALTER TABLE event ADD CONSTRAINT event_join_code UNIQUE (join_code)",
    """
    CREATE TABLE event_membership (
        id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        event_id    UUID NOT NULL REFERENCES event(id) ON DELETE CASCADE,
        user_id     UUID NOT NULL REFERENCES app_user(id) ON DELETE CASCADE,
        created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
        CONSTRAINT event_user UNIQUE (event_id, user_id)
    )
    """,
]


def upgrade() -> None:
    for stmt in DDL_UP:
        op.execute(stmt)


def downgrade() -> None:
    for stmt in DDL_DOWN:
        op.execute(stmt)
