"""The Activity page and the new masthead in a real browser (spec §4, AUDIT-1, §13.20).

`test_sign_in.py` opens Activity once, at two widths, in the light theme, with a single row in
it. That run cannot show the parts most likely to break: a full table with links and counts at
375 px, the same table at 200% text, the dark appearance, and the tab order of the masthead
that PR 13 put on *every* page — including the Sign out button it appended after the tabs.
"""

import uuid

import httpx
import pytest
from playwright.async_api import expect

from app.core.email import get_email_provider
from tests.browser.test_company_page import CONTRAST, assert_focus_is_visible
from tests.browser.test_sign_in import ARTIFACTS, assert_no_horizontal_overflow, otp_sign_in
from tests.browser.test_sign_in import browser_page as browser_page  # noqa: PLC0414
from tests.browser.test_sign_in import javascript_enabled as javascript_enabled  # noqa: PLC0414
from tests.browser.test_sign_in import portal as portal  # noqa: PLC0414

APPEARANCES = [(1280, "light"), (375, "light"), (1280, "dark"), (375, "dark")]

LEAD_SURNAME = "Zzyzxova"
LONG_EVENT = "A conference with a deliberately long name that has to wrap in the record column"

# Every tab stop in the masthead, in document order, after PR 13 added Activity and Sign out.
MASTHEAD = (
    ("link", "Skip to content"),
    ("link", "scanme management home"),
    ("link", "Events"),
    ("link", "Company"),
    ("link", "Team"),
    ("link", "Storage"),
    ("link", "Activity"),
    ("button", "Sign out"),
)


async def seed(portal_url: str) -> str:
    """Real administration actions, so the page renders every column it can: a created event
    with a long name, a company rename, a corrected lead (field names and a count), and a
    deleted lead (a record the portal can no longer open)."""
    async with httpx.AsyncClient(base_url=portal_url) as api:
        started = await api.post("/v1/auth/email/start", json={"email": "owner@example.com"})
        code = get_email_provider().sent["owner@example.com"]
        tokens = (
            await api.post(
                "/v1/auth/email/verify",
                json={"auth_request_id": started.json()["auth_request_id"], "code": code},
            )
        ).json()
        headers = {"Authorization": f"Bearer {tokens['access_token']}"}

        created = await api.post(
            "/v1/events",
            json={
                "name": LONG_EVENT,
                "timezone": "America/Los_Angeles",
                "starts_at": "2027-05-03",
            },
            headers=headers,
        )
        assert created.status_code == 201, created.text
        event = created.json()["id"]

        company = await api.patch(
            "/v1/company",
            json={"expected_revision": 0, "display_name": "Acme Events"},
            headers=headers,
        )
        assert company.status_code == 200, company.text

        leads = []
        for email in ("ada@example.com", "grace@example.com"):
            body = {
                "client_uuid": str(uuid.uuid4()),
                "captured_at": "2027-05-03T10:15:00-07:00",
                "source_type": "manual",
                "email": email,
                "last_name": LEAD_SURNAME,
            }
            made = await api.post(
                f"/v1/events/{event}/leads",
                json=body,
                headers={**headers, "Idempotency-Key": body["client_uuid"]},
            )
            assert made.status_code == 201, made.text
            leads.append(made.json()["id"])

        fixed = await api.patch(
            f"/v1/leads/{leads[0]}", json={"company": "Analytical"}, headers=headers
        )
        assert fixed.status_code == 200, fixed.text
        removed = await api.delete(f"/v1/leads/{leads[1]}", headers=headers)
        assert removed.status_code == 204, removed.text
    return event


@pytest.mark.parametrize("width,theme", APPEARANCES)
async def test_activity_is_readable_at_both_widths_in_both_appearances(
    portal, browser_page, width, theme
):
    page = browser_page
    await page.set_viewport_size({"width": width, "height": 900})
    await page.emulate_media(color_scheme=theme)
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    await seed(portal)
    await otp_sign_in(page, portal, "owner@example.com")
    await page.get_by_role("link", name="Activity").click()
    await expect(page.get_by_role("heading", name="Activity", exact=True)).to_be_visible()

    for label in ("Event created", "Company details saved", "Lead corrected", "Lead deleted"):
        await expect(page.get_by_text(label, exact=True).first).to_be_visible()
    # Field names and counts, never the values the attendee or the admin typed.
    await expect(page.get_by_text("company", exact=True).first).to_be_visible()
    body = await page.content()
    for needle in ("Analytical", "ada@example.com", "grace@example.com", LEAD_SURNAME):
        at = body.find(needle)
        assert at < 0, (needle, body[max(0, at - 250) : at + 250])

    action = page.locator('td[data-label="Action"]').first
    assert await action.evaluate(CONTRAST) >= 4.5, theme
    await page.screenshot(path=str(ARTIFACTS / f"activity-{width}-{theme}.png"), full_page=True)
    await assert_no_horizontal_overflow(page)


