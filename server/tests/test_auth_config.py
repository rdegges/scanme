"""GET /v1/auth/config: the public description of this deployment's sign-in methods, and
the EMAIL_PROVIDER=disabled switch it reports."""

import pytest
from pydantic import ValidationError

from app.config import Settings, settings
from tests.helpers import otp_login


async def test_config_defaults(client):
    r = await client.get("/v1/auth/config")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["org_name"] == settings.organization_name
    assert body["privacy_policy_url"] is None
    assert body["email_otp"] is True
    assert body["dev_bypass"] is False
    assert body["oidc"] is None


async def test_config_is_public(client):
    # No bearer token: the sign-in screen renders before the user has one.
    r = await client.get("/v1/auth/config", headers={"Authorization": "Bearer nope"})
    assert r.status_code == 200


async def test_privacy_policy_url_is_reported(client, monkeypatch):
    monkeypatch.setattr(settings, "privacy_policy_url", "https://example.com/privacy")
    r = await client.get("/v1/auth/config")
    assert r.json()["privacy_policy_url"] == "https://example.com/privacy"


async def test_disabled_email_provider_hides_otp(client, monkeypatch):
    monkeypatch.setattr(settings, "email_provider", "disabled")
    r = await client.get("/v1/auth/config")
    assert r.json()["email_otp"] is False
    start = await client.post("/v1/auth/email/start", json={"email": "rep@example.com"})
    assert start.status_code == 404
    verify = await client.post(
        "/v1/auth/email/verify",
        json={"auth_request_id": "00000000-0000-0000-0000-000000000000", "code": "000000"},
    )
    assert verify.status_code == 404


async def test_otp_still_works_when_enabled(client):
    # Guard against the dependency accidentally gating the enabled case.
    tokens = await otp_login(client, "rep@example.com")
    assert tokens["access_token"]


def test_unknown_email_provider_is_rejected():
    with pytest.raises(ValidationError, match="EMAIL_PROVIDER"):
        Settings(_env_file=None, email_provider="bogus")


def test_email_provider_is_normalized():
    assert Settings(_env_file=None, email_provider=" SMTP ").email_provider == "smtp"
