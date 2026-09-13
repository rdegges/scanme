from pathlib import Path

import pytest
from playwright.async_api import async_playwright, expect

from app.config import settings
from app.core.email import get_email_provider
from tests.browser.harness import synthetic_portal

ARTIFACTS = Path(__file__).resolve().parents[3] / "output" / "playwright"


@pytest.fixture
def portal(monkeypatch):
    with synthetic_portal(monkeypatch) as url:
        yield url


@pytest.fixture
def javascript_enabled():
    return True


@pytest.fixture
async def browser_page(javascript_enabled):
    # Missing Playwright/browser installation must fail, never silently skip this suite.
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(
            viewport={"width": 1280, "height": 900}, java_script_enabled=javascript_enabled
        )
        yield page
        await browser.close()


async def assert_no_horizontal_overflow(page):
    assert await page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


async def otp_sign_in(page, portal, email):
    await page.goto(portal + "/admin/auth/sign-in")
    await page.get_by_label("Work email").fill(email)
    await page.get_by_role("button", name="Send sign-in code").click()
    await expect(page.get_by_role("heading", name="Check your email.")).to_be_visible()
    await page.get_by_label("Sign-in code", exact=True).fill(get_email_provider().sent[email])
    await page.get_by_role("button", name="Sign in", exact=True).click()


@pytest.mark.parametrize("javascript_enabled", [True, False])
async def test_real_oidc_navigation_and_logout(portal, browser_page, javascript_enabled):
    page = browser_page
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    await page.goto(portal + "/admin/")
    await page.get_by_role("button", name="Continue with SSO").click()
    if not javascript_enabled:
        await page.get_by_role("link", name="Continue with SSO").click()
    await expect(page.get_by_role("heading", name="You’re signed in.")).to_be_visible()
    assert page.url == portal + "/admin/"
    await page.get_by_role("button", name="Sign out").click()
    await expect(page.get_by_label("Work email")).to_be_visible()
    assert not errors


@pytest.mark.parametrize(
    "width,theme", [(1280, "light"), (375, "light"), (1280, "dark"), (375, "dark")]
)
async def test_otp_keyboard_errors_roles_and_layout(
    portal, browser_page, monkeypatch, width, theme
):
    page = browser_page
    await page.set_viewport_size({"width": width, "height": 900})
    await page.emulate_media(color_scheme=theme)
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    await page.goto(portal + "/admin/auth/sign-in")
    await page.keyboard.press("Tab")
    await expect(page.get_by_role("link", name="Skip to content")).to_be_focused()
    assert (
        await page.get_by_role("link", name="Skip to content").evaluate(
            "element => getComputedStyle(element).outlineStyle"
        )
        != "none"
    )
    await page.keyboard.press("Tab")
    await page.keyboard.press("Tab")
    await expect(page.get_by_role("button", name="Continue with SSO")).to_be_focused()
    await page.keyboard.press("Tab")
    await expect(page.get_by_label("Work email")).to_be_focused()
    await page.keyboard.type("owner@example.com")
    await page.screenshot(path=str(ARTIFACTS / f"sign-in-{width}-{theme}.png"), full_page=True)
    await assert_no_horizontal_overflow(page)
    await page.keyboard.press("Tab")
    await page.keyboard.press("Enter")
    await expect(page.get_by_role("heading", name="Check your email.")).to_be_visible()
    good_code = get_email_provider().sent["owner@example.com"]
    wrong_code = "111111" if good_code != "111111" else "222222"
    await page.get_by_label("Sign-in code", exact=True).fill(wrong_code)
    await page.get_by_role("button", name="Sign in", exact=True).click()
    await expect(page.get_by_role("alert")).to_have_text("That code was not accepted. Try again.")
    await page.screenshot(path=str(ARTIFACTS / f"code-error-{width}-{theme}.png"), full_page=True)
    await page.get_by_label("Sign-in code", exact=True).fill(good_code)
    await page.get_by_role("button", name="Sign in", exact=True).click()
    await expect(page.get_by_role("heading", name="You’re signed in.")).to_be_visible()
    await page.screenshot(path=str(ARTIFACTS / f"signed-in-{width}-{theme}.png"), full_page=True)
    assert not await page.evaluate(
        "Object.keys(localStorage).length || Object.keys(sessionStorage).length"
    )
    await page.get_by_role("button", name="Sign out").click()
    await otp_sign_in(page, portal, "member@example.com")
    await expect(page.get_by_role("heading", name="Access denied.")).to_be_visible()
    await page.screenshot(
        path=str(ARTIFACTS / f"access-denied-{width}-{theme}.png"), full_page=True
    )
    await assert_no_horizontal_overflow(page)
    monkeypatch.setattr(settings, "organization_name", "Very long company name " * 12)
    await page.goto(portal + "/admin/auth/sign-in")
    await page.evaluate("document.documentElement.style.fontSize = '200%'")
    await assert_no_horizontal_overflow(page)
    await expect(page.get_by_role("button", name="Send sign-in code")).to_be_visible()
    await page.screenshot(
        path=str(ARTIFACTS / f"zoom-long-name-{width}-{theme}.png"), full_page=True
    )


