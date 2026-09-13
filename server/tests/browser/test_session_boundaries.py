"""Browser-only session guarantees: the cookie contract as Chromium actually stores it, and
the private page never coming back out of history after sign-out.

The backend tests assert the Set-Cookie header text and the no-store response headers; only a
real browser proves the engine honors them.
"""

from playwright.async_api import expect

from app.core.web_sessions import SESSION_COOKIE, TRANSACTION_COOKIE
from tests.browser.test_sign_in import browser_page as browser_page  # noqa: PLC0414
from tests.browser.test_sign_in import javascript_enabled as javascript_enabled  # noqa: PLC0414
from tests.browser.test_sign_in import otp_sign_in
from tests.browser.test_sign_in import portal as portal  # noqa: PLC0414


async def test_session_cookie_is_never_readable_by_page_script(portal, browser_page):
    page = browser_page
    await otp_sign_in(page, portal, "owner@example.com")
    await expect(page.get_by_role("heading", name="You’re signed in.")).to_be_visible()

    visible = await page.evaluate("document.cookie")
    assert SESSION_COOKIE not in visible, visible
    assert TRANSACTION_COOKIE not in visible, visible

    stored = {cookie["name"]: cookie for cookie in await page.context.cookies()}
    assert SESSION_COOKIE in stored, sorted(stored)
    session = stored[SESSION_COOKIE]
    assert session["httpOnly"] is True
    assert session["sameSite"] == "Lax"
    assert session["path"] == "/admin"
    # Host-only: no Domain attribute means the cookie is not shared with sibling hosts.
    assert session["domain"] == "127.0.0.1"
    # The pre-auth context cookie is dropped once the session exists.
    assert TRANSACTION_COOKIE not in stored, sorted(stored)


async def test_history_cannot_restore_the_private_page_after_sign_out(portal, browser_page):
    """no-store on private HTML must keep the signed-in page out of the back/forward cache."""
    page = browser_page
    await otp_sign_in(page, portal, "owner@example.com")
    await expect(page.get_by_role("heading", name="You’re signed in.")).to_be_visible()
    await page.get_by_role("button", name="Sign out").click()
    await expect(page.get_by_label("Work email")).to_be_visible()

    await page.go_back()
    # The entry being revisited is the private /admin/ page; it must be re-fetched (and so
    # redirect to sign-in) rather than replayed from history.
    await expect(page.get_by_label("Work email")).to_be_visible()
    assert "You’re signed in." not in await page.content()
    assert "Owner access" not in await page.content()

    await page.goto(portal + "/admin/")
    await expect(page.get_by_label("Work email")).to_be_visible()
    assert "Owner access" not in await page.content()
