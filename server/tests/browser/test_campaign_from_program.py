"""The campaign from the Marketo program in a real browser (AI-4170, P15): the events list shows
the program's name and a differently named SFDC campaign, and the settings form shows the
campaign read-only and still saves the other fields, at desktop and 375 px in both appearances.

No test reaches Marketo: the program is written on the event the way a passing Check stores it.
"""

import pytest
from playwright.async_api import expect

from app.config import settings
from app.core.marketo import connection_fingerprint
from tests.browser.test_marketo_pages import _owner_id
from tests.browser.test_marketo_pages import stub as stub  # noqa: PLC0414
from tests.browser.test_sign_in import ARTIFACTS, assert_no_horizontal_overflow, otp_sign_in
from tests.browser.test_sign_in import browser_page as browser_page  # noqa: PLC0414
from tests.browser.test_sign_in import javascript_enabled as javascript_enabled  # noqa: PLC0414
from tests.browser.test_sign_in import portal as portal  # noqa: PLC0414
from tests.test_marketo_sync import _event, _sql

PROGRAM = "evt_261118_example_summit"
SFDC_NAME = "261118 evt_example_summit"


@pytest.mark.parametrize(
    "width,theme", [(1280, "light"), (375, "light"), (1280, "dark"), (375, "dark")]
)
async def test_the_program_is_the_campaign_on_the_list_and_the_form(
    portal, browser_page, stub, width, theme
):
    page = browser_page
    await page.set_viewport_size({"width": width, "height": 900})
    await page.emulate_media(color_scheme=theme)
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    await otp_sign_in(page, portal, "owner@example.com")
    await expect(page.get_by_role("heading", name="Events", exact=True)).to_be_visible()
    event_id = await _event(await _owner_id(), connection_fingerprint(settings), enabled=False)
    await _sql(
        "UPDATE event SET campaign_name = 'RSAC-27', marketo_program_id = 4821, "
        "marketo_member_status = 'Visited Booth', marketo_program_name = :name, "
        "marketo_sfdc_campaign_id = '701000000000004821', marketo_sfdc_campaign_name = :sfdc "
        "WHERE id = :id",
        name=PROGRAM, sfdc=SFDC_NAME, id=event_id,
    )

    await page.goto(f"{portal}/admin/events")
    await expect(page.get_by_text(f"{PROGRAM} · SFDC: {SFDC_NAME}", exact=True)).to_be_visible()
    await expect(page.get_by_text("RSAC-27")).to_have_count(0)
    await assert_no_horizontal_overflow(page)
    await page.screenshot(
        path=str(ARTIFACTS / f"campaign-events-{width}-{theme}.png"), full_page=True
    )

    await page.goto(f"{portal}/admin/events/{event_id}/settings")
    campaign = page.get_by_label("Campaign name")
    await expect(campaign).to_have_value(PROGRAM)
    await expect(campaign).not_to_be_editable()
    help_text = page.locator("#campaign-help")
    await expect(help_text).to_contain_text(f"SFDC campaign: {SFDC_NAME}.")
    await expect(help_text.get_by_role("link", name="Marketo page")).to_have_attribute(
        "href", f"/admin/events/{event_id}/marketo"
    )
    await assert_no_horizontal_overflow(page)
    await page.screenshot(
        path=str(ARTIFACTS / f"campaign-settings-{width}-{theme}.png"), full_page=True
    )

    await page.get_by_label("Location").fill("Hall D")
    await page.get_by_role("button", name="Save", exact=True).click()
    await expect(page.get_by_role("status")).to_have_text("Event settings saved.")
    await expect(page.get_by_label("Location")).to_have_value("Hall D")
    await expect(page.get_by_label("Campaign name")).to_have_value(PROGRAM)

    # No SFDC campaign linked yet: the form says so and never names one.
    await _sql(
        "UPDATE event SET marketo_sfdc_campaign_id = NULL, marketo_sfdc_campaign_name = NULL "
        "WHERE id = :id",
        id=event_id,
    )
    await page.reload()
    await expect(help_text).to_contain_text(
        "No SFDC campaign is linked to the program in Marketo yet."
    )
    await page.goto(f"{portal}/admin/events")
    await expect(page.get_by_text(PROGRAM, exact=True)).to_be_visible()
    await expect(page.get_by_text("SFDC")).to_have_count(0)
    assert errors == []
