"""Marketo config errors pause the event instead of failing every lead (spec MKT-4 amendment).

A new hold reason, `marketo_config`: the event's rows wait in it while Marketo refuses the
event's program or member status. `event.marketo_config_failed_at` records when the push met
such an error; a passing Check clears it and the rows queue again. Rows that a config error
already failed stay failed here: the event's next passing Check releases them.

The downgrade fails the held rows, as the code before this revision did on the error.

Revision ID: 0026
Revises: 0025
"""

from alembic import op

revision = "0026"
down_revision = "0025"
branch_labels = None
depends_on = None

_HOLD_REASONS = (
    "'no_email','consent','consent_pending','consent_not_asked','consent_declined',"
    "'consent_declined_group','review','extraction_pending','duplicate','marketo_suppressed',"
    "'marketo_ambiguous','marketo_person_collision','marketo_email_conflict',"
    "'connection_changed','disabled'"
)


def _hold_reasons(values: str) -> None:
    op.execute(
        "ALTER TABLE marketo_sync DROP CONSTRAINT marketo_sync_hold_reason_check, "
        f"ADD CONSTRAINT marketo_sync_hold_reason_check CHECK (hold_reason IN ({values}))"
    )


def upgrade() -> None:
    op.execute("ALTER TABLE event ADD COLUMN marketo_config_failed_at TIMESTAMPTZ")
    _hold_reasons(_HOLD_REASONS + ",'marketo_config'")


def downgrade() -> None:
    op.execute(
        "UPDATE marketo_sync SET state = 'failed', hold_reason = NULL, updated_at = now() "
        "WHERE hold_reason = 'marketo_config'"
    )
    _hold_reasons(_HOLD_REASONS)
    op.execute("ALTER TABLE event DROP COLUMN marketo_config_failed_at")
