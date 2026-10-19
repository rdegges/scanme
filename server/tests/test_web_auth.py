"""Real Postgres browser auth, with signed synthetic OIDC tokens and native regressions."""

import asyncio
import base64
import hashlib
import logging
from datetime import timedelta
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from sqlalchemy import event, func, select, update
from sqlalchemy.orm import Session

from app.config import Settings, settings
from app.core import oidc, security
from app.core import web_sessions as sessions
from app.core.email import get_email_provider
from app.database import SessionLocal
from app.models import AuthRequest, RefreshToken, User, WebAuthTransaction, WebSession
from app.web.security import RedactAdminQuery
from tests.helpers import auth, otp_login
from tests.test_auth_oidc import CLIENT_ID, ISSUER, VERIFIER, FakeIdP

ORIGIN = "https://portal.example.com"
CALLBACK = ORIGIN + "/admin/auth/oidc/callback"
WEB_CLIENT = "browser-client"


class HiddenInputs(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.values = {}
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "input" and attrs.get("type") == "hidden":
            self.values[attrs["name"]] = attrs["value"]
        if tag == "a" and attrs.get("id") == "sso-continue":
            self.values["authorization_url"] = attrs["href"]


def csrf(response):
    return HiddenInputs(response.text).values["csrf_token"]


def signed_out(response) -> bool:
    """A page read without a live session: sent to sign-in, which says the session ended."""
    return response.status_code == 303 and (
        response.headers["location"] == "/admin/auth/sign-in?ended=1"
    )


@pytest.fixture
async def browser(monkeypatch):
    from app.main import app

    monkeypatch.setattr(settings, "admin_portal_enabled", True)
    monkeypatch.setattr(settings, "admin_base_url", ORIGIN)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as client:
        yield client


async def start_email(browser, email="alice@example.com"):
    page = await browser.get("/admin/auth/sign-in")
    token = csrf(page)
    response = await browser.post(
        "/admin/auth/email/start",
        data={"csrf_token": token, "email": email},
        headers={"Origin": ORIGIN},
    )
    assert response.status_code == 303, response.text
    return token, get_email_provider().sent[email]


async def finish_email(browser, token, code):
    return await browser.post(
        "/admin/auth/email/verify",
        data={"csrf_token": token, "code": code},
        headers={"Origin": ORIGIN},
    )


async def web_login(browser, email="alice@example.com"):
    return await finish_email(browser, *await start_email(browser, email))


async def test_portal_disabled_even_with_native_bearer(client):
    native = await otp_login(client, "owner@example.com")
    for path in ("/admin", "/admin/", "/admin/auth/sign-in", "/admin/static/portal.css"):
        response = await client.get(path, headers=auth(native["access_token"]))
        assert response.status_code == 404
        assert response.headers["cache-control"] == "no-store"
    assert (await client.post("/admin/auth/email/start")).status_code == 404


async def test_browser_otp_owner_cookies_hashes_and_bearer_boundary(browser, client):
    result = await web_login(browser)
    assert result.status_code == 303
    cookie = result.headers.get_list("set-cookie")[0]
    for expected in ("HttpOnly", "Secure", "SameSite=lax", "Path=/admin", "Max-Age=43200"):
        assert expected in cookie
    assert "Domain=" not in cookie
    secret = browser.cookies.get(sessions.SESSION_COOKIE)
    assert sessions.TRANSACTION_COOKIE not in browser.cookies
    async with SessionLocal() as db:
        row = (await db.execute(select(WebSession))).scalar_one()
        assert row.token_hash == security.hash_token(secret)
        assert row.token_hash != secret
        assert (await db.execute(select(func.count()).select_from(RefreshToken))).scalar_one() == 0
        assert (
            await db.execute(select(func.count()).select_from(WebAuthTransaction))
        ).scalar_one() == 0
    home = await browser.get("/admin/")
    assert home.status_code == 200
    assert "Owner</span>" in home.text and "Sign out" in home.text  # the masthead names the role
    assert "access_token" not in home.text and "refresh_token" not in home.text
    assert (await browser.get("/v1/me")).status_code in {401, 403}
    assert (await client.get("/admin/")).status_code == 303
    # Even forcibly sending the Path-restricted cookie cannot authorize native endpoints.
    assert (
        await client.get("/v1/me", headers={"Cookie": f"scanme_admin={secret}"})
    ).status_code in {
        401,
        403,
    }


async def test_member_denied_but_native_company_access_survives(browser, client):
    await otp_login(client, "owner@example.com")
    result = await web_login(browser, "member@example.com")
    assert result.status_code == 403
    assert "Access denied" in result.text
    assert sessions.SESSION_COOKIE not in browser.cookies
    async with SessionLocal() as db:
        assert (await db.execute(select(func.count()).select_from(WebSession))).scalar_one() == 0
    native = await otp_login(client, "member@example.com")
    assert (await client.get("/v1/events", headers=auth(native["access_token"]))).status_code == 200


@pytest.mark.parametrize("origin", [None, "null", "https://evil.example.com", ORIGIN + ".evil.com"])
async def test_login_forms_require_exact_origin(browser, origin):
    response = await browser.get("/admin/auth/sign-in")
    headers = {"Origin": origin} if origin else {}
    response = await browser.post(
        "/admin/auth/email/start",
        headers=headers,
        data={
            "email": "alice@example.com",
            "csrf_token": csrf(response),
        },
    )
    assert response.status_code == 403
    async with SessionLocal() as db:
        assert (await db.execute(select(func.count()).select_from(AuthRequest))).scalar_one() == 0


async def test_csrf_is_browser_bound_and_body_is_bounded(browser):
    first = await browser.get("/admin/auth/sign-in")
    second = await browser.get("/admin/auth/sign-in")
    for bad_token in ("", "forged", csrf(first)):
        result = await browser.post(
            "/admin/auth/email/start",
            headers={"Origin": ORIGIN},
            data={
                "email": "alice@example.com",
                "csrf_token": bad_token,
            },
        )
        assert result.status_code == 403
    oversized = await browser.post(
        "/admin/auth/email/start",
        headers={"Origin": ORIGIN},
        data={
            "email": "x" * 17000,
            "csrf_token": csrf(second),
        },
    )
    assert oversized.status_code == 413


async def test_email_attempt_budget_persists_and_proof_cannot_be_replayed(browser):
    token, code = await start_email(browser)
    wrong = "111111" if code != "111111" else "222222"
    for _ in range(settings.otp_max_attempts):
        result = await finish_email(browser, token, wrong)
        assert result.status_code == 401
    async with SessionLocal() as db:
        row = (await db.execute(select(AuthRequest))).scalar_one()
        assert row.attempts == settings.otp_max_attempts
    assert (await finish_email(browser, token, code)).status_code == 429
    assert sessions.SESSION_COOKIE not in browser.cookies


async def test_native_email_attempt_budget_persists(client):
    email = "attempts@example.com"
    proof = (await client.post("/v1/auth/email/start", json={"email": email})).json()[
        "auth_request_id"
    ]
    code = get_email_provider().sent[email]
    wrong = "111111" if code != "111111" else "222222"
    for _ in range(settings.otp_max_attempts):
        result = await client.post(
            "/v1/auth/email/verify", json={"auth_request_id": proof, "code": wrong}
        )
        assert result.status_code == 401
    result = await client.post(
        "/v1/auth/email/verify", json={"auth_request_id": proof, "code": code}
    )
    assert result.status_code == 429


async def test_concurrent_native_email_guesses_obey_budget(client):
    proof = (
        await client.post("/v1/auth/email/start", json={"email": "guesses@example.com"})
    ).json()
    code = get_email_provider().sent["guesses@example.com"]
    wrong = "111111" if code != "111111" else "222222"
    results = await asyncio.gather(
        *[client.post("/v1/auth/email/verify", json={**proof, "code": wrong}) for _ in range(10)]
    )
    assert sum(r.status_code == 401 for r in results) == settings.otp_max_attempts
    assert all(r.status_code in {400, 401, 429} for r in results)


async def test_otp_consumed_once_and_auth_context_expires(browser):
    token, code = await start_email(browser)
    cookie = browser.cookies.get(sessions.TRANSACTION_COOKIE)
    assert (await finish_email(browser, token, code)).status_code == 303
    browser.cookies.set(
        sessions.TRANSACTION_COOKIE, cookie, domain="portal.example.com", path="/admin"
    )
    assert (await finish_email(browser, token, code)).status_code == 400
    await browser.get("/admin/auth/sign-in")
    async with SessionLocal.begin() as db:
        await db.execute(
            update(WebAuthTransaction).values(expires_at=security.now() - timedelta(seconds=1))
        )
    page = await browser.get("/admin/auth/email/code")
    assert page.status_code == 400


@pytest.mark.parametrize("expiry", ["idle_expires_at", "absolute_expires_at", "revoked_at"])
async def test_expired_revoked_sessions_never_grant_access(browser, expiry):
    assert (await web_login(browser)).status_code == 303
    async with SessionLocal.begin() as db:
        await db.execute(update(WebSession).values({expiry: security.now() - timedelta(seconds=1)}))
    response = await browser.get("/admin/")
    assert signed_out(response)
    assert sessions.SESSION_COOKIE not in browser.cookies


async def test_idle_refresh_capped_at_absolute_expiry(browser):
    await web_login(browser)
    limit = security.now() + timedelta(minutes=3)
    async with SessionLocal.begin() as db:
        await db.execute(update(WebSession).values(absolute_expires_at=limit))
    assert (await browser.get("/admin/")).status_code == 200
    async with SessionLocal() as db:
        row = (await db.execute(select(WebSession))).scalar_one()
        assert row.idle_expires_at == limit


async def test_logout_requires_csrf_and_revokes_session(browser):
    await web_login(browser)
    secret = browser.cookies.get(sessions.SESSION_COOKIE)
    home = await browser.get("/admin/")
    assert (await browser.get("/admin/auth/logout")).status_code == 405
    assert (
        await browser.post("/admin/auth/logout", data={"csrf_token": csrf(home)})
    ).status_code == 403
    assert (await browser.get("/admin/")).status_code == 200
    response = await browser.post(
        "/admin/auth/logout", data={"csrf_token": csrf(home)}, headers={"Origin": ORIGIN}
    )
    assert response.status_code == 303
    assert sessions.SESSION_COOKIE not in browser.cookies
    browser.cookies.set(sessions.SESSION_COOKIE, secret, domain="portal.example.com", path="/admin")
    assert signed_out(await browser.get("/admin/"))


async def test_account_logout_revokes_browser_and_rotation_changes_secret(browser, client):
    native = await otp_login(client, "alice@example.com")
    await web_login(browser)
    previous = browser.cookies.get(sessions.SESSION_COOKIE)
    await web_login(browser)
    current = browser.cookies.get(sessions.SESSION_COOKIE)
    assert previous != current
    async with SessionLocal() as db:
        old = (
            await db.execute(
                select(WebSession).where(
                    WebSession.token_hash == security.hash_token(previous),
                )
            )
        ).scalar_one()
        assert old.revoked_at is not None
    response = await client.post(
        "/v1/auth/logout", headers=auth(native["access_token"]), json={"all_devices": True}
    )
    assert response.status_code == 204
    assert signed_out(await browser.get("/admin/"))


async def test_offboarding_revokes_browser_without_reactivation_revival(browser, client):
    owner = await otp_login(client, "owner@example.com")
    admin = await otp_login(client, "alice@example.com")
    user = (await client.get("/v1/me", headers=auth(admin["access_token"]))).json()
    await client.patch(
        f"/v1/users/{user['id']}", headers=auth(owner["access_token"]), json={"role": "admin"}
    )
    assert (await web_login(browser)).status_code == 303
    for disabled in (True, False):
        response = await client.patch(
            f"/v1/users/{user['id']}",
            headers=auth(owner["access_token"]),
            json={"disabled": disabled},
        )
        assert response.status_code == 200
    assert signed_out(await browser.get("/admin/"))
    assert (await web_login(browser)).status_code == 303
    await client.patch(
        f"/v1/users/{user['id']}", headers=auth(owner["access_token"]), json={"role": "member"}
    )
    assert (await browser.get("/admin/")).status_code == 403


async def test_session_issuance_rereads_user_after_waiting_for_offboarding(client):
    await otp_login(client, "owner@example.com")
    async with SessionLocal() as reader:
        stale_user = (await reader.execute(select(User))).scalar_one()
        await reader.commit()
        started = asyncio.Event()

        async def issue():
            async with reader.begin():
                started.set()
                return await sessions.issue_session(reader, stale_user.id)

        async with SessionLocal.begin() as writer:
            user = (await writer.execute(select(User).with_for_update())).scalar_one()
            task = asyncio.create_task(issue())
            await started.wait()
            user.disabled_at = security.now()
        assert await asyncio.wait_for(task, timeout=5) is None


class BrowserIdP(FakeIdP):
    def __init__(self):
        super().__init__()
        self.authorization = {}
        self.token_calls = 0
        self.method = "none"

    def handler(self, request):
        if request.url.path.endswith("/v1/token"):
            form = dict(httpx.QueryParams(request.content.decode()))
            if form.get("client_id") == CLIENT_ID:
                return super().handler(request)
            self.token_calls += 1
            assert form["client_id"] == WEB_CLIENT
            assert form["redirect_uri"] == CALLBACK
            verifier = form["code_verifier"]
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(
                b"="
            )
            assert challenge.decode() == self.authorization["code_challenge"]
            if self.method == "client_secret_basic":
                assert (
                    request.headers["Authorization"]
                    == "Basic " + base64.b64encode(b"browser-client:synthetic-secret").decode()
                )
                assert "client_secret" not in form
            elif self.method == "client_secret_post":
                assert form["client_secret"] == "synthetic-secret"
            else:
                assert "client_secret" not in form and "Authorization" not in request.headers
            if self.token_status != 200:
                return httpx.Response(self.token_status, json={"error": "synthetic upstream error"})
            overrides = {
                "aud": WEB_CLIENT,
                "nonce": self.authorization["nonce"],
                **self.claim_overrides,
            }
            original_overrides = self.claim_overrides
            self.claim_overrides = overrides
            token = self._id_token()
            self.claim_overrides = original_overrides
            return httpx.Response(200, json={"id_token": token, "access_token": "at-" + self.sub})
        return super().handler(request)


@pytest.fixture
def browser_idp(monkeypatch):
    fake = BrowserIdP()
    monkeypatch.setattr(settings, "oidc_issuer", ISSUER)
    monkeypatch.setattr(settings, "oidc_client_id", CLIENT_ID)
    monkeypatch.setattr(settings, "web_oidc_client_id", WEB_CLIENT)
    monkeypatch.setattr(settings, "web_oidc_redirect_uri", CALLBACK)
    oidc.reset()
    oidc._client = httpx.AsyncClient(transport=httpx.MockTransport(fake.handler))
    yield fake
    oidc.reset()


async def start_oidc(browser, idp):
    page = await browser.get("/admin/auth/sign-in?next=https://evil.example.com")
    response = await browser.post(
        "/admin/auth/oidc/start",
        headers={"Origin": ORIGIN},
        data={
            "csrf_token": csrf(page),
            "next": "https://evil.example.com",
        },
    )
    assert response.status_code == 200, response.text
    authorization_url = HiddenInputs(response.text).values["authorization_url"]
    idp.authorization = {k: v[0] for k, v in parse_qs(urlsplit(authorization_url).query).items()}
    assert idp.authorization["response_type"] == "code"
    assert idp.authorization["redirect_uri"] == CALLBACK
    assert idp.authorization["code_challenge_method"] == "S256"
    return {"code": "good-code", "state": idp.authorization["state"]}


@pytest.mark.parametrize("method", ["none", "client_secret_basic", "client_secret_post"])
async def test_oidc_web_client_pkce_cookie_and_native_config_independence(
    browser, browser_idp, monkeypatch, method
):
    browser_idp.method = method
    monkeypatch.setattr(settings, "web_oidc_token_auth_method", method)
    monkeypatch.setattr(
        settings, "web_oidc_client_secret", "synthetic-secret" if method != "none" else ""
    )
    params = await start_oidc(browser, browser_idp)
    async with SessionLocal() as db:
        row = (await db.execute(select(WebAuthTransaction))).scalar_one()
        payload = sessions.read_payload(row)
        assert payload["verifier"] not in row.encrypted_payload
        assert "access_token" not in payload
        assert row.token_hash != browser.cookies.get(sessions.TRANSACTION_COOKIE)
    native_config = (await browser.get("/v1/auth/config")).json()["oidc"]
    assert native_config["client_id"] == CLIENT_ID
    assert native_config["redirect_uri"] == "scanme://oidc/callback"
    result = await browser.get("/admin/auth/oidc/callback", params=params)
    assert result.status_code == 303
    assert result.headers["location"] == "/admin/"
    assert (await browser.get("/admin/")).status_code == 200
    assert browser_idp.token_calls == 1


async def test_oidc_state_binding_stolen_callback_and_replay(browser, browser_idp):
    params = await start_oidc(browser, browser_idp)
    transaction_cookie = browser.cookies.get(sessions.TRANSACTION_COOKIE)
    result = await browser.get("/admin/auth/oidc/callback", params={**params, "state": "wrong"})
    assert result.status_code == 400
    assert browser_idp.token_calls == 0
    # Copied callback in another browser has no initiating cookie and cannot consume the proof.
    browser.cookies.clear()
    assert (await browser.get("/admin/auth/oidc/callback", params=params)).status_code == 400
    browser.cookies.set(
        sessions.TRANSACTION_COOKIE, transaction_cookie, domain="portal.example.com", path="/admin"
    )
    assert (await browser.get("/admin/auth/oidc/callback", params=params)).status_code == 303
    browser.cookies.set(
        sessions.TRANSACTION_COOKIE, transaction_cookie, domain="portal.example.com", path="/admin"
    )
    assert (await browser.get("/admin/auth/oidc/callback", params=params)).status_code == 400
    assert browser_idp.token_calls == 1


@pytest.mark.parametrize(
    "claims",
    [
        {"nonce": "wrong"},
        {"nonce": None},
        {"aud": CLIENT_ID},
        {"iss": "https://evil.example.com"},
        {"azp": "other-client"},
        {"exp": 1},
    ],
)
async def test_oidc_rejects_bad_claims_without_a_session(browser, browser_idp, claims):
    params = await start_oidc(browser, browser_idp)
    browser_idp.claim_overrides = claims
    assert (await browser.get("/admin/auth/oidc/callback", params=params)).status_code == 401
    assert sessions.SESSION_COOKIE not in browser.cookies
    async with SessionLocal() as db:
        assert (
            await db.execute(select(func.count()).select_from(WebAuthTransaction))
        ).scalar_one() == 0


async def test_oidc_provider_failure_sanitized_and_consumed(browser, browser_idp):
    params = await start_oidc(browser, browser_idp)
    browser_idp.token_status = 503
    result = await browser.get("/admin/auth/oidc/callback", params=params)
    assert result.status_code == 503
    assert "synthetic upstream error" not in result.text
    browser_idp.token_status = 200
    assert (await browser.get("/admin/auth/oidc/callback", params=params)).status_code == 400


async def test_oidc_member_and_unverified_or_disallowed_email_denied(
    browser, browser_idp, client, monkeypatch
):
    await otp_login(client, "owner@example.com")
    params = await start_oidc(browser, browser_idp)
    assert (await browser.get("/admin/auth/oidc/callback", params=params)).status_code == 403
    browser_idp.email_verified = False
    params = await start_oidc(browser, browser_idp)
    assert (await browser.get("/admin/auth/oidc/callback", params=params)).status_code == 401
    browser_idp.email_verified = True
    monkeypatch.setattr(settings, "allowed_email_domains", "acme.com")
    params = await start_oidc(browser, browser_idp)
    assert (await browser.get("/admin/auth/oidc/callback", params=params)).status_code == 403


async def test_private_headers_escape_and_local_assets(browser, monkeypatch):
    monkeypatch.setattr(settings, "organization_name", '<img src=x onerror="alert(1)">')
    monkeypatch.setattr(settings, "privacy_policy_url", "javascript:alert(1)")
    for path in ("/admin/auth/sign-in", "/admin/missing", "/admin/auth/oidc/callback?code=private"):
        response = await browser.get(path)
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["x-frame-options"] == "DENY"
        assert response.headers["referrer-policy"] == (
            "no-referrer" if "/callback" in path else "same-origin"
        )
        assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
        assert "<img src=x" not in response.text
        assert "javascript:" not in response.text
        assert "&lt;img" in response.text
    css = await browser.get("/admin/static/portal.css")
    assert css.status_code == 200
    assert css.headers["cache-control"].startswith("public")


def test_access_log_redacts_callback_codes_and_state():
    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        '%s "%s %s HTTP/%s" %d',
        ("client", "GET", "/admin/auth/oidc/callback?code=SECRET&state=STATE", "1.1", 303),
        None,
    )
    assert RedactAdminQuery().filter(record)
    assert "SECRET" not in record.getMessage() and "STATE" not in record.getMessage()
    assert "/admin/auth/oidc/callback" in record.getMessage()


