"""The local dev bypass and the production boot checks that keep it, and other development
defaults, out of a production deployment."""

from pathlib import Path

import pytest
from pydantic import ValidationError

from app.config import Settings, settings
from app.core.guardrails import check_production_runtime, production_violations
from tests.helpers import auth

ROOT = Path(__file__).resolve().parents[1]


def _prod(**over) -> Settings:
    base = {
        "environment": "production",
        "jwt_secret": "x" * 40,
        "auth_dev_bypass": False,
        "email_provider": "smtp",
        "smtp_host": "smtp.example.com",
        "allowed_email_domains": "example.com",
        "oidc_issuer": "",
        "oidc_client_id": "",
    }
    base.update(over)
    return Settings(_env_file=None, **base)


def test_good_production_config_passes():
    assert production_violations(_prod()) == []
    check_production_runtime(_prod())  # does not raise


@pytest.mark.parametrize(
    ("over", "needle"),
    [
        ({"jwt_secret": "dev-secret-change-me"}, "JWT_SECRET"),
        ({"jwt_secret": "short"}, "JWT_SECRET"),
        ({"auth_dev_bypass": True}, "AUTH_DEV_BYPASS"),
        ({"email_provider": "console"}, "EMAIL_PROVIDER=console"),
        ({"email_provider": "memory"}, "EMAIL_PROVIDER=memory"),
        ({"smtp_host": ""}, "SMTP_HOST"),
        ({"allowed_email_domains": " , "}, "ALLOWED_EMAIL_DOMAINS"),
        ({"email_provider": "disabled"}, "no sign-in method"),
    ],
)
def test_each_violation_is_named(over, needle):
    problems = production_violations(_prod(**over))
    assert any(needle in p for p in problems), problems
    with pytest.raises(RuntimeError, match=needle):
        check_production_runtime(_prod(**over))


def test_sso_only_production_is_valid():
    s = _prod(email_provider="disabled", oidc_issuer="https://idp.example.com", oidc_client_id="c")
    assert production_violations(s) == []


def test_all_violations_are_reported_together():
    s = _prod(jwt_secret="short", auth_dev_bypass=True, email_provider="console")
    assert len(production_violations(s)) == 3


def test_checks_are_skipped_outside_production():
    s = Settings(_env_file=None, environment="development", auth_dev_bypass=True)
    check_production_runtime(s)  # does not raise


def test_render_missing_environment_still_fails_closed(monkeypatch):
    monkeypatch.setenv("RENDER", "true")
    with pytest.raises(RuntimeError, match="JWT_SECRET"):
        check_production_runtime(Settings(_env_file=None, jwt_secret="dev-secret-change-me"))


def test_staging_uses_production_guardrails():
    with pytest.raises(RuntimeError, match="JWT_SECRET"):
        check_production_runtime(_prod(environment="staging", jwt_secret="short"))


def test_prod_alias_and_unknown_environment(monkeypatch):
    assert Settings(_env_file=None, environment="Prod").environment == "production"
    with pytest.raises(ValidationError, match="ENVIRONMENT"):
        Settings(_env_file=None, environment="produktion")


def test_bypass_is_off_by_default_without_any_env(monkeypatch):
    # The real default, not conftest's forced value.
    monkeypatch.delenv("AUTH_DEV_BYPASS", raising=False)
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    s = Settings(_env_file=None)
    assert s.auth_dev_bypass is False
    assert s.dev_bypass_enabled is False


def test_bypass_never_enabled_on_a_managed_platform(monkeypatch):
    monkeypatch.setenv("RENDER", "true")
    s = Settings(_env_file=None, environment="development", auth_dev_bypass=True)
    assert s.dev_bypass_enabled is False


