"""Creating an event from a Marketo program in a real browser (AI-4177, P16): New from Marketo,
one click to the prefilled New event form, create, then member status and Check on the event's
Marketo page, at desktop and 375 px in both appearances. A program another event takes first
is refused with a link to that event.

No test reaches Marketo: the list is filled from a `StubMarketoClient`, and Check calls the
portal's stub. The only call is that Check.
"""

import pytest
from playwright.async_api import expect

from app.config import settings
from app.core import marketo_assets
from app.core.marketo import STUB_EVENTS_FOLDER, STUB_PROGRAM_NO_SFDC, StubMarketoClient
from tests.browser.test_company_page import CONTRAST
from tests.browser.test_marketo_pages import _owner_id
from tests.browser.test_marketo_pages import stub as stub  # noqa: PLC0414
from tests.browser.test_sign_in import ARTIFACTS, assert_no_horizontal_overflow, otp_sign_in
from tests.browser.test_sign_in import browser_page as browser_page  # noqa: PLC0414
from tests.browser.test_sign_in import javascript_enabled as javascript_enabled  # noqa: PLC0414
from tests.browser.test_sign_in import portal as portal  # noqa: PLC0414
from tests.test_marketo_sync import _event, _sql

MEETUP = "evt_261030_partner_meetup"


@pytest.fixture(autouse=True)
def unpaced(monkeypatch):
    monkeypatch.setattr(marketo_assets, "CALL_SPACING_SECONDS", 0)


async def _setup(page, portal, monkeypatch):
    monkeypatch.setattr(settings, "marketo_program_folder_ids", str(STUB_EVENTS_FOLDER))
    await marketo_assets.refresh(StubMarketoClient())
    await otp_sign_in(page, portal, "owner@example.com")
    await expect(page.get_by_role("heading", name="Events", exact=True)).to_be_visible()


@pytest.mark.parametrize(
    "width,theme", [(1280, "light"), (375, "light"), (1280, "dark"), (375, "dark")]
)
async def test_pick_prefill_create_and_check(
    portal, browser_page, stub, monkeypatch, width, theme
):
    page = browser_page
    await page.set_viewport_size({"width": width, "height": 900})
    await page.emulate_media(color_scheme=theme)
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    await _setup(page, portal, monkeypatch)
    await assert_no_horizontal_overflow(page)  # two buttons in the events list's head

    await page.get_by_role("link", name="New from Marketo").click()
    await expect(page.get_by_role("heading", name="New from Marketo")).to_be_visible()
    await expect(page.get_by_text("The 50 newest matches.", exact=False)).to_be_visible()
    await page.get_by_label("Find the program").fill("partner")
    await page.get_by_role("button", name="Search").click()
    row = page.locator("tbody tr", has_text=MEETUP)
    await expect(row).to_have_count(1)
    await expect(page.get_by_role("link", name="Create the event for")).to_have_count(1)
    await page.screenshot(
        path=str(ARTIFACTS / f"new-from-marketo-list-{width}-{theme}.png"), full_page=True
    )
    await assert_no_horizontal_overflow(page)

    # One click: the New event form with the program's name and the program; no dates.
    await row.get_by_role("link", name=f"Create the event for {MEETUP}").click()
    await expect(page.get_by_role("heading", name="New event")).to_be_visible()
    await expect(page.get_by_label("Event name")).to_have_value(MEETUP)
    await expect(page.get_by_label("Start date")).to_have_value("")
    campaign = page.get_by_label("Campaign name")  # the program is the campaign
    await expect(campaign).to_have_value(MEETUP)
    await expect(campaign).to_have_attribute("readonly", "")
    block = page.locator("#marketo-program")
    await expect(block).to_contain_text(f"{MEETUP} ({STUB_PROGRAM_NO_SFDC}) · Events")
    assert await block.locator("strong").evaluate(CONTRAST) >= 4.5
    await page.screenshot(
        path=str(ARTIFACTS / f"new-from-marketo-form-{width}-{theme}.png"), full_page=True
    )
    await assert_no_horizontal_overflow(page)

    await page.get_by_label("Start date").fill("2026-10-30")
    await page.get_by_role("button", name="Create event").click()
    status = page.get_by_role("status")
    await expect(status).to_have_text(
        "Event created with its Marketo program. Set the member status and save, then run "
        "Check."
    )
    assert await status.evaluate(CONTRAST) >= 4.5
    await expect(page.get_by_label("Program id")).to_have_value(str(STUB_PROGRAM_NO_SFDC))
    # The program's channel is in the list, so the status is a choice from it.
    await page.get_by_label("Member status").select_option("Visited Booth")
    await page.get_by_role("button", name="Save").click()
    await expect(page.get_by_role("status")).to_have_text("Marketo settings saved.")
    await page.get_by_role("button", name="Run Check").click()
    await expect(page.get_by_text("Check passed at", exact=False)).to_be_visible()
    checked = page.locator("#check").get_by_text(f"{MEETUP} ({STUB_PROGRAM_NO_SFDC})")
    await expect(checked).to_be_visible()
    await page.screenshot(
        path=str(ARTIFACTS / f"new-from-marketo-checked-{width}-{theme}.png"), full_page=True
    )
    await assert_no_horizontal_overflow(page)
    # The statuses pass, so the Check goes on to read the lead fields.
    assert stub.calls == ["check", "describe_lead_fields"]

    # The program is taken now: the list no longer offers it.
    await page.goto(f"{portal}/admin/events/new/marketo?q=partner")
    await expect(page.locator("tbody tr", has_text=MEETUP)).to_have_count(0)
    assert errors == []


async def test_a_program_taken_meanwhile_is_refused_with_a_link(
    portal, browser_page, stub, monkeypatch
):
    page = browser_page
    await page.set_viewport_size({"width": 375, "height": 900})
    await _setup(page, portal, monkeypatch)
    await page.goto(f"{portal}/admin/events/new?program={STUB_PROGRAM_NO_SFDC}")
    await expect(page.get_by_label("Event name")).to_have_value(MEETUP)

    # A colleague's event takes the program while this form is open.
    other = await _event(await _owner_id(), None, enabled=False)
    await _sql(
        "UPDATE event SET name = 'Partner Booth', marketo_program_id = :p WHERE id = :id",
        p=STUB_PROGRAM_NO_SFDC, id=other,
    )
    await page.get_by_label("Start date").fill("2026-10-30")
    await page.get_by_role("button", name="Create event").click()
    alert = page.get_by_role("alert")
    await expect(alert).to_contain_text(
        f"Program {STUB_PROGRAM_NO_SFDC} is already linked to the event “Partner Booth”."
    )
    await page.screenshot(path=str(ARTIFACTS / "new-from-marketo-taken-375.png"), full_page=True)
    await assert_no_horizontal_overflow(page)
    await alert.get_by_role("link", name="Partner Booth").click()
    await expect(page.get_by_role("heading", name="Partner Booth")).to_be_visible()
