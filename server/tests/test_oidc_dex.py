"""OIDC sign-in against Dex, a real OpenID Connect provider (docker/dex/compose.yaml).

The fakes in test_auth_oidc.py and tests/browser/harness.py were written from the same reading
of the spec as app/core/oidc.py, so a shared misreading passes them. Here Dex mints the codes,
signs the id_tokens, checks PKCE and the client secrets, and serves userinfo. The test drives
Dex's own password login with httpx (authorize, login form, approval, code), then hands the code
to the app's native endpoint and to the portal callback. Nothing in app.core.oidc is replaced.

CI starts Dex before pytest, and with CI=true a skip here fails the run. Without Dex the tests
skip and say how to start it.
"""

import base64
import hashlib
import secrets
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

import httpx
import pytest

from app.config import settings
from app.core import oidc
from tests.helpers import auth
from tests.test_web_auth import CALLBACK, ORIGIN, HiddenInputs, csrf

# The fixtures in docker/dex/config.yaml.
ISSUER = "http://localhost:5556/dex"
NATIVE_CLIENT = "scanme-native"
NATIVE_REDIRECT = "scanme://oidc/callback"
PORTAL_CLIENT = "scanme-portal"
PORTAL_SECRET = "dex-portal-secret+/="  # quote() changes it, so Basic auth must decode it
EMAIL = "dex.user@example.com"
PASSWORD = "scanme-dex-test-password"
NAME = "Dex User"


@pytest.fixture(scope="module")
def dex() -> dict:
    try:
        response = httpx.get(f"{ISSUER}/.well-known/openid-configuration", timeout=3)
        response.raise_for_status()
    except httpx.HTTPError as exc:
        pytest.skip(
            f"Dex is not running at {ISSUER} ({exc.__class__.__name__}). Run `make test` from "
            "server/, or start it with `docker compose -f docker/dex/compose.yaml up -d --wait` "
            "from server/ and run pytest on this machine."
        )
    return response.json()


@pytest.fixture
def native_dex(dex, monkeypatch):
    monkeypatch.setattr(settings, "oidc_issuer", ISSUER)
    monkeypatch.setattr(settings, "oidc_client_id", NATIVE_CLIENT)
    monkeypatch.setattr(settings, "oidc_redirect_uri", NATIVE_REDIRECT)
    oidc.reset()  # the real HTTP client, against Dex
    yield dex
    oidc.reset()


class Form(HTMLParser):
    """The first form on a Dex page: its action and the values it would submit."""

    def __init__(self, html: str) -> None:
        super().__init__()
        self.action: str | None = None
        self.fields: dict[str, str] = {}
        self._done = False
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if self._done:
            return
        if tag == "form":
            self.action = attrs.get("action") or ""
        elif tag in ("input", "button") and self.action is not None and attrs.get("name"):
            self.fields[attrs["name"]] = attrs.get("value") or ""

    def handle_endtag(self, tag):
        if tag == "form" and self.action is not None:
            self._done = True


def pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
    return verifier, challenge.rstrip(b"=").decode()


async def dex_login(authorization_url: str, redirect_uri: str) -> dict[str, str]:
    """Sign in to Dex as a browser would, and return the query of the redirect to the client."""
    seen = []
    async with httpx.AsyncClient(timeout=10) as browser:
        response = await browser.get(authorization_url)
        for _ in range(10):
            if response.is_redirect:
                location = urljoin(str(response.url), response.headers["location"])
                if location.startswith(redirect_uri):
                    assert seen == ["login", "approval"], seen
                    return {k: v[0] for k, v in parse_qs(urlsplit(location).query).items()}
                response = await browser.get(location)
                continue
            assert response.status_code == 200, response.text
            form = Form(response.text)
            assert form.action is not None, response.text
            if "password" in form.fields:
                seen.append("login")
                data = {**form.fields, "login": EMAIL, "password": PASSWORD}
            else:
                assert form.fields.get("approval") == "approve", form.fields
                seen.append("approval")
                data = form.fields
            response = await browser.post(urljoin(str(response.url), form.action), data=data)
    raise AssertionError(f"Dex never redirected to {redirect_uri}; steps: {seen}")


