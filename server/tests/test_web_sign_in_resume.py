"""Going back to the sign-in page after a code was sent must not strand the person behind the
resend throttle: the same browser is routed back to the code it already holds, another browser
still sees the throttle, and a code with no guesses left is not resumed."""

import asyncio
import json
import time
import uuid
from datetime import timedelta

import httpx
import pytest
from cryptography.fernet import Fernet
from sqlalchemy import func, select, update

from app.config import settings
from app.core import auth, security
from app.core import web_sessions as sessions
from app.core.email import get_email_provider
from app.database import SessionLocal
from app.main import app
from app.models import AuthRequest, WebAuthTransaction
from tests.helpers import otp_login
from tests.test_web_auth import ORIGIN, csrf, finish_email, start_email, start_oidc
from tests.test_web_auth import browser as browser  # noqa: PLC0414 — reused fixture
from tests.test_web_auth import browser_idp as browser_idp  # noqa: PLC0414 — reused fixture

THROTTLED = (
    "A code was sent to this address less than a minute ago. Wait a minute, then request another."
)


async def _start(browser, email):
    page = await browser.get("/admin/auth/sign-in")
    response = await browser.post(
        "/admin/auth/email/start",
        data={"csrf_token": csrf(page), "email": email},
        headers={"Origin": ORIGIN},
    )
    return page, response


async def test_the_same_browser_is_sent_back_to_the_code_it_already_has(browser, client):
    await otp_login(client, "owner@example.com")
    _, code = await start_email(browser, "owner@example.com")
    # "Start again with another email", then the same address within the throttle window.
    page, again = await _start(browser, "owner@example.com")
    assert again.status_code == 303, again.text
    assert again.headers["location"] == "/admin/auth/email/code?resumed=1"
    assert get_email_provider().sent["owner@example.com"] == code  # nothing re-sent
    code_page = await browser.get(again.headers["location"])
    assert code_page.status_code == 200
    assert "We already sent a code to this address. Enter that code." in code_page.text
    # The CSRF token rotated with the transaction; the original code still signs in.
    assert (await finish_email(browser, csrf(page), code)).status_code == 303
    assert (await browser.get("/admin/")).status_code == 200


async def test_the_code_survives_reloads_of_the_sign_in_page(browser, client):
    """The carried proof sits on a "login" row after the first hop; reloading, Back, or
    "Return to sign-in" from an error page must not drop it."""
    await otp_login(client, "owner@example.com")
    _, code = await start_email(browser, "owner@example.com")
    for _ in range(3):
        assert (await browser.get("/admin/auth/sign-in")).status_code == 200
    page, again = await _start(browser, "owner@example.com")
    assert again.status_code == 303
    assert again.headers["location"] == "/admin/auth/email/code?resumed=1"
    assert (await finish_email(browser, csrf(page), code)).status_code == 303
    async with SessionLocal() as db:
        rows = select(func.count()).select_from(WebAuthTransaction)
        assert (await db.execute(rows)).scalar_one() == 0


async def test_another_browser_sees_the_throttle_and_gets_no_code_page(browser, client):
    """The proof id lives only in the requesting browser's transaction. A second browser typing
    the same address gets the throttle message, not a way into the pending code."""
    await otp_login(client, "owner@example.com")
    await start_email(browser, "owner@example.com")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as other:
        _, response = await _start(other, "owner@example.com")
        assert response.status_code == 429
        assert THROTTLED in response.text
        assert (await other.get("/admin/auth/email/code")).status_code == 400


async def test_a_code_with_no_guesses_left_is_not_resumed(browser, client):
    await otp_login(client, "owner@example.com")
    token, code = await start_email(browser, "owner@example.com")
    wrong = "000000" if code != "000000" else "000001"
    for _ in range(settings.otp_max_attempts):
        assert (await finish_email(browser, token, wrong)).status_code == 401
    _, again = await _start(browser, "owner@example.com")
    assert again.status_code == 429 and THROTTLED in again.text