@pytest.mark.parametrize(
    "overrides",
    [
        {"admin_base_url": "http://portal.example.com"},
        {"admin_base_url": ORIGIN + "/subpath"},
        {"admin_base_url": ORIGIN + "?query=bad"},
        {
            "web_oidc_client_id": "web",
            "oidc_issuer": ISSUER,
            "web_oidc_redirect_uri": ORIGIN + "/wrong",
        },
        {"web_oidc_client_secret": "secret"},
        {"web_oidc_token_auth_method": "unsupported"},
        {"email_provider": "disabled"},
    ],
)
def test_invalid_portal_configuration_fails_closed(overrides):
    values = {
        "admin_portal_enabled": True,
        "admin_base_url": ORIGIN,
        "environment": "production",
        "email_provider": "smtp",
        **overrides,
    }
    assert sessions.configuration_problems(Settings(_env_file=None, **values))


async def test_bounded_expiry_removes_secrets_and_revoked_sessions(browser):
    await web_login(browser)
    for _ in range(3):
        await browser.get("/admin/auth/sign-in")
    async with SessionLocal.begin() as db:
        await db.execute(
            update(WebAuthTransaction).values(expires_at=security.now() - timedelta(seconds=1))
        )
        await db.execute(update(WebSession).values(revoked_at=security.now()))
        assert await sessions.expire_browser_credentials(db, batch_size=2) == 3
    async with SessionLocal.begin() as db:
        assert await sessions.expire_browser_credentials(db, batch_size=2) == 1


