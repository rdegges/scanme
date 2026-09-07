"""The local dev bypass and the production boot checks that keep it, and other development
defaults, out of a production deployment."""

import pytest
from pydantic import ValidationError

from app.config import Settings, settings
from app.core.guardrails import check_production_runtime, production_violations
from tests.helpers import auth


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
