"""Marketo call usage: requests reserved per budget day, for the optional daily call budget.

`marketo_call_usage` counts the Marketo requests scanme reserved on one day. The day starts at
00:00 UTC-06:00, when Marketo resets its daily quota. Rows are written only while
MARKETO_DAILY_CALL_BUDGET is set; every process reserves one unit before each request.

Revision ID: 0022
Revises: 0021
"""

from alembic import op

revision = "0022"
down_revision = "0021"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE marketo_call_usage (
            day DATE PRIMARY KEY,
            used INTEGER NOT NULL DEFAULT 0 CHECK (used >= 0)
        )
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE marketo_call_usage")
