"""Opaque browser sessions and expiring browser-bound sign-in transactions.

Revision ID: 0011
Revises: 0010
"""
from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE web_session (
            id UUID PRIMARY KEY,
            user_id UUID NOT NULL REFERENCES app_user(id) ON DELETE CASCADE,
            token_hash VARCHAR(64) NOT NULL UNIQUE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            idle_expires_at TIMESTAMPTZ NOT NULL,
            absolute_expires_at TIMESTAMPTZ NOT NULL,
            revoked_at TIMESTAMPTZ
        )
    """)
    op.execute("CREATE INDEX web_session_user ON web_session (user_id)")
    op.execute("CREATE INDEX web_session_expiry ON web_session (idle_expires_at)")
    op.execute("""
        CREATE TABLE web_auth_transaction (
            id UUID PRIMARY KEY,
            token_hash VARCHAR(64) NOT NULL UNIQUE,
            purpose VARCHAR(16) NOT NULL CHECK (purpose IN ('login', 'oidc', 'email')),
            encrypted_payload TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            expires_at TIMESTAMPTZ NOT NULL
        )
    """)
    op.execute("CREATE INDEX web_auth_transaction_expiry ON web_auth_transaction (expires_at)")


def downgrade() -> None:
    op.execute("DROP TABLE web_auth_transaction")
    op.execute("DROP TABLE web_session")