async def native_code(config: dict, challenge: str) -> dict[str, str]:
    """What the app does with /v1/auth/config: authorization code + PKCE S256."""
    state = secrets.token_urlsafe(16)
    query = urlencode(
        {
            "response_type": "code",
            "client_id": config["client_id"],
            "redirect_uri": config["redirect_uri"],
            "scope": " ".join(config["scopes"]),
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
    )
    params = await dex_login(f"{config['authorization_endpoint']}?{query}", NATIVE_REDIRECT)
    assert params["state"] == state
    return params


async def test_native_sign_in_with_dex(client, native_dex):
    config = (await client.get("/v1/auth/config")).json()["oidc"]
    assert config == {
        "issuer": ISSUER,
        "client_id": NATIVE_CLIENT,
        "authorization_endpoint": native_dex["authorization_endpoint"],
        "redirect_uri": NATIVE_REDIRECT,
        "scopes": ["openid", "profile", "email"],
    }
    verifier, challenge = pkce()
    params = await native_code(config, challenge)

    r = await client.post(
        "/v1/auth/oidc",
        json={"code": params["code"], "code_verifier": verifier, "device_id": "dex-interop"},
    )
    assert r.status_code == 200, r.text
    me = (await client.get("/v1/me", headers=auth(r.json()["access_token"]))).json()
    assert (me["email"], me["full_name"], me["role"]) == (EMAIL, NAME, "owner")

    # Dex, not the app, enforces that a code is used once.
    replay = await client.post(
        "/v1/auth/oidc", json={"code": params["code"], "code_verifier": verifier}
    )
    assert replay.status_code == 401, replay.text


async def test_native_sign_in_rejects_the_wrong_pkce_verifier(client, native_dex):
    config = (await client.get("/v1/auth/config")).json()["oidc"]
    _, challenge = pkce()
    params = await native_code(config, challenge)
    other_verifier, _ = pkce()
    r = await client.post(
        "/v1/auth/oidc", json={"code": params["code"], "code_verifier": other_verifier}
    )
    assert r.status_code == 401, r.text


@pytest.mark.parametrize("method", ["client_secret_basic", "client_secret_post"])
async def test_portal_sign_in_with_dex(browser, native_dex, monkeypatch, method):
    monkeypatch.setattr(settings, "web_oidc_client_id", PORTAL_CLIENT)
    monkeypatch.setattr(settings, "web_oidc_redirect_uri", CALLBACK)
    monkeypatch.setattr(settings, "web_oidc_client_secret", PORTAL_SECRET)
    monkeypatch.setattr(settings, "web_oidc_token_auth_method", method)

    page = await browser.get("/admin/auth/sign-in")
    start = await browser.post(
        "/admin/auth/oidc/start", headers={"Origin": ORIGIN}, data={"csrf_token": csrf(page)}
    )
    assert start.status_code == 200, start.text
    authorization_url = HiddenInputs(start.text).values["authorization_url"]
    assert authorization_url.startswith(native_dex["authorization_endpoint"] + "?")

    params = await dex_login(authorization_url, CALLBACK)
    result = await browser.get("/admin/auth/oidc/callback", params=params)
    assert result.status_code == 303, result.text
    assert result.headers["location"] == "/admin/"
    home = await browser.get("/admin/")
    assert home.status_code == 200
    assert "Owner</span>" in home.text


async def test_portal_sign_in_rejects_a_wrong_client_secret(browser, native_dex, monkeypatch):
    monkeypatch.setattr(settings, "web_oidc_client_id", PORTAL_CLIENT)
    monkeypatch.setattr(settings, "web_oidc_redirect_uri", CALLBACK)
    monkeypatch.setattr(settings, "web_oidc_client_secret", "not-the-dex-secret")
    monkeypatch.setattr(settings, "web_oidc_token_auth_method", "client_secret_basic")

    page = await browser.get("/admin/auth/sign-in")
    start = await browser.post(
        "/admin/auth/oidc/start", headers={"Origin": ORIGIN}, data={"csrf_token": csrf(page)}
    )
    params = await dex_login(HiddenInputs(start.text).values["authorization_url"], CALLBACK)
    result = await browser.get("/admin/auth/oidc/callback", params=params)
    assert result.status_code == 401, result.text
    assert (await browser.get("/admin/")).status_code == 303
