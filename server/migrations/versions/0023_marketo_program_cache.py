"""The Marketo program and channel cache, and its refresh state (app.core.marketo_assets).

`marketo_program` and `marketo_channel` hold program metadata and channel statuses per Marketo
connection, no personal data. `marketo_program.listed_at` is set only when a refresh keeps the
program from Browse; a program that only a Check stored has none. `marketo_program_refresh` holds one row per connection: the run
in progress (where it resumes), the last complete run, and the lease that keeps two runs apart.
Every row goes with its connection.

Revision ID: 0023
Revises: 0022
"""

from alembic import op

revision = "0023"
down_revision = "0022"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE marketo_program (
            connection_id UUID NOT NULL REFERENCES marketo_connection(id) ON DELETE CASCADE,
            program_id INTEGER NOT NULL CHECK (program_id > 0),
            name TEXT NOT NULL,
            type TEXT NOT NULL,
            channel TEXT NOT NULL,
            status TEXT,
            folder_id INTEGER NOT NULL,
            folder_path TEXT,
            url TEXT,
            sfdc_id TEXT,
            sfdc_name TEXT,
            updated_at TIMESTAMPTZ,
            fetched_at TIMESTAMPTZ NOT NULL,
            listed_at TIMESTAMPTZ,
            PRIMARY KEY (connection_id, program_id)
        )
        """
    )
    op.execute(
        """
        CREATE TABLE marketo_channel (
            connection_id UUID NOT NULL REFERENCES marketo_connection(id) ON DELETE CASCADE,
            name TEXT NOT NULL,
            statuses JSONB NOT NULL CHECK (jsonb_typeof(statuses) = 'array'),
            fetched_at TIMESTAMPTZ NOT NULL,
            PRIMARY KEY (connection_id, name)
        )
        """
    )
    op.execute(
        """
        CREATE TABLE marketo_program_refresh (
            connection_id UUID PRIMARY KEY
                REFERENCES marketo_connection(id) ON DELETE CASCADE,
            folders TEXT NOT NULL DEFAULT '',
            lease_token UUID,
            lease_until TIMESTAMPTZ,
            run_started_at TIMESTAMPTZ,
            next_offset INTEGER NOT NULL DEFAULT 0 CHECK (next_offset >= 0),
            run_outside INTEGER NOT NULL DEFAULT 0 CHECK (run_outside >= 0),
            refreshed_at TIMESTAMPTZ,
            outside INTEGER CHECK (outside >= 0),
            stop VARCHAR(40),
            stopped_at TIMESTAMPTZ,
            failures INTEGER NOT NULL DEFAULT 0 CHECK (failures >= 0)
        )
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE marketo_program_refresh")
    op.execute("DROP TABLE marketo_channel")
    op.execute("DROP TABLE marketo_program")
