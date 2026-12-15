"""One Marketo program, one event: a partial unique index on event.marketo_program_id.

Two events on one program would fight over the same people's member status. The index covers
every event that has a program, archived ones included, whatever the Marketo connection. If
the data already holds a program on more than one event, the upgrade stops and names those
events, and changes nothing: an admin clears the program on all but one of them, then runs the
upgrade again. The table is locked against writes from that read until the index exists.

Revision ID: 0028
Revises: 0027
"""

from alembic import op
from sqlalchemy import text

revision = "0028"
down_revision = "0027"
branch_labels = None
depends_on = None

DUPLICATES = """
    SELECT marketo_program_id, array_agg(id::text ORDER BY created_at, id) AS events
    FROM event
    WHERE marketo_program_id IS NOT NULL
    GROUP BY marketo_program_id
    HAVING count(*) > 1
    ORDER BY marketo_program_id
"""


def upgrade() -> None:
    bind = op.get_bind()
    # SHARE is what CREATE INDEX takes anyway: no event row changes between the read and it.
    bind.execute(text("LOCK TABLE event IN SHARE MODE"))
    duplicates = bind.execute(text(DUPLICATES)).all()
    if duplicates:
        listed = "; ".join(
            f"program {program}: events {', '.join(events)}" for program, events in duplicates
        )
        raise RuntimeError(
            "Some Marketo programs are linked to more than one event, so the one-program-one-"
            f"event index cannot be created: {listed}. Clear the program on all but one event "
            "of each, then run the upgrade again."
        )
    op.execute(
        "CREATE UNIQUE INDEX uq_event_marketo_program_id ON event (marketo_program_id) "
        "WHERE marketo_program_id IS NOT NULL"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS uq_event_marketo_program_id")
