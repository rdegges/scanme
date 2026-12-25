"""M2: per-event leaderboard toggle + composite indexes for the stats rollup

Revision ID: 0002
Revises: 0001
Create Date: 2026-06-25

Adds event.leaderboard_enabled (the competitive view is per-event toggleable; stats stay
always-on, BUILD_PLAN §6.7) and the two composite indexes the original build plan recommended
for the per-teammate rollup and the event-local "leads over time" buckets. The indexes are PARTIAL on
`dedup_state = 'primary'` because every stats/leaderboard query carries that predicate, so
the index never has to scan deduped rows.
"""
from collections.abc import Sequence

from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

DDL_UP = [
    "ALTER TABLE event ADD COLUMN leaderboard_enabled BOOLEAN NOT NULL DEFAULT true",
    "CREATE INDEX ix_lead_event_captured_by ON lead(event_id, captured_by) "
    "WHERE dedup_state = 'primary'",
    "CREATE INDEX ix_lead_event_captured_at ON lead(event_id, captured_at) "
    "WHERE dedup_state = 'primary'",
]

DDL_DOWN = [
    "DROP INDEX IF EXISTS ix_lead_event_captured_at",
    "DROP INDEX IF EXISTS ix_lead_event_captured_by",
    "ALTER TABLE event DROP COLUMN IF EXISTS leaderboard_enabled",
]


def upgrade() -> None:
    for stmt in DDL_UP:
        op.execute(stmt)


def downgrade() -> None:
    for stmt in DDL_DOWN:
        op.execute(stmt)
