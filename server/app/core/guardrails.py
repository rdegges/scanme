"""Production boot checks. Called from the API lifespan only.

The worker, Alembic env, and seed script import `settings` too; a check that ran at import
would crash-loop them for a misconfiguration only the API can act on. Here a failing check
refuses to start the API, the platform's health check never turns green, and the deploy is
rolled back before it serves a request.

What green proves: the values below are set to non-default, non-development values.
It does not prove that S3, Anthropic, or the identity provider work.
"""

from __future__ import annotations

import os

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


def check_production_runtime(s: Settings) -> None:
    """Raise if this process must not serve production traffic with its current settings."""
    # A hosted deployment that forgot ENVIRONMENT must not quietly use local defaults.
    from app.core.web_sessions import configuration_problems

    problems = configuration_problems(s)
    if s.is_production or s.environment == "staging" or os.environ.get("RENDER"):
        problems += production_violations(s)
        if s.admin_portal_enabled and not s.admin_base_url.startswith("https://"):
            problems.append("hosted ADMIN_BASE_URL must use HTTPS")
    if problems:
        raise RuntimeError("refusing to start in production:\n  - " + "\n  - ".join(problems))
