"""Attendee consent: immutable notices, event modes, and lead evidence (spec CON-1–CON-3).

Expand step: the replacement CHECK still accepts `explicit_toggle`, because a build from before
this revision can keep serving during a deploy and still writes it. New code never writes it,
and read paths treat (`explicit_toggle`, `not_asked`) as (`legacy_toggle`, `granted`). A later
revision drops the value once no old build can run.

The backfill invents no evidence: toggled rows become granted/legacy_toggle (the rep attested),
everything else is not_asked. Downgrading maps legacy_toggle back. It refuses when a lead holds
a decision that would not survive the round trip: any new method, or a pending legacy toggle,
which a second upgrade would turn into a grant.

Revision ID: 0019
Revises: 0018
"""

from alembic import op

revision = "0019"
down_revision = "0018"
branch_labels = None
depends_on = None

_NEW_METHODS = (
    "'attendee_screen','attendee_screen_later','duplicate_capture_declined','admin_declined'"
)


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE consent_notice (
            id UUID PRIMARY KEY,
            region_key VARCHAR(24) NOT NULL
                CHECK (region_key ~ '^[a-z0-9]+(-[a-z0-9]+)*$'),
            title VARCHAR(120) NOT NULL,
            body VARCHAR(4000) NOT NULL,
            agree_label VARCHAR(200) NOT NULL,
            privacy_url VARCHAR(2048) NOT NULL CHECK (privacy_url LIKE 'https://%'),
            version VARCHAR(40) NOT NULL,
            privacy_notice_version VARCHAR(40) NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            created_by UUID NOT NULL REFERENCES app_user(id),
            retired_at TIMESTAMPTZ,
            CONSTRAINT consent_notice_region_version UNIQUE (region_key, version)
        )
        """
    )
    # A lead or an export may name any notice forever, so the text it showed can never change
    # or disappear: the only permitted write is setting retired_at once.
    op.execute(
        """
        CREATE FUNCTION consent_notice_immutable() RETURNS trigger AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'consent notices are never deleted';
            END IF;
            IF OLD.retired_at IS NOT NULL
               OR (to_jsonb(NEW) - 'retired_at') IS DISTINCT FROM (to_jsonb(OLD) - 'retired_at')
            THEN
                RAISE EXCEPTION 'consent notices are immutable except for retirement';
            END IF;
            RETURN NEW;
        END
        $$ LANGUAGE plpgsql
        """
    )
    op.execute(
        "CREATE TRIGGER consent_notice_immutable BEFORE UPDATE OR DELETE ON consent_notice "
        "FOR EACH ROW EXECUTE FUNCTION consent_notice_immutable()"
    )
    op.execute(
        """
        CREATE TABLE event_consent_notice (
            event_id UUID NOT NULL REFERENCES event(id) ON DELETE CASCADE,
            notice_id UUID NOT NULL REFERENCES consent_notice(id),
            sort_order INTEGER NOT NULL,
            PRIMARY KEY (event_id, notice_id),
            CONSTRAINT event_consent_notice_order UNIQUE (event_id, sort_order)
        )
        """
    )
    op.execute(
        "ALTER TABLE event ADD COLUMN consent_mode VARCHAR(20) NOT NULL DEFAULT 'event_default' "
        "CHECK (consent_mode IN ('event_default','attendee_opt_in'))"
    )
    op.execute(
        """
        ALTER TABLE lead
          DROP CONSTRAINT lead_consent_method_check,
          ALTER COLUMN consent_method TYPE VARCHAR(32),
          ADD COLUMN consent_decision VARCHAR(12) NOT NULL DEFAULT 'not_asked'
            CHECK (consent_decision IN ('not_asked','pending','granted','declined')),
          ADD COLUMN consent_notice_id UUID REFERENCES consent_notice(id),
          ADD COLUMN consent_decided_by UUID REFERENCES app_user(id),
          ADD COLUMN consent_recorded_at TIMESTAMPTZ
        """
    )
    op.execute(
        f"""
        ALTER TABLE lead ADD CONSTRAINT lead_consent_method_check
        CHECK (consent_method IN ('event_default','legacy_toggle',{_NEW_METHODS},
                                  'explicit_toggle'))
        """
    )
    op.execute(
        "UPDATE lead SET consent_decision = 'granted', consent_method = 'legacy_toggle' "
        "WHERE consent_method = 'explicit_toggle'"
    )
    op.execute("CREATE INDEX ix_lead_event_email_lower ON lead (event_id, lower(email))")
    op.execute(
        "CREATE INDEX ix_lead_declined_email ON lead (lower(email)) "
        "WHERE consent_decision = 'declined'"
    )


def downgrade() -> None:
    op.execute(
        f"""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM lead
                WHERE (consent_method, consent_decision) NOT IN (
                    ('event_default', 'not_asked'),
                    ('legacy_toggle', 'granted'),
                    ('explicit_toggle', 'not_asked')
                )
            ) THEN
                RAISE EXCEPTION 'leads hold consent evidence that 0018 cannot represent';
            END IF;
        END
        $$
        """
    )
    op.execute(
        "UPDATE lead SET consent_method = 'explicit_toggle' WHERE consent_method = 'legacy_toggle'"
    )
    op.execute("DROP INDEX ix_lead_declined_email")
    op.execute("DROP INDEX ix_lead_event_email_lower")
    op.execute(
        """
        ALTER TABLE lead
          DROP CONSTRAINT lead_consent_method_check,
          DROP COLUMN consent_recorded_at,
          DROP COLUMN consent_decided_by,
          DROP COLUMN consent_notice_id,
          DROP COLUMN consent_decision,
          ALTER COLUMN consent_method TYPE VARCHAR(20),
          ADD CONSTRAINT lead_consent_method_check
            CHECK (consent_method IN ('event_default','explicit_toggle'))
        """
    )
    op.execute("ALTER TABLE event DROP COLUMN consent_mode")
    op.execute("DROP TABLE event_consent_notice")
    op.execute("DROP TABLE consent_notice")
    op.execute("DROP FUNCTION consent_notice_immutable()")