async def test_a_pending_code_for_another_address_is_not_resumed(browser, client):
    """The carried proof belongs to the address it was sent to; a different address in the
    same browser gets its own code, and the transaction now points at that code only."""
    await otp_login(client, "owner@example.com")
    await otp_login(client, "member@example.com")
    _, owner_code = await start_email(browser, "owner@example.com")
    page, other = await _start(browser, "member@example.com")
    assert other.status_code == 303 and other.headers["location"] == "/admin/auth/email/code"
    assert (await browser.get("/admin/auth/email/code")).status_code == 200
    member_code = get_email_provider().sent["member@example.com"]
    assert (await finish_email(browser, csrf(page), owner_code)).status_code == 401
    # The member's own code is accepted for the proof, then refused a management session.
    assert (await finish_email(browser, csrf(page), member_code)).status_code == 403


async def test_sign_in_page_still_rotates_and_tolerates_junk_cookies(browser):
    first = await browser.get("/admin/auth/sign-in")
    second = await browser.get("/admin/auth/sign-in")
    assert csrf(first) != csrf(second)
    browser.cookies.set(
        sessions.TRANSACTION_COOKIE, "x" * 300, domain="portal.example.com", path="/admin"
    )
    assert (await browser.get("/admin/auth/sign-in")).status_code == 200


@pytest.mark.parametrize(
    ("seconds", "phrase"),
    [(60, "a minute"), (120, "2 minutes"), (45, "45 seconds"), (1, "1 second")],
)
def test_wait_phrase(seconds, phrase):
    from app.web.app import _wait_phrase

    assert _wait_phrase(seconds) == phrase


async def test_the_code_page_never_promises_more_than_the_transaction_allows(
    browser, client, monkeypatch
):
    """A longer OTP life does not extend the carried payload's read TTL, so the copy caps there."""
    await otp_login(client, "owner@example.com")
    monkeypatch.setattr(settings, "otp_ttl_seconds", 3600)
    await start_email(browser, "owner@example.com")
    page = await browser.get("/admin/auth/email/code")
    assert "expires after 10 minutes." in page.text and "1 hour" not in page.text


# --------------------------------------------------------------------------- #
# Added by the tester pass: the states a carried proof can be in, the shapes a
# carried payload can arrive in, and the bookkeeping the carry-forward leaves behind.
# --------------------------------------------------------------------------- #


async def _proof_ids() -> set:
    async with SessionLocal() as db:
        return set((await db.execute(select(AuthRequest.id))).scalars())


async def _transactions() -> list:
    async with SessionLocal() as db:
        return list((await db.execute(select(WebAuthTransaction))).scalars())


async def _code_page(browser):
    return await browser.get("/admin/auth/email/code")


RESUMED_NOTICE = "We already sent a code to this address. Enter that code."


async def test_an_expired_code_is_replaced_rather_than_resumed(browser, client):
    """A proof past its expiry can never sign anyone in, so carrying it forward must not send
    the person to a code page holding a dead code: they get a fresh code instead."""
    await otp_login(client, "owner@example.com")
    _, dead_code = await start_email(browser, "owner@example.com")
    expired = await _proof_ids()
    async with SessionLocal.begin() as db:
        await db.execute(
            update(AuthRequest).values(expires_at=security.now() - timedelta(seconds=1))
        )

    page, again = await _start(browser, "owner@example.com")
    assert again.status_code == 303, again.text
    assert again.headers["location"] == "/admin/auth/email/code"  # no ?resumed=1
    live = await _proof_ids()
    assert len(live) == 1 and live.isdisjoint(expired)  # the dead proof was replaced, not reused

    code_page = await _code_page(browser)
    assert code_page.status_code == 200
    assert RESUMED_NOTICE not in code_page.text
    fresh = get_email_provider().sent["owner@example.com"]
    assert (await finish_email(browser, csrf(page), dead_code)).status_code in {400, 401}
    assert (await finish_email(browser, csrf(page), fresh)).status_code == 303


