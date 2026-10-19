"""Negative and boundary coverage for the browser sign-in surface.

Companion to test_web_auth.py: that file proves the happy paths and the headline
rejections; this one pins the edges those tests leave open — form parsing limits,
fetch-metadata, cookie scope, flow confusion, the sweep's *survivors*, a valid
portal configuration (the control for the fails-closed cases), and the 0011
migration round trip.
"""

import asyncio
import logging
import uuid
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import DBAPIError, IntegrityError

from app.config import Settings, settings
from app.core import security
from app.core import web_sessions as sessions
from app.core.email import get_email_provider
from app.core.guardrails import check_production_runtime
from app.database import SessionLocal
from app.models import AuthRequest, User, WebAuthTransaction, WebSession
from app.web.security import RedactAdminQuery
from tests.helpers import auth, otp_login
from tests.test_auth_oidc import ISSUER
from tests.test_web_auth import (
    CALLBACK,
    ORIGIN,
    WEB_CLIENT,
    csrf,
    finish_email,
    start_email,
    start_oidc,
    web_login,
)
from tests.test_web_auth import browser as browser  # noqa: PLC0414 — reused fixture
from tests.test_web_auth import browser_idp as browser_idp  # noqa: PLC0414 — reused fixture

FORM = "application/x-www-form-urlencoded"
ROOT = Path(__file__).resolve().parents[1]


async def raw_post(browser, path, body: bytes, *, origin=ORIGIN, content_type=FORM, **headers):
    sent = {"Content-Type": content_type, **headers}
    if origin is not None:
        sent["Origin"] = origin
    return await browser.post(path, content=body, headers=sent)


async def form_page(browser):
    """A fresh pre-auth context; returns the CSRF token bound to this browser."""
    return csrf(await browser.get("/admin/auth/sign-in"))


async def count(model) -> int:
    async with SessionLocal() as db:
        return (await db.execute(select(func.count()).select_from(model))).scalar_one()


# --- form parsing limits ---------------------------------------------------------------- #


async def test_duplicate_form_fields_are_refused_not_last_write_wins(browser):
    """A smuggled second csrf_token/email pair must not be silently collapsed to the last one."""
    token = await form_page(browser)
    for body in (
        f"csrf_token={token}&csrf_token=forged&email=alice@example.com",
        f"csrf_token=forged&csrf_token={token}&email=alice@example.com",
        f"csrf_token={token}&email=alice@example.com&email=attacker@example.com",
    ):
        result = await raw_post(browser, "/admin/auth/email/start", body.encode())
        assert result.status_code == 422, result.status_code
    assert await count(AuthRequest) == 0
    # Control: the same body with single-valued fields is accepted, so the rejections above
    # are the duplicate-key check and not some unrelated refusal.
    clean = await raw_post(
        browser, "/admin/auth/email/start", f"csrf_token={token}&email=alice@example.com".encode()
    )
    assert clean.status_code == 303
    assert await count(AuthRequest) == 1


async def test_form_field_count_cap_is_exact(browser):
    """12 fields parse; the 13th is refused. Pins the cap instead of just "many fields fail"."""
    token = await form_page(browser)

    def body(extra):
        padding = "".join(f"&f{i}=1" for i in range(extra))
        return f"csrf_token={token}&email=alice@example.com{padding}".encode()

    over = await raw_post(browser, "/admin/auth/email/start", body(11))
    assert over.status_code == 422
    assert await count(AuthRequest) == 0
    at_limit = await raw_post(browser, "/admin/auth/email/start", body(10))
    assert at_limit.status_code == 303
    assert await count(AuthRequest) == 1


async def test_non_form_content_types_are_refused(browser):
    token = await form_page(browser)
    for content_type in ("multipart/form-data; boundary=x", "application/json", "text/plain", ""):
        result = await raw_post(
            browser,
            "/admin/auth/email/start",
            f"csrf_token={token}&email=alice@example.com".encode(),
            content_type=content_type,
        )
        assert result.status_code == 422, content_type
    assert await count(AuthRequest) == 0
    # Control: the declared form type, with a charset parameter, is accepted.
    good = await raw_post(
        browser,
        "/admin/auth/email/start",
        f"csrf_token={token}&email=alice@example.com".encode(),
        content_type=FORM + "; charset=utf-8",
    )
    assert good.status_code == 303


async def test_form_body_cap_is_a_cap_and_not_a_blanket_rejection(browser):
    """16 KiB exactly is accepted and parsed; one byte more is refused before parsing."""
    token = await form_page(browser)
    prefix = f"csrf_token={token}&email="
    at_limit = prefix + "x" * (16_384 - len(prefix))
    result = await raw_post(browser, "/admin/auth/email/start", at_limit.encode())
    assert result.status_code == 422  # parsed, then rejected as an invalid address
    assert "Enter a valid work email address." in result.text
    over = await raw_post(browser, "/admin/auth/email/start", (at_limit + "x").encode())
    assert over.status_code == 413
    assert await count(AuthRequest) == 0


async def test_undecodable_form_body_is_refused(browser):
    token = await form_page(browser)
    result = await raw_post(
        browser, "/admin/auth/email/start", f"csrf_token={token}&email=%ff%fe".encode()
    )
    assert result.status_code == 422
    assert await count(AuthRequest) == 0


