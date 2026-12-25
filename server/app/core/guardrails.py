"""Boot checks. The API lifespan runs `check_production_runtime`; the worker's arq
`on_startup` runs `check_worker_runtime`.

The worker, Alembic env, and seed script import `settings` too; a check that ran at import
would crash-loop them for a misconfiguration only the API can act on. Here a failing check
refuses to start the API, the platform's health check never turns green, and the deploy is
rolled back before it serves a request. The worker check covers only the integrations both
processes use (`integration_violations`): the deployment gives the worker no JWT secret and no
sign-in settings, so the API's checks would refuse every hosted worker.

What green proves: the values below are set to non-default, non-development values, no
hosted process runs the Marketo stub or any enrichment provider, a live Marketo client has its
credentials and a base URL that parses as https with a host and no credentials, query, or
fragment, an enrichment provider has a daily attempt cap of zero or more, and a set
ALERT_WEBHOOK_URL parses as https with a host. It does not prove that S3, Anthropic, Marketo,
Sumble, the identity provider, or the alert webhook work.
"""

from __future__ import annotations

import httpx

from app.config import Settings

DEFAULT_JWT_SECRET = "dev-secret-change-me"
MIN_JWT_SECRET_LENGTH = 32


def production_violations(s: Settings) -> list[str]:
    problems: list[str] = []
    if s.jwt_secret == DEFAULT_JWT_SECRET or len(s.jwt_secret) < MIN_JWT_SECRET_LENGTH:
        problems.append(
            f"JWT_SECRET must be a random value of at least {MIN_JWT_SECRET_LENGTH} characters"
        )
    if s.auth_dev_bypass:
        problems.append("AUTH_DEV_BYPASS must be off in production")
    if s.email_provider in {"console", "memory"}:
        problems.append(
            f"EMAIL_PROVIDER={s.email_provider} cannot deliver sign-in codes; use smtp or disabled"
        )
    if s.email_provider == "smtp" and not s.smtp_host.strip():
        problems.append("EMAIL_PROVIDER=smtp needs SMTP_HOST")
    if not [d for d in s.allowed_email_domains.split(",") if d.strip()]:
        problems.append("ALLOWED_EMAIL_DOMAINS must list at least one domain")
    if not (s.email_otp_enabled or s.oidc_enabled):
        problems.append("no sign-in method: set EMAIL_PROVIDER or OIDC_ISSUER + OIDC_CLIENT_ID")
    return problems


def is_hosted(s: Settings) -> bool:
    """Hosted means ENVIRONMENT is production or staging, and nothing else."""
    return s.is_production or s.environment == "staging"


def live_marketo_problems(s: Settings) -> list[str]:
    """What the live Marketo client needs; the client's constructor checks the same. A pass
    proves that the three settings are set and that the base URL parses as https with a host
    and no credentials, query, or fragment, so every request the client builds can pass its
    URL hook. It does not prove that the host is a Marketo instance or that it answers."""
    missing = [
        name.upper()
        for name in ("marketo_base_url", "marketo_client_id", "marketo_client_secret")
        if not getattr(s, name).strip()
    ]
    if missing:
        return ["MARKETO_PROVIDER=live needs " + ", ".join(missing)]
    try:
        url = httpx.URL(s.marketo_base_url.strip())
    except (httpx.InvalidURL, ValueError):
        url = None
    # The token request carries the client secret, so the scheme must be https. Userinfo would
    # trip the client's URL hook on every request; a query or fragment would corrupt each path.
    if (
        url is None
        or url.scheme != "https"
        or not url.host
        or url.userinfo
        or url.query
        or url.fragment
    ):
        return [
            "MARKETO_BASE_URL must be an https:// URL with a host and no credentials, query "
            "or fragment"
        ]
    return []


def enrichment_key_problems(s: Settings) -> list[str]:
    """What a real enrichment provider needs, in every environment: `waterfall` both keys,
    `sumble` the Sumble key. A pass proves only that the keys are set, not that they work."""
    needs = {
        "waterfall": ("sumble_api_key", "anthropic_api_key"),
        "sumble": ("sumble_api_key",),
    }.get(s.enrichment_provider, ())
    missing = [name.upper() for name in needs if not getattr(s, name).strip()]
    if missing:
        return [f"ENRICHMENT_PROVIDER={s.enrichment_provider} needs " + ", ".join(missing)]
    return []


def integration_violations(s: Settings) -> list[str]:
    """Checks for integrations the API and the worker share (spec MKT-1)."""
    problems: list[str] = []
    if s.marketo_provider == "live":
        problems += live_marketo_problems(s)
    elif s.marketo_provider == "stub" and is_hosted(s):
        problems.append("MARKETO_PROVIDER=stub is for tests and local development; use disabled")
    # The extraction stub answers every photo with the same canned contact, so a hosted
    # deployment that set it by mistake would store fake leads instead of reading badges.
    if (s.extraction_provider or "").strip().lower() == "stub" and is_hosted(s):
        problems.append(
            "EXTRACTION_PROVIDER=stub is for tests and local development; use claude or disabled"
        )
    problems += enrichment_key_problems(s)
    if s.alert_webhook_url.strip():
        # The URL is a credential: the message never repeats it.
        try:
            hook = httpx.URL(s.alert_webhook_url.strip())
        except (httpx.InvalidURL, ValueError):
            hook = None
        if hook is None or hook.scheme != "https" or not hook.host:
            problems.append("ALERT_WEBHOOK_URL must be an https:// URL with a host")
    # Enrichment sends attendee names to Sumble and Anthropic; hosted use waits on the data
    # processing review (spec ENR-1 U4), so every hosted process refuses it.
    if s.enrichment_provider != "disabled" and is_hosted(s):
        problems.append(
            f"ENRICHMENT_PROVIDER={s.enrichment_provider} is refused in hosted and production "
            "deployments until the data processing review (spec ENR-1 U4) closes; use disabled"
        )
    # The cap is the one bound on how many lookups a day can start (spec ENR-2): the API queues
    # jobs and the worker runs them, so both refuse to start without one.
    if s.enrichment_provider != "disabled":
        if s.enrichment_daily_cap is None:
            problems.append(
                f"ENRICHMENT_PROVIDER={s.enrichment_provider} needs ENRICHMENT_DAILY_CAP "
                "(provider attempts per UTC day; 0 pauses lookups)"
            )
        elif s.enrichment_daily_cap < 0:
            problems.append("ENRICHMENT_DAILY_CAP must be 0 or more")
    return problems


def check_production_runtime(s: Settings) -> None:
    """Raise if this process must not serve production traffic with its current settings."""
    from app.core.web_sessions import configuration_problems

    problems = configuration_problems(s) + integration_violations(s)
    if is_hosted(s):
        problems += production_violations(s)
        if s.admin_portal_enabled and not s.admin_base_url.startswith("https://"):
            problems.append("hosted ADMIN_BASE_URL must use HTTPS")
    if problems:
        raise RuntimeError("refusing to start in production:\n  - " + "\n  - ".join(problems))


def check_worker_runtime(s: Settings) -> None:
    """Raise if the worker must not start: the integration checks only, never the JWT or portal
    checks (the worker mints no tokens and serves no pages)."""
    problems = integration_violations(s)
    if problems:
        raise RuntimeError("refusing to start the worker:\n  - " + "\n  - ".join(problems))
