"""The program's campaign at its widest, in a real browser (AI-4170, P15): a long non-ASCII
program and SFDC name on the events list and the read-only settings field, and the conflict
panel's Campaign name row, at desktop and 375 px in both appearances, with no page overflow.

No test reaches Marketo: the program is written on the event the way a passing Check stores it.
"""

import pytest
from playwright.async_api import expect

from app.config import settings
from app.core.marketo import connection_fingerprint
from tests.browser.test_event_pages import APPEARANCES, colleague_renames
from tests.browser.test_marketo_pages import _owner_id
from tests.browser.test_marketo_pages import stub as stub  # noqa: PLC0414
from tests.browser.test_sign_in import ARTIFACTS, assert_no_horizontal_overflow, otp_sign_in
from tests.browser.test_sign_in import browser_page as browser_page  # noqa: PLC0414
from tests.browser.test_sign_in import javascript_enabled as javascript_enabled  # noqa: PLC0414
from tests.browser.test_sign_in import portal as portal  # noqa: PLC0414
from tests.test_marketo_sync import _event, _sql

PROGRAM = "evt_270512_internationale_fachmesse_für_veranstaltungstechnik_düsseldorf_hall7"
SFDC_NAME = "270512 Internationale Fachmesse für Veranstaltungstechnik – Düsseldorf (Booth)"


@pytest.mark.parametrize("width,theme", APPEARANCES)
async def test_a_long_program_campaign_and_the_conflict_panel_fit(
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
    await assert_no_horizontal_overflow(page)
    await page.screenshot(
        path=str(ARTIFACTS / f"campaign-edge-events-{width}-{theme}.png"), full_page=True
    )

    path = f"{portal}/admin/events/{event_id}/settings"
    await page.goto(path)
    campaign = page.get_by_label("Campaign name")
    await expect(campaign).to_have_value(PROGRAM)
    await expect(campaign).not_to_be_editable()
    box = await campaign.bounding_box()
    assert box is not None and box["x"] >= 0 and box["x"] + box["width"] <= width + 1, box
    # Keyboard users still reach the read-only field and the Marketo page link.
    await campaign.focus()
    await expect(campaign).to_be_focused()
    await assert_no_horizontal_overflow(page)
    await page.screenshot(
        path=str(ARTIFACTS / f"campaign-edge-settings-{width}-{theme}.png"), full_page=True
    )

    # A colleague saves first: the conflict panel names the program's campaign, not the
    # stored text, and does not mark the campaign row as different.
    await colleague_renames(portal, str(event_id), "Kolleginnen und Kollegen Messe 2027")
    await page.get_by_label("Event name").fill("Meine Eingabe 2027")
    await page.get_by_role("button", name="Save", exact=True).click()
    await expect(page.get_by_role("heading", name="Someone else changed this event first.")
                 ).to_be_visible()
    row = page.locator(".conflict div", has=page.locator("dt", has_text="Campaign name"))
    await expect(row.locator("dd")).to_have_text(PROGRAM)
    await expect(row).not_to_have_class("differs")
    await expect(page.get_by_text("RSAC-27")).to_have_count(0)
    await assert_no_horizontal_overflow(page)
    await page.screenshot(
        path=str(ARTIFACTS / f"campaign-edge-conflict-{width}-{theme}.png"), full_page=True
    )
    assert errors == []