# --- origin and fetch metadata ---------------------------------------------------------- #


@pytest.mark.parametrize(
    "origin",
    [
        ORIGIN + "/",
        ORIGIN + ":443",
        ORIGIN + ":8443",
        "http://portal.example.com",
        "HTTPS://PORTAL.EXAMPLE.COM",
        "https://portal.example.com.",
        "https://sub.portal.example.com",
        "",
    ],
)
async def test_near_miss_origins_are_refused(browser, origin):
    token = await form_page(browser)
    result = await raw_post(
        browser,
        "/admin/auth/email/start",
        f"csrf_token={token}&email=alice@example.com".encode(),
        origin=origin,
    )
    assert result.status_code == 403
    assert await count(AuthRequest) == 0


@pytest.mark.parametrize("site", ["cross-site", "same-site"])
async def test_correct_origin_still_fails_a_cross_site_fetch(browser, site):
    """Origin is spoofable by a non-browser client; the fetch-metadata layer must also hold."""
    token = await form_page(browser)
    result = await raw_post(
        browser,
        "/admin/auth/email/start",
        f"csrf_token={token}&email=alice@example.com".encode(),
        **{"Sec-Fetch-Site": site},
    )
    assert result.status_code == 403
    assert await count(AuthRequest) == 0


async def test_same_origin_fetch_metadata_is_accepted(browser):
    """The control for the case above: a real same-origin form POST is not collateral damage."""
    token = await form_page(browser)
    result = await raw_post(
        browser,
        "/admin/auth/email/start",
        f"csrf_token={token}&email=alice@example.com".encode(),
        **{"Sec-Fetch-Site": "same-origin"},
    )
    assert result.status_code == 303
    assert await count(AuthRequest) == 1


# --- cookie scope ----------------------------------------------------------------------- #


async def test_admin_cookie_authorizes_no_native_route(browser, client):
    await web_login(browser)
    secret = browser.cookies.get(sessions.SESSION_COOKIE)
    cookie = {"Cookie": f"{sessions.SESSION_COOKIE}={secret}"}
    for method, path in (
        ("get", "/v1/me"),
        ("get", "/v1/events"),
        ("get", "/v1/users"),
        ("get", "/v1/events/00000000-0000-0000-0000-000000000000/leaderboard"),
        ("post", "/v1/events"),
        ("post", "/v1/auth/logout"),
    ):
        response = await getattr(client, method)(path, headers=cookie)
        assert response.status_code in {401, 403}, (method, path, response.status_code)
    assert await count(WebSession) == 1  # nothing above revoked or replaced it
    assert (await browser.get("/admin/")).status_code == 200


@pytest.mark.parametrize("value", ["s" * 129, "s" * 5000, "unknown-but-well-formed-secret"])
async def test_unknown_or_oversized_session_cookies_are_refused(browser, value):
    browser.cookies.set(sessions.SESSION_COOKIE, value, domain="portal.example.com", path="/admin")
    response = await browser.get("/admin/")
    assert response.status_code == 401
    assert sessions.SESSION_COOKIE not in browser.cookies


# --- transaction purpose and browser binding -------------------------------------------- #


async def test_a_transaction_cannot_switch_flows_midway(browser):
    token, _ = await start_email(browser)  # purpose is now "email"
    started = await browser.post(
        "/admin/auth/oidc/start",
        data={"csrf_token": token},
        headers={"Origin": ORIGIN},
    )
    assert started.status_code == 400
    fresh = await form_page(browser)  # purpose is "login"
    assert (await finish_email(browser, fresh, "123456")).status_code == 400
    again = await form_page(browser)  # the 400 error page cleared the context cookie
    assert (await browser.get("/admin/auth/email/code")).status_code == 400
    assert again  # the page still issues a token bound to the replacement context


async def test_oidc_transaction_cannot_complete_the_email_flow(browser, browser_idp):
    await start_oidc(browser, browser_idp)  # purpose is now "oidc"
    home = await browser.get("/admin/auth/sign-in?peek=1")  # replaces the cookie
    browser.cookies.delete(sessions.TRANSACTION_COOKIE, domain="portal.example.com", path="/admin")
    assert csrf(home)  # the page still renders a token for the discarded context
    assert (await browser.get("/admin/auth/email/code")).status_code == 400


async def test_another_browsers_csrf_token_and_context_cannot_verify(browser, client):
    """The proof is bound to the initiating browser from both directions."""
    token, code = await start_email(browser)
    stolen_cookie = browser.cookies.get(sessions.TRANSACTION_COOKIE)
    browser.cookies.clear()
    own_token = await form_page(browser)  # a second, "login"-purpose context
    assert (await finish_email(browser, token, code)).status_code == 403  # foreign CSRF token
    assert (await finish_email(browser, own_token, code)).status_code == 400  # wrong purpose
    async with SessionLocal() as db:
        proof = (await db.execute(select(AuthRequest))).scalar_one()
        assert proof.consumed_at is None
        assert proof.attempts == 0
    browser.cookies.clear()
    browser.cookies.set(
        sessions.TRANSACTION_COOKIE, stolen_cookie, domain="portal.example.com", path="/admin"
    )
    assert (await finish_email(browser, token, code)).status_code == 303