async def test_api_lifespan_refuses_bad_production_config(monkeypatch):
    # The check runs in the API lifespan only, so a bad deploy fails its health gate.
    from fastapi import FastAPI

    from app.main import lifespan

    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "auth_dev_bypass", True)
    monkeypatch.setattr(settings, "allowed_email_domains", "example.com")
    monkeypatch.setattr(settings, "jwt_secret", "y" * 40)
    monkeypatch.setattr(settings, "email_provider", "smtp")
    with pytest.raises(RuntimeError, match="AUTH_DEV_BYPASS"):
        async with lifespan(FastAPI()):
            pass


def test_worker_and_seed_import_under_bad_production_env(monkeypatch):
    # Regression: only the API enforces the checks; the worker and seed must still import so a
    # misconfigured deploy does not crash-loop every process.
    import importlib

    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "auth_dev_bypass", True)
    import app.seed
    import app.worker

    importlib.reload(app.worker)
    importlib.reload(app.seed)


# --- the bypass itself ---------------------------------------------------------------- #


async def test_dev_bypass_is_off_by_default(client):
    assert (await client.get("/v1/auth/config")).json()["dev_bypass"] is False
    r = await client.post("/v1/auth/dev", json={"email": "rep@example.com"})
    assert r.status_code == 404
    paths = (await client.get("/openapi.json")).json()["paths"]
    assert "/v1/auth/dev" not in paths


async def test_dev_bypass_signs_in_when_on(client, monkeypatch):
    monkeypatch.setattr(settings, "auth_dev_bypass", True)
    assert (await client.get("/v1/auth/config")).json()["dev_bypass"] is True
    r = await client.post("/v1/auth/dev", json={"email": "owner@example.com", "device_id": "sim"})
    assert r.status_code == 200, r.text
    me = (await client.get("/v1/me", headers=auth(r.json()["access_token"]))).json()
    assert me["email"] == "owner@example.com"
    assert me["role"] == "owner"
    again = await client.post("/v1/auth/dev", json={"email": "owner@example.com"})
    me2 = (await client.get("/v1/me", headers=auth(again.json()["access_token"]))).json()
    assert me2["id"] == me["id"]


async def test_dev_bypass_respects_allowlist(client, monkeypatch):
    monkeypatch.setattr(settings, "auth_dev_bypass", True)
    monkeypatch.setattr(settings, "allowed_email_domains", "acme.com")
    r = await client.post("/v1/auth/dev", json={"email": "rep@example.com"})
    assert r.status_code == 403


async def test_dev_bypass_ignored_outside_development_and_test(client, monkeypatch):
    monkeypatch.setattr(settings, "auth_dev_bypass", True)
    monkeypatch.setattr(settings, "environment", "staging")
    assert (await client.get("/v1/auth/config")).json()["dev_bypass"] is False
    r = await client.post("/v1/auth/dev", json={"email": "rep@example.com"})
    assert r.status_code == 404


# --- the portal default flipped on (PR 13) ------------------------------------------------- #


def _portal_default(monkeypatch, **over) -> Settings:
    """Settings as a deployment that never configures the portal would build them.
    Ignore both the suite's enable flag and any local development URL override."""
    monkeypatch.delenv("ADMIN_PORTAL_ENABLED", raising=False)
    monkeypatch.delenv("ADMIN_BASE_URL", raising=False)
    return Settings(_env_file=None, **over)


def test_the_management_portal_is_on_by_default(monkeypatch):
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    s = _portal_default(monkeypatch)
    assert s.admin_portal_enabled is True
    assert s.admin_base_url == "http://localhost:8000"  # local HTTP, development-only


def test_the_shipped_env_example_states_the_same_default():
    """A sample file that contradicts the code sends every self-hoster the wrong way."""
    example = (ROOT / ".env.example").read_text()
    assert "ADMIN_PORTAL_ENABLED=true" in example