@pytest.mark.parametrize("width,theme", APPEARANCES)
async def test_activity_stays_readable_at_200_percent_text(portal, browser_page, width, theme):
    """Spec §4: 200% text with no sideways scrolling of the page. The long event name in the
    Record column is the widest thing this table can hold."""
    page = browser_page
    await page.set_viewport_size({"width": width, "height": 900})
    await page.emulate_media(color_scheme=theme)
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    await seed(portal)
    await otp_sign_in(page, portal, "owner@example.com")
    await page.goto(portal + "/admin/activity")
    await page.evaluate("document.documentElement.style.fontSize = '200%'")

    record = page.get_by_role("link", name=LONG_EVENT)
    await expect(record).to_be_visible()
    box = await record.bounding_box()
    assert box["x"] >= 0 and box["x"] + box["width"] <= width, box
    size = await record.evaluate("e => parseFloat(getComputedStyle(e).fontSize)")
    assert size >= 16, size  # a relative size, not a fixed pixel one

    await expect(page.get_by_role("button", name="Sign out")).to_be_visible()
    await page.screenshot(
        path=str(ARTIFACTS / f"activity-zoom-{width}-{theme}.png"), full_page=True
    )
    overflow = await page.evaluate(
        """() => {
             const root = document.documentElement;
             const widest = [...document.querySelectorAll('*')]
               .map(e => [e.getBoundingClientRect().right, e.tagName + '.' + e.className])
               .sort((a, b) => b[0] - a[0])[0];
             return [root.scrollWidth, window.innerWidth, widest];
           }"""
    )
    assert overflow[0] <= overflow[1], overflow


@pytest.mark.parametrize("width", [1280, 375])
async def test_the_masthead_has_the_same_tab_order_on_every_page(portal, browser_page, width):
    """PR 13 put the sign-out form in the masthead of every page. A tab order that differs per
    page makes keyboard use guesswork, and a Sign out that is not reachable by keyboard on one
    page is an access problem on that page only — the kind no single-page test finds."""
    page = browser_page
    await page.set_viewport_size({"width": width, "height": 900})
    event = await seed(portal)
    await otp_sign_in(page, portal, "owner@example.com")

    pages = [
        "/admin/",
        "/admin/events",
        "/admin/company",
        "/admin/team",
        "/admin/storage",
        "/admin/activity",
        f"/admin/events/{event}",
        f"/admin/events/{event}/leads",
        f"/admin/events/{event}/questions",
        f"/admin/events/{event}/settings",
    ]
    for path in pages:
        await page.goto(portal + path)
        await page.evaluate("document.activeElement.blur()")
        for role, name in MASTHEAD:
            await page.keyboard.press("Tab")
            if role == "link" and name in ("Events", "Company", "Team", "Storage", "Activity"):
                stop = page.get_by_role("navigation", name="Management").get_by_role(
                    "link", name=name, exact=True
                )
            else:
                stop = page.get_by_role(role, name=name, exact=True)
            await expect(stop).to_be_focused()
            await assert_focus_is_visible(stop)


@pytest.mark.parametrize("width", [1280, 375])
async def test_sign_out_from_the_activity_page_with_the_keyboard_alone(portal, browser_page, width):
    page = browser_page
    await page.set_viewport_size({"width": width, "height": 900})
    await seed(portal)
    await otp_sign_in(page, portal, "owner@example.com")
    await page.goto(portal + "/admin/activity")
    await page.evaluate("document.activeElement.blur()")
    for _ in range(len(MASTHEAD)):
        await page.keyboard.press("Tab")
    sign_out = page.get_by_role("button", name="Sign out")
    await expect(sign_out).to_be_focused()
    await page.keyboard.press("Enter")
    await expect(page.get_by_label("Work email")).to_be_visible()

    # The page behind it is gone, not merely hidden: going back must re-fetch and redirect.
    await page.go_back()
    await expect(page.get_by_label("Work email")).to_be_visible()
    assert "Company details saved" not in await page.content()