# --- code shape ------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "code", ["", "12345", "1234567", "12a456", "１２３４５６", "12 456"]
)
async def test_malformed_codes_never_spend_the_attempt_budget(browser, code):
    token, real = await start_email(browser)
    result = await finish_email(browser, token, code)
    assert result.status_code == 422
    assert "Enter the six-digit code from your email." in result.text
    async with SessionLocal() as db:
        assert (await db.execute(select(AuthRequest.attempts))).scalar_one() == 0
    assert (await finish_email(browser, token, real)).status_code == 303


# --- expiry sweep: the survivors --------------------------------------------------------- #


async def test_sweep_leaves_live_credentials_alone(browser):
    await web_login(browser)
    await browser.get("/admin/auth/sign-in")
    async with SessionLocal.begin() as db:
        assert await sessions.expire_browser_credentials(db) == 0
    assert await count(WebSession) == 1
    assert await count(WebAuthTransaction) == 1
    assert (await browser.get("/admin/")).status_code == 200


async def test_sweep_removes_only_the_expired_half_of_a_mixed_set(browser):
    await web_login(browser)
    await web_login(browser)  # rotation revokes the first session
    await browser.get("/admin/auth/sign-in")
    await browser.get("/admin/auth/sign-in")
    async with SessionLocal.begin() as db:
        stale = (await db.execute(select(WebAuthTransaction.id).limit(1))).scalar_one()
        await db.execute(
            update(WebAuthTransaction)
            .where(WebAuthTransaction.id == stale)
            .values(expires_at=security.now() - timedelta(seconds=1))
        )
    async with SessionLocal.begin() as db:
        assert await sessions.expire_browser_credentials(db) == 2  # one stale proof, one revoked
    assert await count(WebAuthTransaction) == 1
    async with SessionLocal() as db:
        remaining = (await db.execute(select(WebSession))).scalar_one()
        assert remaining.revoked_at is None
    assert (await browser.get("/admin/")).status_code == 200


async def test_concurrent_sweeps_do_not_double_count_or_deadlock(browser):
    for _ in range(6):
        await browser.get("/admin/auth/sign-in")
    async with SessionLocal.begin() as db:
        await db.execute(
            update(WebAuthTransaction).values(expires_at=security.now() - timedelta(seconds=1))
        )

    async def sweep():
        async with SessionLocal.begin() as db:
            return await sessions.expire_browser_credentials(db, batch_size=3)

    removed = await asyncio.wait_for(asyncio.gather(sweep(), sweep()), timeout=20)
    assert sum(removed) <= 6
    async with SessionLocal.begin() as db:
        assert sum(removed) + await sessions.expire_browser_credentials(db) == 6
    assert await count(WebAuthTransaction) == 0


# --- mid-request account changes --------------------------------------------------------- #


async def test_page_request_blocked_by_deactivation_cannot_return_a_page(browser):
    """current_session takes the same user lock as offboarding, so an in-flight page request
    that starts before the commit still observes the deactivation."""
    await web_login(browser)
    async with SessionLocal() as writer:
        async with writer.begin():
            user = (
                await writer.execute(select(User).with_for_update())
            ).scalar_one()
            task = asyncio.create_task(browser.get("/admin/"))
            await asyncio.sleep(0.1)
            assert not task.done(), "the page request did not wait for the user row lock"
            user.disabled_at = security.now()
    response = await asyncio.wait_for(task, timeout=10)
    assert response.status_code == 403
    assert "Contact your company owner" in response.text


async def test_page_request_blocked_by_account_wide_revocation_cannot_return_a_page(browser):
    await web_login(browser)
    async with SessionLocal() as writer:
        async with writer.begin():
            await writer.execute(select(User.id).with_for_update())
            task = asyncio.create_task(browser.get("/admin/"))
            await asyncio.sleep(0.1)
            assert not task.done(), "the page request did not wait for the user row lock"
            await writer.execute(update(WebSession).values(revoked_at=security.now()))
    response = await asyncio.wait_for(task, timeout=10)
    assert response.status_code == 401
    assert sessions.SESSION_COOKIE not in browser.cookies


# --- session rotation and CSRF lifetime --------------------------------------------------- #


async def test_csrf_token_from_a_rotated_session_cannot_act(browser):
    await web_login(browser)
    stale_token = csrf(await browser.get("/admin/"))
    await web_login(browser)
    fresh_token = csrf(await browser.get("/admin/"))
    assert stale_token != fresh_token
    stale = await browser.post(
        "/admin/auth/logout", data={"csrf_token": stale_token}, headers={"Origin": ORIGIN}
    )
    assert stale.status_code == 403
    assert (await browser.get("/admin/")).status_code == 200
    good = await browser.post(
        "/admin/auth/logout", data={"csrf_token": fresh_token}, headers={"Origin": ORIGIN}
    )
    assert good.status_code == 303


async def test_no_external_return_url_survives_the_email_flow(browser):
    page = await browser.get("/admin/auth/sign-in?next=https://evil.example.com/steal")
    assert "evil.example.com" not in page.text
    token = csrf(page)
    started = await raw_post(
        browser,
        "/admin/auth/email/start",
        f"csrf_token={token}&email=alice@example.com&next=https://evil.example.com".encode(),
    )
    assert started.status_code == 303
    assert started.headers["location"] == "/admin/auth/email/code"
    code = get_email_provider().sent["alice@example.com"]
    done = await finish_email(browser, token, code)
    assert done.status_code == 303
    assert done.headers["location"] == "/admin/"


