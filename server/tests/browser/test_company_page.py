"""The Company page in a real browser: keyboard-only operation, both appearances, 200% text.

`test_sign_in.py` drives the page with the mouse at two widths in the light theme. Spec
section 4 also requires keyboard-only use, visible focus, accessible names, 200% zoom, and a
light/dark appearance, and COMP-1 requires the public markers to be readable — none of which a
click-driven light-theme run can show.
"""

import httpx
import pytest
from playwright.async_api import expect

from app.core.email import get_email_provider
from tests.browser.test_sign_in import ARTIFACTS, assert_no_horizontal_overflow, otp_sign_in
from tests.browser.test_sign_in import browser_page as browser_page  # noqa: PLC0414
from tests.browser.test_sign_in import javascript_enabled as javascript_enabled  # noqa: PLC0414
from tests.browser.test_sign_in import portal as portal  # noqa: PLC0414

APPEARANCES = [(1280, "light"), (375, "light"), (1280, "dark"), (375, "dark")]

# Composite every background in the ancestor chain, then the text colour over it, and return
# the WCAG 2.1 contrast ratio. The public marker sits on a translucent chip, so its readability
# cannot be read off one computed colour.
CONTRAST = """
element => {
  const parse = c => (c.match(/[\\d.]+/g) || [0, 0, 0, 0]).map(Number);
  const over = (top, under) => {
    const a = top.length > 3 ? top[3] : 1;
    return [0, 1, 2].map(i => top[i] * a + under[i] * (1 - a));
  };
  const luminance = c => {
    const f = v => { v /= 255;
      return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4); };
    return 0.2126 * f(c[0]) + 0.7152 * f(c[1]) + 0.0722 * f(c[2]);
  };
  const chain = [];
  for (let node = element; node; node = node.parentElement) chain.push(node);
  let background = [255, 255, 255];
  for (const node of chain.reverse())
    background = over(parse(getComputedStyle(node).backgroundColor), background);
  const text = over(parse(getComputedStyle(element).color), background);
  const [high, low] = [luminance(text), luminance(background)].sort((a, b) => b - a);
  return (high + 0.05) / (low + 0.05);
}
"""


async def colleague_saves(portal_url: str, *, expected_revision: int, display_name: str):
    """A second admin saving through the API, so the portal meets a real 409."""
    async with httpx.AsyncClient(base_url=portal_url) as api:
        started = await api.post("/v1/auth/email/start", json={"email": "owner@example.com"})
        code = get_email_provider().sent["owner@example.com"]
        tokens = (
            await api.post(
                "/v1/auth/email/verify",
                json={"auth_request_id": started.json()["auth_request_id"], "code": code},
            )
        ).json()
        saved = await api.patch(
            "/v1/company",
            json={"expected_revision": expected_revision, "display_name": display_name},
            headers={"Authorization": f"Bearer {tokens['access_token']}"},
        )
        assert saved.status_code == 200, saved.text


async def assert_focus_is_visible(locator):
    outline = await locator.evaluate(
        "element => { const s = getComputedStyle(element);"
        " return [s.outlineStyle, parseFloat(s.outlineWidth)]; }"
    )
    assert outline[0] != "none" and outline[1] >= 2, outline


@pytest.mark.parametrize("width,theme", APPEARANCES)
async def test_company_page_is_reachable_and_saveable_with_the_keyboard_alone(
    portal, browser_page, width, theme
):
    """No mouse at all: tab to the Company link, fill every field, tab to Save, press Enter.
    Focus has to be visible at each stop and the accessible names have to be what the labels
    say, or the page cannot be operated without sight of a pointer."""
    page = browser_page
    await page.set_viewport_size({"width": width, "height": 900})
    await page.emulate_media(color_scheme=theme)
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    await otp_sign_in(page, portal, "owner@example.com")
    await expect(page.get_by_role("heading", name="Events", exact=True)).to_be_visible()

    # Masthead order from the top of the document: skip link, wordmark, Events, Company.
    for _ in range(4):
        await page.keyboard.press("Tab")
    company_link = page.get_by_role("navigation").get_by_role("link", name="Company")
    await expect(company_link).to_be_focused()
    await assert_focus_is_visible(company_link)
    await page.keyboard.press("Enter")
    await expect(page.get_by_role("heading", name="Company")).to_be_visible()
    assert page.url.endswith("/admin/company")
    await expect(company_link).to_have_attribute("aria-current", "page")

    # The same masthead stops come first on this page, then the form, in source order.
    for stop in (
        page.get_by_role("link", name="Skip to content"),
        page.get_by_role("link", name="scanme management home"),
        page.get_by_role("navigation").get_by_role("link", name="Events"),
        company_link,
        page.get_by_role("navigation").get_by_role("link", name="Team"),
        page.get_by_role("navigation").get_by_role("link", name="Storage"),
        page.get_by_role("navigation").get_by_role("link", name="Activity"),
        page.get_by_role("button", name="Sign out"),
    ):
        await page.keyboard.press("Tab")
        await expect(stop).to_be_focused()
    await page.keyboard.press("Tab")
    fields = [
        (page.get_by_label("Company name"), "Acme Events"),
        (page.get_by_label("Privacy policy URL"), "https://acme.example.com/privacy"),
        (page.get_by_label("Support email"), "help@acme.example.com"),
        (page.get_by_label("Default time zone for new events"), "Europe/Berlin"),
    ]
    for field, value in fields:
        await expect(field).to_be_focused()
        await assert_focus_is_visible(field)
        await page.keyboard.press("ControlOrMeta+a")
        await page.keyboard.type(value)
        await page.keyboard.press("Tab")

    checkbox = page.get_by_label("Turn the leaderboard on for new events")
    await expect(checkbox).to_be_focused()
    await assert_focus_is_visible(checkbox)
    await page.keyboard.press("Tab")
    save = page.get_by_role("button", name="Save")
    await expect(save).to_be_focused()
    await assert_focus_is_visible(save)
    await page.screenshot(
        path=str(ARTIFACTS / f"company-keyboard-{width}-{theme}.png"), full_page=True
    )
    await assert_no_horizontal_overflow(page)

    await page.keyboard.press("Enter")
    await expect(page.get_by_role("status")).to_have_text("Company details saved.")
    for field, value in fields:
        await expect(field).to_have_value(value)
    await expect(checkbox).to_be_checked()
    await page.screenshot(
        path=str(ARTIFACTS / f"company-saved-{width}-{theme}.png"), full_page=True
    )
    await assert_no_horizontal_overflow(page)
    # The environment's name is gone from every page once a name is saved.
    for path in ("/admin/company", "/admin/", "/admin/auth/sign-in"):
        await page.goto(portal + path)
        assert "My Organization" not in await page.content(), path


