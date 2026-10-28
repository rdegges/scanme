"""Marketo-side transient errors are retried forever (spec MKT-4 amendment).

Two columns on `marketo_sync`: `retries`, the Marketo-side transient errors (5xx, timeout,
connection, 601, 602) a row has had in a row, which sets its backoff; and `queued_at`, when the
row last started to wait in `queued`, so the health check ages a row queued again from then
(NULL: from `created_at`, as before).

Rows that such an error already failed under the old attempts bound queue again, once: their
`last_error` is exactly the fixed message of one of those codes, so no other failure is sent
again. A failed outcome they carry is retired with them, or a hold that comes and goes would
fail them again. The messages are copied here, not imported: a migration must not change with
the code.

Revision ID: 0025
Revises: 0024
"""

from alembic import op

revision = "0025"
down_revision = "0024"
branch_labels = None
depends_on = None

# str(MarketoError(code)) for http_5xx, connection, timeout, 601 and 602.
TRANSIENT_ERRORS = (
    "Marketo http_5xx: Marketo server error",
    "Marketo connection: could not reach Marketo",
    "Marketo timeout: Marketo did not answer in time",
    "Marketo 601: access token invalid",
    "Marketo 602: access token expired",
)
# Postgres evaluates every SET expression against the old row, so each code reads the old
# outcome.
REQUEUE = (
    "UPDATE marketo_sync SET state = 'queued', attempts = 0, retries = 0, "
    "next_attempt_at = now(), queued_at = now(), updated_at = now(), "
    "upsert_outcome = CASE WHEN upsert_outcome = 'failed' THEN NULL ELSE upsert_outcome END, "
    "upsert_code = CASE WHEN upsert_outcome = 'failed' THEN NULL ELSE upsert_code END, "
    "membership_outcome = CASE WHEN membership_outcome = 'failed' THEN NULL "
    "ELSE membership_outcome END, "
    "membership_code = CASE WHEN membership_outcome = 'failed' THEN NULL "
    "ELSE membership_code END "
    "WHERE state = 'failed' AND last_error IN ("
    + ", ".join(f"'{message}'" for message in TRANSIENT_ERRORS)
    + ")"
)


def upgrade() -> None:
    op.execute(
        "ALTER TABLE marketo_sync "
        "ADD COLUMN retries INTEGER NOT NULL DEFAULT 0 CHECK (retries >= 0), "
        "ADD COLUMN queued_at TIMESTAMPTZ"
    )
    op.execute(REQUEUE)


def downgrade() -> None:
    op.execute("ALTER TABLE marketo_sync DROP COLUMN retries, DROP COLUMN queued_at")