async def test_disabled_email_routes_and_no_browser_dev_bypass(browser, browser_idp, monkeypatch):
    monkeypatch.setattr(settings, "email_provider", "disabled")
    page = await browser.get("/admin/auth/sign-in")
    assert "Work email" not in page.text and "Continue with SSO" in page.text
    result = await browser.post(
        "/admin/auth/email/start",
        headers={"Origin": ORIGIN},
        data={"csrf_token": csrf(page), "email": "alice@example.com"},
    )
    assert result.status_code == 404
    assert (await browser.post("/admin/auth/dev")).status_code == 404


async def test_commit_failure_does_not_send_a_session_cookie(browser):
    token, code = await start_email(browser)

    def fail_commit(session):
        raise RuntimeError("PRIVATE simulated database failure")

    event.listen(Session, "before_commit", fail_commit)
    try:
        result = await finish_email(browser, token, code)
    finally:
        event.remove(Session, "before_commit", fail_commit)
    assert result.status_code == 500
    assert "PRIVATE" not in result.text
    assert "set-cookie" not in result.headers
    assert result.headers["cache-control"] == "no-store"
    async with SessionLocal() as db:
        assert (await db.execute(select(func.count()).select_from(WebSession))).scalar_one() == 0
        proof = (await db.execute(select(AuthRequest))).scalar_one()
        assert proof.consumed_at is None
    assert (await finish_email(browser, token, code)).status_code == 303