async def test_a_consumed_code_is_replaced_rather_than_resumed(browser, client):
    """The code was already spent (another tab, a shared link). Resuming onto it would show a
    code page that can never succeed."""
    await otp_login(client, "owner@example.com")
    _, spent_code = await start_email(browser, "owner@example.com")
    consumed = await _proof_ids()
    async with SessionLocal.begin() as db:
        await db.execute(update(AuthRequest).values(consumed_at=security.now()))

    page, again = await _start(browser, "owner@example.com")
    assert again.status_code == 303, again.text
    assert again.headers["location"] == "/admin/auth/email/code"  # no ?resumed=1
    live = await _proof_ids()
    assert len(live) == 1 and live.isdisjoint(consumed)
    assert RESUMED_NOTICE not in (await _code_page(browser)).text
    fresh = get_email_provider().sent["owner@example.com"]
    assert (await finish_email(browser, csrf(page), spent_code)).status_code in {400, 401}
    assert (await finish_email(browser, csrf(page), fresh)).status_code == 303


def _foreign_key_token() -> str:
    return Fernet(Fernet.generate_key()).encrypt(b'{"auth_request_id": "x"}').decode()


def _stale_token() -> str:
    """A genuine payload minted before the Fernet read TTL. The carry-forward gives the
    transaction a fresh 10 minutes but cannot refresh the token inside it."""
    minted = int(time.time()) - sessions.TRANSACTION_TTL - 60
    return (
        sessions._cipher()
        .encrypt_at_time(json.dumps({"auth_request_id": str(uuid.uuid4())}).encode(), minted)
        .decode()
    )


@pytest.mark.parametrize(
    ("name", "make_payload"),
    [
        ("not a token at all", lambda: "garbage-not-a-fernet-token"),
        ("empty-ish whitespace", lambda: "   "),
        ("truncated real token", lambda: sessions.protect_payload({"auth_request_id": "x"})[:20]),
        ("encrypted with another key", _foreign_key_token),
        ("valid token, no proof id", lambda: sessions.protect_payload({})),
        ("valid token, unparsable id", lambda: sessions.protect_payload({"auth_request_id": "no"})),
        ("valid token, wrong json shape", lambda: sessions.protect_payload(["auth_request_id"])),
        ("valid token, id is null", lambda: sessions.protect_payload({"auth_request_id": None})),
        ("genuine token past its read TTL", _stale_token),
    ],
)
async def test_a_tampered_carried_payload_degrades_to_the_throttle_never_a_500(
    browser, client, name, make_payload
):
    """Whatever ends up in the carried payload — corruption, truncation, a forgery encrypted
    under someone else's key — the throttled request must answer with the ordinary throttle
    page. A 500 here would hand an anonymous caller a crash and lose the sign-in form."""
    await otp_login(client, "owner@example.com")
    await start_email(browser, "owner@example.com")
    await browser.get("/admin/auth/sign-in")  # carries the proof into a fresh login transaction
    async with SessionLocal.begin() as db:
        await db.execute(
            update(WebAuthTransaction)
            .where(WebAuthTransaction.purpose == "login")
            .values(encrypted_payload=make_payload())
        )

    page, again = await _start(browser, "owner@example.com")
    assert again.status_code == 429, f"{name}: {again.status_code}"
    assert THROTTLED in again.text
    assert "auth_request_id" not in again.text and "Traceback" not in again.text
    # The throttle page is not a dead end: its form still works for another address.
    other = await browser.post(
        "/admin/auth/email/start",
        data={"csrf_token": csrf(again), "email": "someone-else@example.com"},
        headers={"Origin": ORIGIN},
    )
    assert other.status_code == 303