# --- request surface boundaries ----------------------------------------------------------- #


async def test_admin_root_without_a_trailing_slash_reaches_sign_in(browser):
    response = await browser.get("/admin", follow_redirects=True)
    assert response.status_code == 200
    assert "Work email" in response.text
    for hop in [*response.history, response]:
        assert hop.headers["cache-control"] == "no-store"


async def test_oversized_query_string_is_refused_before_any_work(browser):
    response = await browser.get("/admin/auth/sign-in?padding=" + "x" * 9000)
    assert response.status_code == 400
    assert await count(WebAuthTransaction) == 0


@pytest.mark.parametrize(
    "target",
    [
        "/admin/static/../../config.py",
        "/admin/static/..%2f..%2fconfig.py",
        "/admin/static/%2e%2e/%2e%2e/config.py",
        "/admin/static/../templates/admin/base.html",
    ],
)
async def test_static_serving_cannot_escape_the_asset_directory(browser, target):
    response = await browser.get(target)
    assert response.status_code in {400, 404}
    assert "admin_portal_enabled" not in response.text
    assert "{% block" not in response.text
    # Control: the real asset under the mounted directory is served.
    assert (await browser.get("/admin/static/portal.css")).status_code == 200


@pytest.mark.parametrize(
    "endpoint",
    ["authorization_endpoint", "token_endpoint", "jwks_uri", "userinfo_endpoint"],
)
async def test_every_discovery_endpoint_must_be_https(browser, browser_idp, endpoint):
    """The endpoint check loops over four URLs; only the authorization one was covered."""
    import httpx

    from app.core import oidc

    original = browser_idp.handler

    def downgraded(request):
        if request.url.path.endswith("openid-configuration"):
            data = original(request).json()
            data[endpoint] = "http://idp.example.com/insecure"
            return httpx.Response(200, json=data)
        return original(request)

    oidc.reset()
    oidc._client = httpx.AsyncClient(transport=httpx.MockTransport(downgraded))
    page = await browser.get("/admin/auth/sign-in")
    result = await browser.post(
        "/admin/auth/oidc/start", headers={"Origin": ORIGIN}, data={"csrf_token": csrf(page)}
    )
    assert result.status_code == 503
    assert "sso-continue" not in result.text
    assert "insecure" not in result.text
    assert await count(WebAuthTransaction) == 1  # the pre-auth context, never an oidc one
    async with SessionLocal() as db:
        assert (await db.execute(select(WebAuthTransaction.purpose))).scalar_one() == "login"


# --- configuration: the fails-closed control ---------------------------------------------- #


def _portal_settings(**overrides) -> Settings:
    values = {
        "environment": "production",
        "jwt_secret": "x" * 40,
        "auth_dev_bypass": False,
        "email_provider": "smtp",
        "smtp_host": "smtp.example.com",
        "allowed_email_domains": "example.com",
        "admin_portal_enabled": True,
        "admin_base_url": ORIGIN,
        **overrides,
    }
    return Settings(_env_file=None, **values)


@pytest.mark.parametrize(
    "overrides",
    [
        {},
        {"admin_base_url": "https://portal.example.com:8443"},
        {"admin_portal_enabled": False, "admin_base_url": "http://localhost:8000"},
        {
            "oidc_issuer": ISSUER,
            "web_oidc_client_id": WEB_CLIENT,
            "web_oidc_redirect_uri": CALLBACK,
        },
        {
            "oidc_issuer": ISSUER,
            "web_oidc_client_id": WEB_CLIENT,
            "web_oidc_redirect_uri": CALLBACK,
            "web_oidc_client_secret": "s",
            "web_oidc_token_auth_method": "client_secret_basic",
        },
        {
            "email_provider": "disabled",
            "smtp_host": "",
            "oidc_issuer": ISSUER,
            "oidc_client_id": "native-client",
            "web_oidc_client_id": WEB_CLIENT,
            "web_oidc_redirect_uri": CALLBACK,
        },
    ],
)
def test_a_valid_portal_configuration_reports_no_problems(overrides):
    """Control for test_invalid_portal_configuration_fails_closed: without this, a checker
    that always returned a problem would pass every fails-closed case."""
    config = _portal_settings(**overrides)
    assert sessions.configuration_problems(config) == []
    check_production_runtime(config)  # does not raise


def test_local_http_portal_is_allowed_only_outside_production():
    local = {"admin_base_url": "http://localhost:8000"}
    development = _portal_settings(environment="development", **local)
    assert sessions.configuration_problems(development) == []
    assert sessions.configuration_problems(_portal_settings(**local))


async def test_a_misconfigured_portal_serves_503_and_does_nothing(browser, monkeypatch):
    monkeypatch.setattr(settings, "admin_base_url", "http://portal.example.com")
    for path in ("/admin/", "/admin/auth/sign-in"):
        response = await browser.get(path)
        assert response.status_code == 503
        assert response.headers["cache-control"] == "no-store"
        assert "Sign-in is temporarily unavailable" in response.text
    assert await count(WebAuthTransaction) == 0
    post = await browser.post(
        "/admin/auth/email/start", data={"email": "alice@example.com"}, headers={"Origin": ORIGIN}
    )
    assert post.status_code == 503
    assert await count(AuthRequest) == 0