@pytest.mark.parametrize("width,theme", APPEARANCES)
async def test_company_page_stays_readable_at_200_percent_text(portal, browser_page, width, theme):
    """Spec section 4: 200% zoom with no horizontal scrolling, and COMP-1's public markers
    still legible — they are the only thing telling an admin what leaves the building."""
    page = browser_page
    await page.set_viewport_size({"width": width, "height": 900})
    await page.emulate_media(color_scheme=theme)
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    await otp_sign_in(page, portal, "owner@example.com")
    await page.goto(portal + "/admin/company")
    await page.evaluate("document.documentElement.style.fontSize = '200%'")
    await page.get_by_label("Company name").fill("Institut für Veranstaltungsmanagement GmbH")
    await page.get_by_label("Privacy policy URL").fill(
        "https://acme.example.com/legal/privacy-policy-for-events-and-lead-capture-2026"
    )
    await page.get_by_label("Support email").fill("event-support-desk@acme.example.com")

    tags = page.locator(".public-tag")
    assert await tags.count() == 2
    for index in range(2):
        tag = tags.nth(index)
        await expect(tag).to_be_visible()
        await expect(tag).to_have_text("Public")
        box = await tag.bounding_box()
        assert box["width"] > 0 and box["height"] > 0
        assert box["x"] >= 0 and box["x"] + box["width"] <= width, box
        size = await tag.evaluate("e => parseFloat(getComputedStyle(e).fontSize)")
        assert size >= 16, size  # 0.7rem of a doubled root, not a fixed pixel size
        ratio = await tag.evaluate(CONTRAST)
        assert ratio >= 4.5, f"public marker contrast {ratio:.2f}:1 in {theme}"

    status_free = page.get_by_role("button", name="Save")
    await expect(status_free).to_be_visible()
    await page.screenshot(path=str(ARTIFACTS / f"company-zoom-{width}-{theme}.png"), full_page=True)
    await assert_no_horizontal_overflow(page)

    await status_free.click()
    saved = page.get_by_role("status")
    await expect(saved).to_have_text("Company details saved.")
    assert await saved.evaluate(CONTRAST) >= 4.5

    # The conflict panel is the widest thing this page can show; check it at the same size.
    await page.evaluate("document.documentElement.style.fontSize = '200%'")
    await colleague_saves(portal, expected_revision=1, display_name="Kolleginnen und Kollegen AG")
    await page.get_by_label("Company name").fill("Institut für Veranstaltungsmanagement GmbH")
    await page.get_by_role("button", name="Save").click()
    await expect(page.get_by_role("heading", name="Someone else saved first.")).to_be_visible()
    await page.evaluate("document.documentElement.style.fontSize = '200%'")
    current = page.locator(".conflict dd").first
    await expect(current).to_have_text("Kolleginnen und Kollegen AG")
    await expect(current).to_be_visible()
    await expect(page.get_by_label("Company name")).to_have_value(
        "Institut für Veranstaltungsmanagement GmbH"
    )
    await page.screenshot(
        path=str(ARTIFACTS / f"company-conflict-zoom-{width}-{theme}.png"), full_page=True
    )
    await assert_no_horizontal_overflow(page)


@pytest.mark.parametrize("javascript_enabled", [False])
async def test_the_company_page_works_with_scripting_switched_off(
    portal, browser_page, javascript_enabled
):
    """The portal is server-rendered on purpose; the first management page must not quietly
    acquire a scripting dependency."""
    page = browser_page
    await otp_sign_in(page, portal, "owner@example.com")
    await page.get_by_role("link", name="Company").first.click()
    await page.get_by_label("Company name").fill("No Script Co")
    await page.get_by_label("Default time zone for new events").fill("Asia/Tokyo")
    await page.get_by_role("button", name="Save").click()
    await expect(page.get_by_role("status")).to_have_text("Company details saved.")
    await expect(page.get_by_label("Company name")).to_have_value("No Script Co")
    async with httpx.AsyncClient(base_url=portal) as api:
        assert (await api.get("/v1/auth/config")).json()["org_name"] == "No Script Co"