async def test_parallel_oidc_callbacks_exchange_once(browser, browser_idp):
    params = await start_oidc(browser, browser_idp)
    results = await asyncio.gather(
        *[browser.get("/admin/auth/oidc/callback", params=params) for _ in range(2)]
    )
    assert sorted(r.status_code for r in results) == [303, 400]
    assert browser_idp.token_calls == 1
    async with SessionLocal() as db:
        assert (await db.execute(select(func.count()).select_from(WebSession))).scalar_one() == 1


async def test_browser_otp_and_native_oidc_share_concurrent_identity_creation(
    browser, browser_idp, client
):
    token, code = await start_email(browser)
    results = await asyncio.gather(
        finish_email(browser, token, code),
        client.post("/v1/auth/oidc", json={"code": "good-code", "code_verifier": VERIFIER}),
    )
    assert [r.status_code for r in results] == [303, 200]
    async with SessionLocal() as db:
        user = (await db.execute(select(User))).scalar_one()
        assert user.oidc_sub == f"{ISSUER}#00u-alice"
        assert user.role == "owner"


@pytest.mark.parametrize(
    "endpoint",
    ["javascript:alert(1)", "http://idp.example.com/authorize", "https://a.example/\r\nx"],
)
async def test_bad_browser_discovery_cannot_navigate_or_send_credentials(
    browser, browser_idp, endpoint
):
    original = browser_idp.handler

    def unsafe_discovery(request):
        if request.url.path.endswith("openid-configuration"):
            data = original(request).json()
            data["authorization_endpoint"] = endpoint
            return httpx.Response(200, json=data)
        return original(request)

    oidc.reset()
    oidc._client = httpx.AsyncClient(transport=httpx.MockTransport(unsafe_discovery))
    page = await browser.get("/admin/auth/sign-in")
    result = await browser.post(
        "/admin/auth/oidc/start", headers={"Origin": ORIGIN}, data={"csrf_token": csrf(page)}
    )
    assert result.status_code == 503
    assert "sso-continue" not in result.text