# --- migration 0011 ------------------------------------------------------------------------ #


async def _tables_present() -> set[str]:
    async with SessionLocal() as db:
        rows = await db.execute(
            text(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = 'public' "
                "AND table_name IN ('web_session', 'web_auth_transaction')"
            )
        )
        return {row[0] for row in rows}


def _alembic():
    from alembic.config import Config

    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "migrations"))
    return config


async def test_migration_0011_round_trips_and_keeps_app_role_privileges():
    """A downgrade/upgrade cycle must restore the tables, their constraints, and the DML
    grants the app role connects with (the deployment relies on default privileges, not
    GRANT statements inside the migration)."""
    from alembic import command

    assert await _tables_present() == {"web_session", "web_auth_transaction"}
    config = _alembic()
    await asyncio.to_thread(command.downgrade, config, "0010")
    try:
        assert await _tables_present() == set()
    finally:
        await asyncio.to_thread(command.upgrade, config, "head")
    assert await _tables_present() == {"web_session", "web_auth_transaction"}

    # The least-privilege app role can still write and read both tables.
    async with SessionLocal.begin() as db:
        user = User(email="migration@example.com", full_name="Migration", role="owner")
        db.add(user)
        await db.flush()
        db.add(
            WebSession(
                user_id=user.id,
                token_hash="a" * 64,
                idle_expires_at=security.now() + timedelta(minutes=30),
                absolute_expires_at=security.now() + timedelta(hours=12),
            )
        )
        db.add(
            WebAuthTransaction(
                token_hash="b" * 64,
                purpose="login",
                expires_at=security.now() + timedelta(minutes=10),
            )
        )
    assert await count(WebSession) == 1
    assert await count(WebAuthTransaction) == 1

    # The purpose CHECK and the token_hash uniqueness survived the round trip.
    with pytest.raises(DBAPIError):
        async with SessionLocal.begin() as db:
            db.add(
                WebAuthTransaction(
                    token_hash="c" * 64,
                    purpose="not-a-purpose",
                    expires_at=security.now() + timedelta(minutes=10),
                )
            )
    with pytest.raises(IntegrityError):
        async with SessionLocal.begin() as db:
            db.add(
                WebAuthTransaction(
                    token_hash="b" * 64,
                    purpose="login",
                    expires_at=security.now() + timedelta(minutes=10),
                )
            )

    # Sessions are owned by their user: offboarding by deletion leaves no orphan rows.
    async with SessionLocal.begin() as db:
        await db.execute(text("DELETE FROM app_user WHERE email = 'migration@example.com'"))
    assert await count(WebSession) == 0


async def test_web_session_rows_are_deleted_with_their_user(browser, client):
    owner = await otp_login(client, "owner@example.com")
    admin = await otp_login(client, "alice@example.com")
    who = (await client.get("/v1/me", headers=auth(admin["access_token"]))).json()
    await client.patch(
        f"/v1/users/{who['id']}", headers=auth(owner["access_token"]), json={"role": "admin"}
    )
    assert (await web_login(browser)).status_code == 303
    assert await count(WebSession) == 1
    async with SessionLocal.begin() as db:
        await db.execute(text("DELETE FROM app_user WHERE id = :id"), {"id": uuid.UUID(who["id"])})
    assert await count(WebSession) == 0
    assert (await browser.get("/admin/")).status_code == 401


# --- worker wiring ------------------------------------------------------------------------- #


async def test_worker_sweep_is_scheduled_and_commits_its_deletions(browser):
    """The scheduled entry point, not just the core helper: a missing commit in the job
    wrapper would leave every expired credential in place while reporting success."""
    from arq.cron import CronJob

    from app import worker

    scheduled = {
        job.coroutine.__name__
        for job in worker.WorkerSettings.cron_jobs
        if isinstance(job, CronJob)
    }
    assert "sweep_browser_credentials" in scheduled

    await browser.get("/admin/auth/sign-in")
    async with SessionLocal.begin() as db:
        await db.execute(
            update(WebAuthTransaction).values(expires_at=security.now() - timedelta(seconds=1))
        )
    assert await worker.sweep_browser_credentials({}) == 1
    assert await count(WebAuthTransaction) == 0  # the job's own transaction committed


# --- contracts first proposed by review, now enforced ---------------------------------- #


async def test_duplicate_origin_headers_should_be_refused(browser):
    token = await form_page(browser)
    result = await browser.post(
        "/admin/auth/email/start",
        content=f"csrf_token={token}&email=alice@example.com".encode(),
        headers=[
            (b"content-type", FORM.encode()),
            (b"origin", ORIGIN.encode()),
            (b"origin", b"https://evil.example.com"),
        ],
    )
    assert result.status_code == 403
    assert await count(AuthRequest) == 0


async def test_signing_in_as_another_admin_revokes_the_previous_session(browser, client):
    owner = await otp_login(client, "owner@example.com")
    other = await otp_login(client, "alice@example.com")
    who = (await client.get("/v1/me", headers=auth(other["access_token"]))).json()
    await client.patch(
        f"/v1/users/{who['id']}", headers=auth(owner["access_token"]), json={"role": "admin"}
    )
    await web_login(browser, "owner@example.com")
    replaced = browser.cookies.get(sessions.SESSION_COOKIE)
    assert (await web_login(browser, "alice@example.com")).status_code == 303
    browser.cookies.set(
        sessions.SESSION_COOKIE, replaced, domain="portal.example.com", path="/admin"
    )
    assert (await browser.get("/admin/")).status_code == 401


