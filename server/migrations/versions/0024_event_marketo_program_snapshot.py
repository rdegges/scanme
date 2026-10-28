"""The event's Marketo program as the last passing Check saw it.

Six nullable columns on `event`: the program's name, type, channel, and URL, and the SFDC
campaign it is linked to. A passing Check writes them; a new program id clears them. They keep
the event's program name when the program cache drops the program. Many Marketo event programs
have no SFDC campaign yet, so those two stay NULL.

Revision ID: 0024
Revises: 0023
"""

from alembic import op

revision = "0024"
down_revision = "0023"
branch_labels = None
depends_on = None

_COLUMNS = (
    "marketo_program_name",
    "marketo_program_type",
    "marketo_program_channel",
    "marketo_program_url",
    "marketo_sfdc_campaign_id",
    "marketo_sfdc_campaign_name",
)


def upgrade() -> None:
    op.execute(
        "ALTER TABLE event " + ", ".join(f"ADD COLUMN {column} TEXT" for column in _COLUMNS)
    )


def downgrade() -> None:
    op.execute("ALTER TABLE event " + ", ".join(f"DROP COLUMN {column}" for column in _COLUMNS))
