"""Calendar-day events and optional description/campaign metadata.

Legacy instants become dates in each event's own zone, never the DB/session zone.
Downgrading cannot restore discarded times; it uses event-local midnight.
"""

from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE event
          ALTER COLUMN starts_at TYPE DATE USING (starts_at AT TIME ZONE timezone)::date,
          ALTER COLUMN ends_at TYPE DATE USING (ends_at AT TIME ZONE timezone)::date,
          ADD COLUMN description TEXT,
          ADD COLUMN campaign_name VARCHAR(200)
    """)
    op.execute("UPDATE event SET ends_at = NULL WHERE ends_at = starts_at")
    op.execute("""
        ALTER TABLE event ADD CONSTRAINT event_date_order
        CHECK (ends_at IS NULL OR ends_at >= starts_at)
    """)


def downgrade() -> None:
    op.execute("""
        ALTER TABLE event
          DROP CONSTRAINT event_date_order,
          DROP COLUMN campaign_name,
          DROP COLUMN description,
          ALTER COLUMN starts_at TYPE TIMESTAMPTZ
            USING starts_at::timestamp AT TIME ZONE timezone,
          ALTER COLUMN ends_at TYPE TIMESTAMPTZ
            USING ends_at::timestamp AT TIME ZONE timezone
    """)