async def test_cors_never_applies_to_the_admin_surface(monkeypatch):
    import importlib

    import httpx

    monkeypatch.setattr(settings, "cors_origins", ["https://partner.example.com"])
    monkeypatch.setattr(settings, "admin_portal_enabled", True)
    monkeypatch.setattr(settings, "admin_base_url", ORIGIN)
    import app.main

    module = importlib.reload(app.main)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=module.app), base_url=ORIGIN
        ) as client:
            page = await client.get(
                "/admin/auth/sign-in", headers={"Origin": "https://partner.example.com"}
            )
        assert "access-control-allow-origin" not in {k.lower() for k in page.headers}
    finally:
        monkeypatch.undo()
        importlib.reload(app.main)


# --- the identity-failure copy a signing-in admin actually sees ---------------------------- #


async def test_disallowed_domain_shows_domain_copy_and_sends_nothing(browser, monkeypatch):
    monkeypatch.setattr(settings, "allowed_email_domains", "acme.com")
    get_email_provider().sent.clear()
    token = await form_page(browser)
    result = await raw_post(
        browser,
        "/admin/auth/email/start",
        f"csrf_token={token}&email=alice@example.com".encode(),
    )
    assert result.status_code == 403
    assert "This email domain is not permitted" in result.text
    assert "alice@example.com" not in result.text  # never reflect the submitted address
    assert await count(AuthRequest) == 0
    assert "alice@example.com" not in get_email_provider().sent


async def test_deactivated_account_shows_account_copy_without_confirming_it_exists(
    browser, client
):
    owner = await otp_login(client, "owner@example.com")
    other = await otp_login(client, "alice@example.com")
    who = (await client.get("/v1/me", headers=auth(other["access_token"]))).json()
    assert (
        await client.patch(
            f"/v1/users/{who['id']}",
            headers=auth(owner["access_token"]),
            json={"disabled": True},
        )
    ).status_code == 200
    get_email_provider().sent.clear()
    token = await form_page(browser)
    result = await raw_post(
        browser,
        "/admin/auth/email/start",
        f"csrf_token={token}&email=alice@example.com".encode(),
    )
    assert result.status_code == 401
    assert "This account cannot sign in" in result.text
    assert "alice@example.com" not in get_email_provider().sent


async def test_throttled_resend_reuses_the_pending_code_and_issues_one_proof(browser):
    """The browser that asked for the code is sent back to enter it; no second proof is minted
    and nothing is re-sent. (Another browser sees the wait message: test_web_sign_in_resume.)"""
    await start_email(browser)
    token = await form_page(browser)
    result = await raw_post(
        browser,
        "/admin/auth/email/start",
        f"csrf_token={token}&email=alice@example.com".encode(),
    )
    assert result.status_code == 303
    assert result.headers["location"] == "/admin/auth/email/code?resumed=1"
    assert await count(AuthRequest) == 1


# --- routes that must disappear when their sign-in method is off --------------------------- #


async def test_the_local_code_page_says_where_the_code_is(browser, browser_idp, monkeypatch):
    """AI-4124: with the console provider in development no email is sent, yet the page said
    "Check your email". It names the server log and `make otp` there, and nowhere else."""
    await start_email(browser)
    page = await browser.get("/admin/auth/email/code")
    assert "Check your email." in page.text and "make otp" not in page.text
    monkeypatch.setattr(settings, "environment", "development")
    monkeypatch.setattr(settings, "email_provider", "console")
    page = await browser.get("/admin/auth/email/code")
    assert page.status_code == 200
    assert "Find your sign-in code." in page.text and "Check your email" not in page.text
    assert "<code>make otp</code>" in page.text
    monkeypatch.setattr(settings, "environment", "production")
    page = await browser.get("/admin/auth/email/code")
    assert "Check your email." in page.text and "make otp" not in page.text


async def test_email_code_page_renders_then_disappears_when_email_is_off(
    browser, browser_idp, monkeypatch
):
    """With SSO still configured, turning email off is a valid configuration, so the email
    routes must 404 rather than take the whole portal down."""
    token, _ = await start_email(browser)
    page = await browser.get("/admin/auth/email/code")
    assert page.status_code == 200
    assert "Check your email." in page.text
    assert csrf(page) == token  # the same pre-auth context, not a new one
    monkeypatch.setattr(settings, "email_provider", "disabled")
    assert (await browser.get("/admin/auth/email/code")).status_code == 404
    assert (await finish_email(browser, token, "123456")).status_code == 404


async def test_oidc_start_is_absent_without_a_browser_client(browser):
    """The `browser` fixture leaves WEB_OIDC_CLIENT_ID unset, so SSO must not be startable."""
    token = await form_page(browser)
    result = await browser.post(
        "/admin/auth/oidc/start", data={"csrf_token": token}, headers={"Origin": ORIGIN}
    )
    assert result.status_code == 404
    assert "Continue with SSO" not in (await browser.get("/admin/auth/sign-in")).text