def test_a_hosted_deployment_with_an_http_admin_base_url_refuses_to_start(monkeypatch):
    monkeypatch.setenv("RENDER", "true")
    s = _portal_default(
        monkeypatch,
        environment="production",
        jwt_secret="x" * 40,
        email_provider="smtp",
        smtp_host="smtp.example.com",
        allowed_email_domains="example.com",
        admin_base_url="http://scanme.example.com",
    )
    with pytest.raises(RuntimeError) as raised:
        check_production_runtime(s)
    message = str(raised.value)
    assert "hosted ADMIN_BASE_URL must use HTTPS" in message
    assert "ADMIN_BASE_URL must be an HTTPS origin" in message


def test_a_hosted_deployment_that_forgot_admin_base_url_refuses_to_start(monkeypatch):
    """The default is localhost. With the portal on by default, forgetting the setting is now
    a boot failure rather than a portal that quotes the wrong origin in every redirect."""
    monkeypatch.setenv("RENDER", "true")
    s = _portal_default(
        monkeypatch,
        environment="production",
        jwt_secret="x" * 40,
        email_provider="smtp",
        smtp_host="smtp.example.com",
        allowed_email_domains="example.com",
    )
    with pytest.raises(RuntimeError, match="ADMIN_BASE_URL"):
        check_production_runtime(s)


def test_a_hosted_https_deployment_with_the_default_on_starts(monkeypatch):
    """The control: without it, a checker that always objected would pass the two cases above."""
    monkeypatch.setenv("RENDER", "true")
    s = _portal_default(
        monkeypatch,
        environment="production",
        jwt_secret="x" * 40,
        email_provider="smtp",
        smtp_host="smtp.example.com",
        allowed_email_domains="example.com",
        admin_base_url="https://scanme.example.com",
    )
    assert s.admin_portal_enabled is True
    check_production_runtime(s)  # does not raise


def test_an_sso_only_deployment_without_a_browser_client_now_fails_to_boot(monkeypatch):
    """Upgrade hazard, pinned: this configuration started fine while the portal defaulted off.
    Native SSO is enabled and email sign-in is off, so the default-on portal has no way in and
    the API refuses to start. Failing closed is defensible; doing it on upgrade without the
    operator changing anything is the part that needs release notes."""
    s = _portal_default(
        monkeypatch,
        environment="production",
        jwt_secret="x" * 40,
        email_provider="disabled",
        allowed_email_domains="example.com",
        oidc_issuer="https://idp.example.com",
        oidc_client_id="native-client",
        admin_base_url="https://scanme.example.com",
    )
    assert production_violations(s) == []  # the native deployment itself is sound
    with pytest.raises(RuntimeError, match="portal needs an enabled email or browser OIDC"):
        check_production_runtime(s)


def test_the_default_on_portal_is_checked_even_in_development(monkeypatch):
    """`configuration_problems` runs in every environment. The refusal is right; the sentence
    it is wrapped in ("refusing to start in production") is wrong for a development run."""
    s = _portal_default(
        monkeypatch,
        environment="development",
        email_provider="disabled",
    )
    with pytest.raises(RuntimeError, match="portal needs an enabled email or browser OIDC"):
        check_production_runtime(s)


def test_every_test_settings_construction_ignores_local_dotenv():
    """Every `Settings(...)` call in tests/ must pass `_env_file=None` so a developer's local
    `server/.env` never leaks into test assertions (see PR #79)."""
    import ast
    from pathlib import Path

    tests_root = Path(__file__).resolve().parent
    offenders: list[str] = []
    for path in sorted(tests_root.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            is_settings = (isinstance(func, ast.Name) and func.id == "Settings") or (
                isinstance(func, ast.Attribute) and func.attr == "Settings"
            )
            if not is_settings:
                continue
            env_file_kw = next((kw for kw in node.keywords if kw.arg == "_env_file"), None)
            if env_file_kw is None or not (
                isinstance(env_file_kw.value, ast.Constant) and env_file_kw.value.value is None
            ):
                rel = path.relative_to(tests_root)
                offenders.append(
                    f"tests/{rel}:{node.lineno} — pass `_env_file=None` to Settings(...)"
                )
    assert offenders == [], "\n".join(offenders)