async def test_sso_start_still_works_when_the_login_transaction_carries_a_code(
    browser, browser_idp, client
):
    """Carrying an email proof into the login transaction must not poison the SSO branch, which
    writes its own payload over the same row."""
    await start_email(browser, "someone@example.com")
    params = await start_oidc(browser, browser_idp)  # its GET /auth/sign-in does the carry-forward
    async with SessionLocal() as db:
        row = (await db.execute(select(WebAuthTransaction))).scalar_one()
        payload = sessions.read_payload(row)
    assert row.purpose == "oidc"
    assert "auth_request_id" not in payload  # the email proof did not ride into the SSO exchange
    assert payload["verifier"] and payload["state"] and payload["nonce"]

    result = await browser.get("/admin/auth/oidc/callback", params=params)
    assert result.status_code == 303, result.text
    assert result.headers["location"] == "/admin/"
    assert (await browser.get("/admin/")).status_code == 200
    assert browser_idp.token_calls == 1


async def test_an_sso_payload_is_never_carried_into_the_next_transaction(
    browser, browser_idp, client
):
    """take_pending_email now adopts "login" rows as well as "email" ones. An in-flight SSO
    payload (verifier, state, nonce) must stay outside that widened net: carrying it forward
    would keep a live authorization exchange alive across a transaction the user abandoned."""
    params = await start_oidc(browser, browser_idp)
    await browser.get("/admin/auth/sign-in")
    live = security.hash_token(browser.cookies.get(sessions.TRANSACTION_COOKIE))
    (row,) = [row for row in await _transactions() if row.token_hash == live]
    assert row.purpose == "login" and row.encrypted_payload is None
    assert (await browser.get("/admin/auth/oidc/callback", params=params)).status_code == 400
    assert browser_idp.token_calls == 0


async def test_carry_forward_moves_the_proof_and_leaves_one_live_transaction(browser, client):
    """One browser, one live transaction row at every step: the email row is removed when its
    payload is carried, never orphaned alongside the new one."""
    await otp_login(client, "owner@example.com")
    page = await browser.get("/admin/auth/sign-in")
    (first,) = await _transactions()
    assert first.purpose == "login" and first.encrypted_payload is None

    started = await browser.post(
        "/admin/auth/email/start",
        data={"csrf_token": csrf(page), "email": "owner@example.com"},
        headers={"Origin": ORIGIN},
    )
    assert started.status_code == 303
    (issued,) = await _transactions()
    assert issued.id == first.id and issued.purpose == "email"
    carried = issued.encrypted_payload
    assert carried is not None

    # Reloading the page repeatedly must hand the proof on, not stack up carrying rows: a
    # "login" row that holds a payload is now adoptable, so a leak here would grow per reload.
    seen = {first.id}
    for _ in range(3):
        back = await browser.get("/admin/auth/sign-in")
        (rotated,) = await _transactions()  # the row it came from is gone, one row survives
        assert rotated.id not in seen
        assert rotated.token_hash != first.token_hash  # the browser credential really rotated
        assert rotated.purpose == "login"
        assert rotated.encrypted_payload == carried  # byte-identical; no re-encryption needed
        seen.add(rotated.id)

    again = await browser.post(
        "/admin/auth/email/start",
        data={"csrf_token": csrf(back), "email": "owner@example.com"},
        headers={"Origin": ORIGIN},
    )
    assert again.status_code == 303, again.text
    assert again.headers["location"] == "/admin/auth/email/code?resumed=1"
    (resumed,) = await _transactions()
    assert resumed.purpose == "email" and resumed.encrypted_payload == carried
    async with SessionLocal() as db:
        assert (await db.execute(select(func.count()).select_from(AuthRequest))).scalar_one() == 1


@pytest.mark.parametrize(
    ("typed_first", "typed_again"),
    [
        ("Owner@Example.com", "owner@example.com"),
        ("owner@example.com", "OWNER@EXAMPLE.COM"),
        ("OwNeR@example.com", "oWnEr@example.com"),
    ],
)
async def test_resume_matches_the_address_whatever_the_capitalisation(
    browser, client, typed_first, typed_again
):
    """Codes are stored against the lowercased address, so the person who typed a capital is the
    same person; they must be resumed, not throttled out of their own code."""
    await otp_login(client, "owner@example.com")
    page = await browser.get("/admin/auth/sign-in")
    first = await browser.post(
        "/admin/auth/email/start",
        data={"csrf_token": csrf(page), "email": typed_first},
        headers={"Origin": ORIGIN},
    )
    assert first.status_code == 303, first.text
    code = get_email_provider().sent["owner@example.com"]

    page, again = await _start(browser, typed_again)
    assert again.status_code == 303, again.text
    assert again.headers["location"] == "/admin/auth/email/code?resumed=1"
    assert get_email_provider().sent["owner@example.com"] == code  # nothing re-sent
    assert (await finish_email(browser, csrf(page), code)).status_code == 303