@pytest.mark.parametrize("width", [1280, 375])
async def test_company_page_save_and_conflict(portal, browser_page, width):
    """An admin edits company details in a real browser; a colleague's save in between is
    shown as a conflict that keeps the admin's entries."""
    import httpx

    page = browser_page
    await page.set_viewport_size({"width": width, "height": 900})
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    await otp_sign_in(page, portal, "owner@example.com")
    await expect(page.get_by_role("heading", name="You’re signed in.")).to_be_visible()
    await page.get_by_role("link", name="Company").first.click()
    await expect(page.get_by_role("heading", name="Company")).to_be_visible()
    await page.get_by_label("Company name").fill("Acme Events")
    await page.get_by_label("Support email").fill("help@acme.example.com")
    await page.screenshot(path=str(ARTIFACTS / f"company-{width}.png"), full_page=True)
    await assert_no_horizontal_overflow(page)
    await page.get_by_role("button", name="Save").click()
    await expect(page.get_by_role("status")).to_have_text("Saved. Revision 1.")
    await expect(page.get_by_label("Company name")).to_have_value("Acme Events")

    # A colleague saves through the API while this form is open.
    async with httpx.AsyncClient(base_url=portal) as api:
        r = await api.post("/v1/auth/email/start", json={"email": "owner@example.com"})
        code = get_email_provider().sent["owner@example.com"]
        tokens = (
            await api.post(
                "/v1/auth/email/verify",
                json={"auth_request_id": r.json()["auth_request_id"], "code": code},
            )
        ).json()
        r = await api.patch(
            "/v1/company",
            json={"expected_revision": 1, "display_name": "Colleague Co"},
            headers={"Authorization": f"Bearer {tokens['access_token']}"},
        )
        assert r.status_code == 200, r.text
    await page.get_by_label("Company name").fill("My Entry Co")
    await page.get_by_role("button", name="Save").click()
    await expect(page.get_by_role("heading", name="Someone else saved first.")).to_be_visible()
    await expect(page.get_by_label("Company name")).to_have_value("My Entry Co")
    await page.screenshot(path=str(ARTIFACTS / f"company-conflict-{width}.png"), full_page=True)
    await assert_no_horizontal_overflow(page)
    await page.get_by_role("button", name="Save").click()
    await expect(page.get_by_role("status")).to_have_text("Saved. Revision 3.")


async def test_conflict_render_warns_before_leaving(portal, browser_page):
    """After a conflict the form holds the admin's unsaved entries; leaving must ask first.
    Headless browsers suppress the visible prompt, so assert the mechanism: the page's
    beforeunload handler cancels the event on a conflict render and not on a fresh form."""
    import httpx

    armed = "() => !window.dispatchEvent(new Event('beforeunload', {cancelable: true}))"
    page = browser_page
    await otp_sign_in(page, portal, "owner@example.com")
    await page.goto(portal + "/admin/company")
    await page.wait_for_load_state("networkidle")
    assert await page.evaluate(armed) is False  # nothing typed yet: leaving is free
    async with httpx.AsyncClient(base_url=portal) as api:
        r = await api.post("/v1/auth/email/start", json={"email": "owner@example.com"})
        code = get_email_provider().sent["owner@example.com"]
        tokens = (
            await api.post(
                "/v1/auth/email/verify",
                json={"auth_request_id": r.json()["auth_request_id"], "code": code},
            )
        ).json()
        r = await api.patch(
            "/v1/company",
            json={"expected_revision": 0, "display_name": "Colleague Co"},
            headers={"Authorization": f"Bearer {tokens['access_token']}"},
        )
        assert r.status_code == 200, r.text
    await page.get_by_label("Company name").fill("My Entry Co")
    assert await page.evaluate(armed) is True  # typing arms it
    await page.get_by_role("button", name="Save").click()
    await expect(page.get_by_role("heading", name="Someone else saved first.")).to_be_visible()
    await page.wait_for_load_state("networkidle")
    assert await page.evaluate(armed) is True  # the conflict render starts armed
    # Submitting the form (saving again) disarms it so the navigation is not blocked.
    await page.get_by_role("button", name="Save").click()
    await expect(page.get_by_role("status")).to_have_text("Saved. Revision 2.")