async def test_oidc_callback_is_absent_once_the_browser_client_is_removed(
    browser, browser_idp, monkeypatch
):
    params = await start_oidc(browser, browser_idp)
    # Both must go: a client id without its callback is a misconfiguration, not a disabled
    # method, and the boundary answers 503 for that (asserted below).
    monkeypatch.setattr(settings, "web_oidc_client_id", "")
    assert (await browser.get("/admin/auth/oidc/callback", params=params)).status_code == 503
    monkeypatch.setattr(settings, "web_oidc_redirect_uri", "")
    result = await browser.get("/admin/auth/oidc/callback", params=params)
    assert result.status_code == 404
    assert browser_idp.token_calls == 0


# --- unreadable transaction payloads ------------------------------------------------------- #


async def test_corrupted_email_payload_ends_the_sign_in(browser):
    token, code = await start_email(browser)
    async with SessionLocal.begin() as db:
        await db.execute(update(WebAuthTransaction).values(encrypted_payload="not-a-token"))
    result = await finish_email(browser, token, code)
    assert result.status_code == 400
    assert await count(WebAuthTransaction) == 0  # the unusable context is discarded
    assert sessions.TRANSACTION_COOKIE not in browser.cookies
    async with SessionLocal() as db:
        assert (await db.execute(select(AuthRequest.consumed_at))).scalar_one() is None


async def test_corrupted_oidc_payload_ends_the_sign_in_without_an_exchange(browser, browser_idp):
    params = await start_oidc(browser, browser_idp)
    async with SessionLocal.begin() as db:
        await db.execute(update(WebAuthTransaction).values(encrypted_payload="not-a-token"))
    result = await browser.get("/admin/auth/oidc/callback", params=params)
    assert result.status_code == 400
    assert browser_idp.token_calls == 0
    assert await count(WebAuthTransaction) == 0
    assert await count(WebSession) == 0


# --- callback parameters that must never reach the token endpoint -------------------------- #


@pytest.mark.parametrize(
    "mutate",
    [
        pytest.param({"error": "access_denied"}, id="provider-reported-error"),
        pytest.param({"error_description": "x", "error": "consent_required"}, id="error-pair"),
        pytest.param({"code": ""}, id="empty-code"),
        pytest.param({"code": "y" * 4097}, id="oversized-code"),
        pytest.param({"iss": "https://evil.example.com"}, id="wrong-issuer-hint"),
    ],
)
async def test_bad_callback_parameters_are_refused_and_consume_the_context(
    browser, browser_idp, mutate
):
    params = await start_oidc(browser, browser_idp)
    result = await browser.get("/admin/auth/oidc/callback", params={**params, **mutate})
    assert result.status_code == 400
    assert browser_idp.token_calls == 0
    assert sessions.SESSION_COOKIE not in browser.cookies
    assert await count(WebAuthTransaction) == 0  # a browser-bound callback is single use
    # The consumed context cannot be reused with clean parameters afterwards.
    assert (await browser.get("/admin/auth/oidc/callback", params=params)).status_code == 400
    assert browser_idp.token_calls == 0


async def test_duplicated_callback_code_is_refused(browser, browser_idp):
    params = await start_oidc(browser, browser_idp)
    query = f"state={params['state']}&code={params['code']}&code=second"
    result = await browser.get("/admin/auth/oidc/callback?" + query)
    assert result.status_code == 400
    assert browser_idp.token_calls == 0


@pytest.mark.parametrize(
    "setting", ["web_oidc_client_id", "web_oidc_redirect_uri", "oidc_issuer"]
)
async def test_identity_config_changed_mid_flow_invalidates_the_callback(
    browser, browser_idp, monkeypatch, setting
):
    """The transaction records the client/callback/issuer it was started with; a redeploy
    that changes any of them must not let an in-flight sign-in complete."""
    params = await start_oidc(browser, browser_idp)
    monkeypatch.setattr(settings, setting, "https://changed.example.com/x")
    result = await browser.get("/admin/auth/oidc/callback", params=params)
    # 400 (recorded value no longer matches) or 503 (the new value is itself invalid); the
    # invariant is that no code is exchanged and no session appears.
    assert result.status_code in {400, 503}, result.status_code
    assert browser_idp.token_calls == 0
    assert await count(WebSession) == 0
    assert sessions.SESSION_COOKIE not in browser.cookies


# --- untrusted operator-supplied links ----------------------------------------------------- #


@pytest.mark.parametrize(
    "url", ["https://[::1", "javascript:alert(1)", "http://privacy.example.com", "", "not a url"]
)
async def test_an_unusable_privacy_url_is_dropped_not_rendered(browser, monkeypatch, url):
    monkeypatch.setattr(settings, "privacy_policy_url", url)
    page = await browser.get("/admin/auth/sign-in")
    assert page.status_code == 200
    assert "Privacy policy" not in page.text
    assert "javascript:" not in page.text


async def test_a_valid_privacy_url_is_rendered(browser, monkeypatch):
    """Control: the drop above is a validity check, not a broken feature."""
    monkeypatch.setattr(settings, "privacy_policy_url", "https://privacy.example.com/policy")
    page = await browser.get("/admin/auth/sign-in")
    assert 'href="https://privacy.example.com/policy"' in page.text
    assert "Privacy policy" in page.text


# --- the access-log filter is installed process-wide --------------------------------------- #


def _access_record(args):
    return logging.LogRecord(
        "uvicorn.access", logging.INFO, __file__, 1, '%s "%s %s HTTP/%s" %d', args, None
    )