async def test_email_verify_rejects_forgery_without_consuming_proof(browser):
    token, code = await start_email(browser)
    for bad_data, headers in (
        ({"csrf_token": token, "code": code}, {}),
        ({"csrf_token": "forged", "code": code}, {"Origin": ORIGIN}),
    ):
        assert (
            await browser.post("/admin/auth/email/verify", data=bad_data, headers=headers)
        ).status_code == 403
    assert (await finish_email(browser, token, code)).status_code == 303


async def test_sign_in_page_purges_expired_transactions(browser):
    """Anonymous GETs create transaction rows faster than the bounded sweep removes them, so
    each new transaction takes the expired ones with it (no unbounded growth from crawlers)."""
    for _ in range(3):
        assert (await browser.get("/admin/auth/sign-in")).status_code == 200
    async with SessionLocal.begin() as db:
        await db.execute(
            update(WebAuthTransaction).values(expires_at=security.now() - timedelta(seconds=1))
        )
    live = await browser.get("/admin/auth/sign-in")
    assert live.status_code == 200
    async with SessionLocal() as db:
        remaining = (await db.execute(select(WebAuthTransaction))).scalars().all()
    assert len(remaining) == 1 and remaining[0].expires_at > security.now()
    # The surviving transaction is the one the page just issued: its CSRF token still works.
    response = await browser.post(
        "/admin/auth/email/start",
        headers={"Origin": ORIGIN},
        data={"csrf_token": csrf(live), "email": "alice@example.com"},
    )
    assert response.status_code == 303
