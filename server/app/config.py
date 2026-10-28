import os
import re
from functools import lru_cache

import httpx
from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

EMAIL_PROVIDERS = frozenset({"console", "smtp", "memory", "disabled"})
ENVIRONMENTS = frozenset({"development", "test", "staging", "production"})
MARKETO_PROVIDERS = frozenset({"disabled", "stub", "live"})
MARKETO_SYNC_INTERVALS = (5, 10, 15, 20, 30, 60)
ENRICHMENT_PROVIDERS = frozenset({"disabled", "stub", "waterfall", "sumble"})


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    environment: str = "development"

    # Database / cache
    database_url: str = "postgresql+asyncpg://scanme:scanme@localhost:5432/scanme"
    # Admin/migration role (a superuser locally; the owner role). Falls back to
    # database_url when unset (e.g. Render, where one role owns + runs the app).
    admin_database_url: str = ""
    redis_url: str = "redis://localhost:6379/0"

    # Auth / tokens
    jwt_secret: str = "dev-secret-change-me"
    jwt_algorithm: str = "HS256"
    access_token_ttl_seconds: int = 15 * 60
    refresh_token_ttl_seconds: int = 60 * 60 * 24 * 60
    refresh_grace_seconds: int = 60
    otp_ttl_seconds: int = 10 * 60
    otp_max_attempts: int = 5
    # Min seconds between OTP requests for the same email — throttles email bombing (B7).
    otp_resend_interval_seconds: int = 60

    # OpenID Connect single sign-on (Okta, Entra ID, Google Workspace, ...). Set the issuer
    # and the client id of a NATIVE / public app that uses Authorization Code + PKCE (no client
    # secret). Empty issuer = SSO off. Everything else comes from the issuer's discovery document.
    oidc_issuer: str = ""
    oidc_client_id: str = ""
    oidc_redirect_uri: str = "scanme://oidc/callback"

    # Browser registration is explicit and never replaces the native client/callback.
    admin_portal_enabled: bool = True
    # Photo objects measured per worker run (every 10 minutes); 50 keeps a 7-day refresh cycle
    # for roughly 50,000 photos. Raise it for a larger archive.
    storage_measure_batch: int = 50
    admin_base_url: str = "http://localhost:8000"
    web_oidc_client_id: str = ""
    web_oidc_redirect_uri: str = ""
    web_oidc_client_secret: str = ""
    web_oidc_token_auth_method: str = "none"  # none | client_secret_basic | client_secret_post
    # How long administration activity rows (who changed what; never the contents) are kept
    # before the worker expires them in bounded batches. Operator policy; 90 days by default.
    admin_activity_retention_days: int = 90

    # Local development only: POST /v1/auth/dev signs in any (allowlisted) email with no code
    # and no identity provider. Ignored unless ENVIRONMENT is development or test, and refused
    # outright by the production boot check.
    auth_dev_bypass: bool = False

    # Email. "disabled" turns the one-time-code sign-in off entirely (a deployment that uses
    # only SSO); the /v1/auth/email/* routes then answer 404.
    email_provider: str = "console"  # console | smtp | memory | disabled
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    email_from: str = "scanme <no-reply@scanme.local>"

    # S3-compatible object storage for badge images. Empty endpoint = AWS S3 (the bucket's
    # regional virtual-hosted URL is built from S3_REGION; use a bucket name without dots); set
    # it for MinIO, R2, or any other S3-compatible store. The public endpoint is the one phones
    # upload to and defaults to the internal one.
    s3_endpoint_url: str = ""
    s3_public_endpoint_url: str = ""
    s3_region: str = "us-east-1"
    s3_bucket: str = "scanme-uploads"
    s3_access_key_id: str = "minioadmin"
    s3_secret_access_key: str = "minioadmin"
    upload_url_ttl_seconds: int = 300
    # Hard cap on a capture image (bytes). Enforced when the worker streams the object back
    # so a hostile/huge upload can't OOM the worker (B5).
    max_upload_bytes: int = 15 * 1024 * 1024

    # Shown as a link in the app's Settings screen when set (App Store 5.1.1(i)).
    privacy_policy_url: str = ""

    # Single-tenant deployment: the one company this instance serves. Surfaced via /me so the
    # client shows it without baking it into the app build.
    organization_name: str = "My Organization"

    # Who may sign in. Comma-separated email domains (e.g. "acme.com,acme.co.uk"); empty = open
    # (anyone who can receive the OTP can sign in). SET THIS for any internet-reachable deploy —
    # otherwise sign-in grants access to the company's lead data.
    allowed_email_domains: str = ""

    # AI extraction (Claude vision, server-side; M1 §15). The provider is swappable:
    # "claude" (real), "stub" (deterministic, for tests/dev), or "disabled". When "claude"
    # is selected but no API key is set (self-host without a key), extraction degrades
    # gracefully — the lead still syncs and is routed to needs_review for manual entry.
    extraction_provider: str = "claude"  # claude | stub | disabled
    anthropic_api_key: str = ""
    extraction_model_id: str = "claude-sonnet-4-6"
    extraction_highres_model_id: str = "claude-opus-4-8"
    # Calibrated against the labeled eval corpus (server/eval, 2026-06-25, claude-sonnet-4-6):
    # clean images score >=0.95 and a blurry/degraded card ~0.72, so 0.85 routes degraded
    # captures to needs_review while leaving good ones auto-accepted. Re-run the eval to re-tune
    # when the model id changes (M1 §15.5).
    extraction_confidence_threshold: float = 0.85
    extraction_max_tries: int = 3
    # A job stuck 'running' longer than this (worker killed/timed-out mid-flight) is
    # re-claimable so the lead isn't stranded; the ARQ job_timeout bounds a single attempt (B2).
    extraction_job_timeout_seconds: int = 120
    extraction_stale_running_seconds: int = 300
    # The worker sweeps every few minutes for jobs stuck 'queued' or 'running' longer than
    # extraction_stale_running_seconds and for jobs that failed only because no AI provider was
    # configured, once one is. Bounded per run so a backlog drains steadily.
    extraction_sweep_batch_size: int = 50

    # Marketo (lead pipeline spec MKT-1). "disabled" sends nothing. "stub" is an in-memory
    # client for tests and local development; hosted environments refuse it at boot. "live"
    # needs the base URL (https), client id, and secret. Empty field names are not sent.
    marketo_provider: str = "disabled"  # disabled | stub | live
    marketo_base_url: str = ""
    marketo_client_id: str = ""
    marketo_client_secret: str = ""
    marketo_field_conference_notes: str = ""
    marketo_field_list_upload_opt_in: str = ""
    # The push cuts Conference Notes to this many UTF-8 bytes so a long note still fits the
    # Marketo field and the CRM field it syncs to; the CSV keeps the notes whole.
    marketo_conference_notes_max_bytes: int = 30000
    marketo_max_tries: int = 5
    # A Marketo-side transient error (5xx, timeout, connection, 601/602) never fails a lead: it
    # waits a random time up to 30 s doubled per error in a row, never longer than this.
    marketo_max_backoff_seconds: int = 3600
    # Bounds three 30-second calls plus slack (MKT-3 creation lease).
    marketo_lease_seconds: int = 120
    # Call budgets (app.core.marketo_budget). Marketo allows 100 calls in any 20 seconds; the
    # window keeps each process under that. The daily budget is scanme's own cap on the
    # instance's shared daily quota: unset means no cap, and Marketo's 607 is the only stop.
    marketo_calls_per_20s: int = 80
    marketo_daily_call_budget: int | None = None
    # The program cache (app.core.marketo_assets) keeps only the programs in these folders and
    # up to 10 levels below them. Comma-separated Marketo folder ids; empty = every program.
    marketo_program_folder_ids: str = ""
    # The Marketo worker's tick (spec MKT-4): the eligibility sweep, then a sync run.
    marketo_sync_interval_seconds: int = 10
    # Marketo health (spec MKT-5 amendment): a lead that has waited this long for Marketo, or
    # any failed lead, makes the sync unhealthy. The portal banner and the alert both use it.
    marketo_health_max_age_minutes: int = 15
    # Optional Slack-compatible incoming webhook for the Marketo health alert, posted by the
    # extraction worker. A credential: never logged. Empty = no alert.
    alert_webhook_url: str = ""

    # Email enrichment for leads captured without one (lead pipeline spec ENR-1). "disabled"
    # sends nothing. "stub" is deterministic and offline. "waterfall" sends the first name, last
    # name, and company to Sumble people search and to Claude web research, and writes an email
    # only when both return the same mailbox; "sumble" is Sumble alone, and every answer is a
    # review candidate. Hosted environments refuse every value but disabled at boot.
    enrichment_provider: str = "disabled"  # disabled | stub | waterfall | sumble
    sumble_api_key: str = ""
    sumble_base_url: str = "https://api.sumble.com/v9"
    enrichment_model_id: str = "claude-opus-5-5"

    # Enrichment jobs (ENR-2). The daily cap is required whenever a provider is set: at most
    # this many provider attempts start per UTC day (0 pauses lookups). An email is written
    # only at or above the threshold. Attempts per job, and jobs running at once across every
    # worker process, are bounded too.
    enrichment_daily_cap: int | None = None
    enrichment_confidence_threshold: float = 0.90
    enrichment_max_tries: int = 3
    enrichment_concurrency: int = 2

    # Leaderboard scoring (§13). The quality-weighted score is the four-term expression
    #   score = w_scorable*scorable + w_notes*notes + w_hot*hot + w_custom*custom_fields
    # surfaced identically by /stats by_teammate and /leaderboard. Tunable per deploy so a
    # self-hoster can reweight without a release; ship the §13.1 defaults.
    leaderboard_weight_scorable: int = 1
    leaderboard_weight_notes: int = 2
    leaderboard_weight_hot: int = 3
    leaderboard_weight_custom: int = 2
    # Min leads a rep needs to qualify for the "Best Notes" category, so one perfect-note
    # lead can't top the note-rate board (§13.2).
    leaderboard_best_notes_min_leads: int = 3

    # This is a native, bearer-token API — no browser origin is involved, so ship no CORS
    # policy by default. Set explicit origins ONLY if a browser client is added; credentials
    # are enabled solely for configured origins (never with a "*" wildcard) (B8).
    cors_origins: list[str] = []

    @field_validator("environment")
    @classmethod
    def _known_environment(cls, v: str) -> str:
        v = v.strip().lower()
        if v == "prod":
            v = "production"
        if v not in ENVIRONMENTS:
            raise ValueError(f"ENVIRONMENT must be one of {sorted(ENVIRONMENTS)}, got {v!r}")
        return v

    @field_validator("admin_activity_retention_days")
    @classmethod
    def _positive_retention(cls, v: int) -> int:
        if v < 1:
            raise ValueError("ADMIN_ACTIVITY_RETENTION_DAYS must be at least 1")
        return v

    @field_validator("email_provider")
    @classmethod
    def _known_email_provider(cls, v: str) -> str:
        v = v.strip().lower()
        if v not in EMAIL_PROVIDERS:
            raise ValueError(f"EMAIL_PROVIDER must be one of {sorted(EMAIL_PROVIDERS)}, got {v!r}")
        return v

    @field_validator("marketo_provider")
    @classmethod
    def _known_marketo_provider(cls, v: str) -> str:
        # Empty is disabled: a blueprint or compose file passes an unset variable through as "".
        v = v.strip().lower() or "disabled"
        if v not in MARKETO_PROVIDERS:
            raise ValueError(
                f"MARKETO_PROVIDER must be one of {sorted(MARKETO_PROVIDERS)}, got {v!r}"
            )
        return v

    @field_validator("enrichment_provider")
    @classmethod
    def _known_enrichment_provider(cls, v: str) -> str:
        v = v.strip().lower() or "disabled"
        if v not in ENRICHMENT_PROVIDERS:
            raise ValueError(
                f"ENRICHMENT_PROVIDER must be one of {sorted(ENRICHMENT_PROVIDERS)}, got {v!r}"
            )
        return v

    @field_validator("sumble_base_url")
    @classmethod
    def _https_sumble_base_url(cls, v: str) -> str:
        # The API key rides on every request, so the scheme must be https. Userinfo, a query,
        # or a fragment would corrupt every path the client appends (as for MARKETO_BASE_URL).
        v = v.strip().rstrip("/")
        try:
            url = httpx.URL(v)
        except (httpx.InvalidURL, ValueError):
            url = None
        if (
            url is None
            or url.scheme != "https"
            or not url.host
            or url.userinfo
            or url.query
            or url.fragment
        ):
            raise ValueError(
                "SUMBLE_BASE_URL must be an https:// URL with a host and no credentials, query "
                "or fragment"
            )
        return v

    @field_validator("enrichment_daily_cap", mode="before")
    @classmethod
    def _blank_cap_is_unset(cls, v):
        # Compose passes an unset variable through as "": that is a missing cap, which the boot
        # check refuses when a provider is set, not a parse error.
        return None if isinstance(v, str) and not v.strip() else v

    @field_validator("enrichment_confidence_threshold")
    @classmethod
    def _unit_threshold(cls, v: float) -> float:
        # The approved contract writes an agreed address at 0.90 or more: the setting may raise
        # that bar, never lower it.
        if not 0.90 <= v <= 1:
            raise ValueError("ENRICHMENT_CONFIDENCE_THRESHOLD must be at least 0.90 and at most 1")
        return v

    @field_validator("enrichment_max_tries", "enrichment_concurrency")
    @classmethod
    def _positive_enrichment_bound(cls, v: int, info) -> int:
        if v < 1:
            raise ValueError(f"{info.field_name.upper()} must be at least 1")
        return v

    @field_validator("marketo_conference_notes_max_bytes")
    @classmethod
    def _bounded_notes_bytes(cls, v: int) -> int:
        if not 1 <= v <= 30000:
            raise ValueError(
                "MARKETO_CONFERENCE_NOTES_MAX_BYTES must be at least 1 and at most 30000"
            )
        return v

    @field_validator("marketo_max_tries", "marketo_lease_seconds")
    @classmethod
    def _positive_marketo_bound(cls, v: int, info) -> int:
        if v < 1:
            raise ValueError(f"{info.field_name.upper()} must be at least 1")
        # The worker sends only while its lease outlives one 30 s call after the last check
        # (MKT-1), so a lease of two calls leaves the check real time.
        if info.field_name == "marketo_lease_seconds" and v < 60:
            raise ValueError(
                "MARKETO_LEASE_SECONDS must be at least 60 (two 30-second Marketo calls)"
            )
        return v

    @field_validator("marketo_max_backoff_seconds")
    @classmethod
    def _marketo_max_backoff(cls, v: int) -> int:
        # At least the first wait, so the backoff grows at all; at most a day, so a value
        # typed in milliseconds is refused instead of parking every lead for weeks.
        if not 30 <= v <= 86400:
            raise ValueError("MARKETO_MAX_BACKOFF_SECONDS must be at least 30 and at most 86400")
        return v

    @field_validator("marketo_calls_per_20s")
    @classmethod
    def _marketo_window(cls, v: int) -> int:
        # A run stops when the window is spent, and the next one starts the event again with
        # its lookup. One event's push (a token, the lookup, the upserts, the membership) must
        # fit in one window, or its rows never get past the lookup.
        if not 10 <= v <= 100:
            raise ValueError("MARKETO_CALLS_PER_20S must be at least 10 and at most 100")
        return v

    @field_validator("marketo_daily_call_budget", mode="before")
    @classmethod
    def _blank_budget_is_unset(cls, v):
        # Compose and the blueprint pass an unset variable through as "": no daily budget.
        return None if isinstance(v, str) and not v.strip() else v

    @field_validator("marketo_daily_call_budget")
    @classmethod
    def _marketo_daily_budget(cls, v: int | None) -> int | None:
        if v is not None and v < 0:
            raise ValueError("MARKETO_DAILY_CALL_BUDGET must be 0 or more (empty = no budget)")
        return v

    @field_validator("marketo_health_max_age_minutes")
    @classmethod
    def _marketo_health_age(cls, v: int) -> int:
        if v < 1:
            raise ValueError("MARKETO_HEALTH_MAX_AGE_MINUTES must be at least 1")
        return v

    @field_validator("marketo_program_folder_ids")
    @classmethod
    def _folder_ids(cls, v: str) -> str:
        if not all(re.fullmatch(r"[0-9]+", p.strip()) and int(p) > 0 for p in _parts(v)):
            raise ValueError(
                "MARKETO_PROGRAM_FOLDER_IDS must be Marketo folder ids separated by commas, "
                "or empty"
            )
        return v

    @property
    def marketo_program_folders(self) -> tuple[int, ...]:
        """The configured folder ids, each once, in order; () means every program."""
        return tuple(dict.fromkeys(int(p) for p in _parts(self.marketo_program_folder_ids)))

    @field_validator("marketo_sync_interval_seconds")
    @classmethod
    def _marketo_interval(cls, v: int) -> int:
        # A divisor of 60, so the ticks fall on the same seconds of every minute (an arq cron
        # second set), evenly spaced.
        if v not in MARKETO_SYNC_INTERVALS:
            raise ValueError(
                f"MARKETO_SYNC_INTERVAL_SECONDS must be one of {list(MARKETO_SYNC_INTERVALS)}"
            )
        return v

    @property
    def s3_internal_endpoint(self) -> str | None:
        return self.s3_endpoint_url.strip() or None

    @property
    def s3_public_endpoint(self) -> str | None:
        return self.s3_public_endpoint_url.strip() or self.s3_internal_endpoint

    @property
    def email_otp_enabled(self) -> bool:
        return self.email_provider != "disabled"

    @property
    def oidc_enabled(self) -> bool:
        return bool(self.oidc_issuer.strip() and self.oidc_client_id.strip())

    @property
    def web_oidc_enabled(self) -> bool:
        return bool(self.oidc_issuer.strip() and self.web_oidc_client_id.strip())

    @property
    def dev_bypass_enabled(self) -> bool:
        """On only in development/test, and never on a managed platform: Render sets RENDER=true
        on every service, so a deploy that forgot ENVIRONMENT still cannot expose the bypass."""
        if os.environ.get("RENDER"):
            return False
        return self.auth_dev_bypass and self.environment in {"development", "test"}

    @staticmethod
    def _to_asyncpg(url: str) -> str:
        """Render hands out `postgresql://` / `postgres://`; asyncpg needs the +asyncpg driver."""
        if url.startswith(("postgresql+asyncpg://", "postgres+asyncpg://")):
            return url.replace("postgres+asyncpg://", "postgresql+asyncpg://", 1)
        if url.startswith("postgresql://"):
            return "postgresql+asyncpg://" + url[len("postgresql://") :]
        if url.startswith("postgres://"):
            return "postgresql+asyncpg://" + url[len("postgres://") :]
        return url

    @property
    def sqlalchemy_url(self) -> str:
        return self._to_asyncpg(self.database_url)

    @property
    def admin_sqlalchemy_url(self) -> str:
        return self._to_asyncpg(self.admin_database_url or self.database_url)

    @property
    def is_production(self) -> bool:
        return self.environment == "production"


def _parts(value: str) -> list[str]:
    return [part.strip() for part in value.split(",") if part.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