def test_log_filter_leaves_non_admin_access_lines_untouched():
    """The filter is added to the shared uvicorn.access logger, so it must not rewrite the
    native API's log lines — /v1 query strings are the operator's debugging signal."""
    record = _access_record(("client", "GET", "/v1/events?archived=true", "1.1", 200))
    assert RedactAdminQuery().filter(record)
    assert "/v1/events?archived=true" in record.getMessage()


@pytest.mark.parametrize(
    "args",
    [
        (),
        ("client", "GET", "/admin/auth/oidc/callback?code=SECRET", "1.1"),
        ("client", "GET", None, "1.1", 200),
        ("/admin/auth/oidc/callback?code=SECRET",),
    ],
)
def test_log_filter_tolerates_unexpected_record_shapes(args):
    """A future uvicorn change to the access-log arguments must not raise inside logging."""
    record = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1, "%s", args, None)
    assert RedactAdminQuery().filter(record) is True


def test_admin_log_filter_is_installed_on_the_shared_logger():
    installed = [f for f in logging.getLogger("uvicorn.access").filters]
    assert any(isinstance(f, RedactAdminQuery) for f in installed), installed


# --- error pages keep the navigation only for a live manager session (AI-4124) ------------ #

NAV = 'aria-label="Management"'


async def _session_row() -> WebSession:
    async with SessionLocal() as db:
        return (await db.execute(select(WebSession))).scalars().one()


async def _set_session(**values) -> None:
    async with SessionLocal() as db, db.begin():
        await db.execute(update(WebSession).values(**values))


async def _set_user(email: str, **values) -> None:
    async with SessionLocal() as db, db.begin():
        await db.execute(update(User).where(User.email == email).values(**values))


async def test_an_error_page_shows_the_navigation_only_while_the_session_could_be_used(browser):
    """signed_in_manager must agree with current_session on every way a session dies: a page
    must never show the navigation (with a working Sign out) to a session the routes refuse."""
    await web_login(browser, "owner@example.com")
    assert NAV in (await browser.get("/admin/no-such-page")).text  # the live control
    row = await _session_row()
    past = security.now() - timedelta(seconds=1)
    dead = (
        {"revoked_at": security.now()},
        {"idle_expires_at": past},
        {"absolute_expires_at": past},
    )
    for values in dead:
        await _set_session(**values)
        page = await browser.get("/admin/no-such-page")
        assert page.status_code == 404 and NAV not in page.text, values
        assert "Return to sign-in" in page.text and "Back to events" not in page.text, values
        await _set_session(
            revoked_at=None,
            idle_expires_at=row.idle_expires_at,
            absolute_expires_at=row.absolute_expires_at,
        )
    await _set_user("owner@example.com", disabled_at=security.now())
    page = await browser.get("/admin/no-such-page")
    assert page.status_code == 404 and NAV not in page.text
    await _set_user("owner@example.com", disabled_at=None, role="admin")
    page = await browser.get("/admin/no-such-page")
    assert NAV in page.text and 'href="/admin/events">Back to events</a>' in page.text


async def test_an_error_page_neither_extends_nor_revokes_the_session(browser):
    """The docstring promises no expiry extension: an admin idling on error pages (a bookmarked
    stale link, a crawler reusing the cookie) must still time out on schedule."""
    await web_login(browser, "owner@example.com")
    before = await _session_row()
    for path in ("/admin/no-such-page", "/admin/leads/not-a-uuid"):
        page = await browser.get(path)
        assert page.status_code in (404, 422) and NAV in page.text, path
    after = await _session_row()
    assert (after.idle_expires_at, after.absolute_expires_at, after.revoked_at) == (
        before.idle_expires_at,
        before.absolute_expires_at,
        None,
    )


async def test_sign_out_from_an_error_page_ends_the_session(browser):
    """The navigation an error page now shows carries the masthead's Sign out form; its CSRF
    token must be the session's, or the button would only produce another error page."""
    await web_login(browser, "owner@example.com")
    page = await browser.get("/admin/no-such-page")
    assert NAV in page.text
    r = await browser.post(
        "/admin/auth/logout", headers={"Origin": ORIGIN}, data={"csrf_token": csrf(page)}
    )
    assert r.status_code == 303 and r.headers["location"] == "/admin/auth/sign-in"
    assert (await _session_row()).revoked_at is not None


async def test_an_error_page_stays_signed_out_when_the_session_lookup_fails(
    browser, monkeypatch
):
    """Chrome only: a database failure or a hostile cookie must give the plain signed-out
    error page with its own status, never a 500 or a leaked exception."""
    await web_login(browser, "owner@example.com")

    async def broken(db, secret):
        raise DBAPIError("SELECT secret", {}, Exception("connection refused to db:5432"))

    monkeypatch.setattr(sessions, "signed_in_manager", broken)
    page = await browser.get("/admin/no-such-page")
    assert page.status_code == 404 and NAV not in page.text
    assert "5432" not in page.text and "SELECT" not in page.text
    monkeypatch.undo()
    browser.cookies.clear()
    browser.cookies.set(sessions.SESSION_COOKIE, "x" * 200)  # over signed_in_manager's bound
    page = await browser.get("/admin/no-such-page")
    assert page.status_code == 404 and NAV not in page.text
