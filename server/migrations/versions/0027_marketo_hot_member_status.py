"""Each lead syncs at its own member status; hot leads get the hot status (spec MKT-4
amendment).

`event.marketo_hot_member_status` (NULL: hot leads get the event's member status, as before).
`marketo_sync.sent_program_id` and `sent_member_status`: the program and status of the row's
last live membership call, so a run sends a membership call only when the lead's status is not
the one sent. `marketo_sync.kept_member_status`: the hot status that Marketo applied in that
program, which the row never goes below. A new membership outcome, `kept`: the lead is no
longer hot, and Marketo keeps the hot status it has (no downgrade).

The backfill trusts only rows whose membership finished, live, at the event's current config
generation: then the event's program and status are what was sent. Every other row stays NULL,
and its next run makes the membership call. No row has a hot status yet, so
`kept_member_status` stays NULL.

The downgrade turns `kept` into `applied`: the code before this revision knows no other outcome
for a synced row whose status Marketo has.

Revision ID: 0027
Revises: 0026
"""

from alembic import op

revision = "0027"
down_revision = "0026"
branch_labels = None
depends_on = None

_OUTCOMES = "'applied','already_at_or_past','failed'"


def _outcomes(values: str) -> None:
    op.execute(
        "ALTER TABLE marketo_sync DROP CONSTRAINT marketo_sync_membership_outcome_check, "
        "ADD CONSTRAINT marketo_sync_membership_outcome_check "
        f"CHECK (membership_outcome IN ({values}))"
    )


def upgrade() -> None:
    op.execute("ALTER TABLE event ADD COLUMN marketo_hot_member_status VARCHAR(80)")
    op.execute(
        "ALTER TABLE marketo_sync ADD COLUMN sent_program_id INTEGER, "
        "ADD COLUMN sent_member_status VARCHAR(80), ADD COLUMN kept_member_status VARCHAR(80)"
    )
    _outcomes(_OUTCOMES + ",'kept'")
    op.execute(
        "UPDATE marketo_sync s SET sent_program_id = e.marketo_program_id, "
        "sent_member_status = e.marketo_member_status "
        "FROM event e WHERE e.id = s.event_id AND s.phase = 'complete' "
        "AND s.sent_mode = 'live' AND s.target_generation = e.marketo_config_generation"
    )


def downgrade() -> None:
    op.execute(
        "UPDATE marketo_sync SET membership_outcome = 'applied' WHERE membership_outcome = 'kept'"
    )
    _outcomes(_OUTCOMES)
    op.execute(
        "ALTER TABLE marketo_sync DROP COLUMN kept_member_status, "
        "DROP COLUMN sent_member_status, DROP COLUMN sent_program_id"
    )
    op.execute("ALTER TABLE event DROP COLUMN marketo_hot_member_status")
