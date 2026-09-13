"""Durable photo retention and cleanup, including abandoned uploads."""

from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE capture_image (
            object_key VARCHAR(300) PRIMARY KEY,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            upload_expires_at TIMESTAMPTZ NOT NULL DEFAULT (now() + interval '7 days'),
            delete_after TIMESTAMPTZ,
            deletion_started_at TIMESTAMPTZ,
            deleted_at TIMESTAMPTZ
        )
    """)
    op.execute("CREATE INDEX ix_capture_image_delete_after ON capture_image(delete_after)")
    op.execute("""
        INSERT INTO capture_image(object_key)
        SELECT DISTINCT image_object_key FROM lead WHERE image_object_key IS NOT NULL
    """)


def downgrade() -> None:
    op.execute("DROP TABLE capture_image")