async def test_an_expired_transaction_never_hands_its_proof_to_the_next_one(browser, client):
    """take_pending_email only adopts a live transaction. An expired one is not a credential."""
    await otp_login(client, "owner@example.com")
    await start_email(browser, "owner@example.com")
    async with SessionLocal.begin() as db:
        await db.execute(
            update(WebAuthTransaction).values(expires_at=security.now() - timedelta(seconds=1))
        )

    page, again = await _start(browser, "owner@example.com")
    assert again.status_code == 429
    assert THROTTLED in again.text
    (live,) = await _transactions()
    assert live.purpose == "login" and live.encrypted_payload is None
    assert (await _code_page(browser)).status_code == 400  # and no way onto the code page


async def test_code_pending_is_true_only_while_the_code_can_still_sign_that_person_in(db_session):
    """Each clause of the helper, on its own: the HTTP tests can only reach some of these,
    because start_email_code purges expired and consumed proofs before the throttle fires."""
    proof = await auth.start_email_code(db_session, "unit@example.com")
    assert await auth.code_pending(db_session, proof.id, "unit@example.com")
    assert await auth.code_pending(db_session, proof.id, "UNIT@Example.com")
    assert not await auth.code_pending(db_session, uuid.uuid4(), "unit@example.com")
    assert not await auth.code_pending(db_session, proof.id, "other@example.com")

    proof.attempts = settings.otp_max_attempts - 1
    await db_session.flush()
    assert await auth.code_pending(db_session, proof.id, "unit@example.com")  # last guess counts
    proof.attempts = settings.otp_max_attempts
    await db_session.flush()
    assert not await auth.code_pending(db_session, proof.id, "unit@example.com")

    proof.attempts = 0
    proof.expires_at = security.now() - timedelta(seconds=1)
    await db_session.flush()
    assert not await auth.code_pending(db_session, proof.id, "unit@example.com")

    proof.expires_at = security.now() + timedelta(minutes=5)
    proof.consumed_at = security.now()
    await db_session.flush()
    assert not await auth.code_pending(db_session, proof.id, "unit@example.com")


async def test_a_double_submit_does_not_strand_the_browser_behind_the_throttle(browser, client):
    """Double-submit — an impatient second click on "Send sign-in code", or a retrying tab.

    One code is sent, which is right. But the losing request renders the 400 "Sign-in has expired"
    page, and error_page clears the transaction cookie on every 400 (app/web/views.py). The live
    proof is orphaned, so the next visit has nothing to carry forward and the person meets exactly
    the throttle dead end this change exists to remove.
    """
    await otp_login(client, "owner@example.com")
    page = await browser.get("/admin/auth/sign-in")
    body = {"csrf_token": csrf(page), "email": "owner@example.com"}
    results = await asyncio.wait_for(
        asyncio.gather(
            *[
                browser.post("/admin/auth/email/start", data=body, headers={"Origin": ORIGIN})
                for _ in range(2)
            ]
        ),
        timeout=20,
    )
    statuses = [r.status_code for r in results]
    assert set(statuses) <= {303, 400} and 303 in statuses, statuses  # never a 500
    async with SessionLocal() as db:
        assert (await db.execute(select(func.count()).select_from(AuthRequest))).scalar_one() == 1
    code = get_email_provider().sent["owner@example.com"]

    # The ordinary recovery: go back to the sign-in page and ask for the same address again.
    page, again = await _start(browser, "owner@example.com")
    assert again.status_code == 303, again.text  # currently 429: stranded for the full minute
    assert (await finish_email(browser, csrf(page), code)).status_code == 303
