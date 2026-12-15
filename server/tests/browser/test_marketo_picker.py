"""Picking the Marketo program from the list in a real browser (AI-4169, P11): search, pick,
save, Check, and the program's name on the Marketo page, the event overview, and the events
list, at desktop and 375 px in both appearances. Without JavaScript the same steps run through
Search and the plain list, and a typed id that Marketo does not have fails Check by name.

No test reaches Marketo: the list is filled from a `StubMarketoClient`, and Check calls the
portal's stub.
"""

import pytest
from playwright.async_api import expect

from app.config import settings
from app.core import marketo_assets
from app.core.marketo import StubMarketoClient, connection_fingerprint
from tests.browser.test_marketo_pages import _owner_id
from tests.browser.test_marketo_pages import stub as stub  # noqa: PLC0414
from tests.browser.test_sign_in import ARTIFACTS, assert_no_horizontal_overflow, otp_sign_in
from tests.browser.test_sign_in import browser_page as browser_page  # noqa: PLC0414
from tests.browser.test_sign_in import javascript_enabled as javascript_enabled  # noqa: PLC0414
from tests.browser.test_sign_in import portal as portal  # noqa: PLC0414
from tests.test_marketo_sync import _event, _sql

SUMMIT = "evt_261027_example_summit"
LABEL = f"Visited Booth in {SUMMIT} (1001)"


async def _setup(page, portal):
    """A filled program list, a signed-in owner, an event to set up, and another event that
    already has program 1234."""
    await marketo_assets.refresh(StubMarketoClient())
    await otp_sign_in(page, portal, "owner@example.com")
    await expect(page.get_by_role("heading", name="Events", exact=True)).to_be_visible()
    owner = await _owner_id()
    fp = connection_fingerprint(settings)
    event_id = await _event(owner, fp, enabled=False)
    other = await _event(owner, fp, enabled=False)
    await _sql(
        "UPDATE event SET name = 'Example Workshop Booth', marketo_program_id = 1234 "
        "WHERE id = :id",
        id=other,
    )
    return event_id


async def _assert_name_everywhere(page, portal, event_id):
    check = page.locator("#check")
    await expect(check.locator("dt", has_text="Program").first).to_be_visible()
    await expect(check.get_by_text(LABEL)).to_be_visible()
    await expect(check.get_by_role("link", name="Open in Marketo")).to_be_visible()
    await page.goto(f"{portal}/admin/events/{event_id}")
    await expect(page.get_by_role("link", name=LABEL)).to_be_visible()
    await page.goto(f"{portal}/admin/events")
    await expect(page.get_by_text(f"Marketo: {LABEL}")).to_be_visible()


@pytest.fixture(autouse=True)
def unpaced(monkeypatch):
    monkeypatch.setattr(marketo_assets, "CALL_SPACING_SECONDS", 0)


@pytest.mark.parametrize(
    "width,theme", [(1280, "light"), (375, "light"), (1280, "dark"), (375, "dark")]
)
async def test_pick_save_check_and_the_name_shows(portal, browser_page, stub, width, theme):
    page = browser_page
    await page.set_viewport_size({"width": width, "height": 900})
    await page.emulate_media(color_scheme=theme)
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    event_id = await _setup(page, portal)

    await page.goto(f"{portal}/admin/events/{event_id}")
    await page.get_by_role("link", name="Marketo", exact=True).click()
    await expect(page.get_by_role("heading", name="Marketo", exact=True)).to_be_visible()
    marketo_url = page.url
    program = page.get_by_label("Program", exact=True)
    await expect(page.get_by_text("The 50 newest matches.", exact=False)).to_be_visible()

    # The list follows the search box as the admin types, without leaving the page.
    await page.get_by_label("Find the program").fill("example")
    summit = program.locator("option", has_text=f"{SUMMIT} (1001)")
    await expect(summit).to_have_count(1)
    linked = program.locator("option", has_text="(1234), linked to Example Workshop Booth")
    await expect(linked).to_be_disabled()
    await expect(page.locator("#choice-help")).to_contain_text("matches, newest first.")
    assert page.url == marketo_url
    await page.screenshot(
        path=str(ARTIFACTS / f"marketo-picker-search-{width}-{theme}.png"), full_page=True
    )
    await assert_no_horizontal_overflow(page)

    # The channel filter narrows the same list.
    await page.get_by_label("Channel").select_option("Webinar")
    await expect(summit).to_have_count(0)
    await page.get_by_label("Channel").select_option("Events")
    await expect(summit).to_have_count(1)

    await page.get_by_label("Program id").fill("77")
    await program.select_option(label=f"{SUMMIT} (1001) · Events")
    await expect(page.get_by_label("Program id")).to_have_value("")  # the list clears the typed id
    # A later search that leaves the chosen program out keeps it, as the typed id.
    await page.get_by_label("Find the program").fill("expo")
    await expect(summit).to_have_count(0)
    await expect(page.get_by_label("Program id")).to_have_value("1001")
    await expect(program).to_have_value("")
    await page.get_by_label("Member status").fill("Visited Booth")
    await page.get_by_role("button", name="Save").click()
    await expect(page.get_by_role("status")).to_have_text("Marketo settings saved.")
    await expect(page.get_by_label("Program id")).to_have_value("1001")  # not among the newest

    await page.get_by_role("button", name="Run Check").click()
    await expect(page.get_by_text("Check passed at", exact=False)).to_be_visible()
    await expect(page.locator("#check").get_by_text("None linked in Marketo yet")).to_have_count(0)
    await page.screenshot(
        path=str(ARTIFACTS / f"marketo-picker-checked-{width}-{theme}.png"), full_page=True
    )
    await assert_no_horizontal_overflow(page)
    assert stub.calls == ["check", "describe_lead_fields"]

    await _assert_name_everywhere(page, portal, event_id)
    await assert_no_horizontal_overflow(page)
    await page.screenshot(
        path=str(ARTIFACTS / f"marketo-picker-events-{width}-{theme}.png"), full_page=True
    )
    assert errors == []


@pytest.mark.parametrize("javascript_enabled", [False])
async def test_without_javascript_search_and_the_plain_list_still_work(
    portal, browser_page, stub, javascript_enabled
):
    page = browser_page
    await page.set_viewport_size({"width": 375, "height": 900})
    event_id = await _setup(page, portal)
    await page.goto(f"{portal}/admin/events/{event_id}/marketo")

    # A typed id is the last resort; one Marketo does not have fails Check by name.
    await page.get_by_label("Program id").fill("999999")
    await page.get_by_label("Member status").fill("Visited Booth")
    await page.get_by_role("button", name="Save").click()
    await expect(page.get_by_role("status")).to_have_text("Marketo settings saved.")
    await page.get_by_role("button", name="Run Check").click()
    await expect(page.get_by_role("alert")).to_have_text(
        "Check failed: Marketo has no program 999999, or these credentials cannot read it. "
        "Check the program id."
    )

    await page.get_by_label("Find the program").fill("summit")
    await page.get_by_role("button", name="Search").click()
    searched = f"{portal}/admin/events/{event_id}/marketo?q=summit&channel=#settings-title"
    await expect(page).to_have_url(searched)
    program = page.get_by_label("Program", exact=True)
    await program.select_option(label=f"{SUMMIT} (1001) · Events")
    await page.get_by_role("button", name="Save").click()  # the saved 999999 is still typed
    await expect(page.get_by_role("status")).to_have_text("Marketo settings saved.")
    await page.get_by_role("button", name="Run Check").click()
    await expect(page.get_by_text("Check passed at", exact=False)).to_be_visible()
    await page.screenshot(path=str(ARTIFACTS / "marketo-picker-no-js-375.png"), full_page=True)
    await assert_no_horizontal_overflow(page)
    assert stub.calls == ["check", "check", "describe_lead_fields"]
    await _assert_name_everywhere(page, portal, event_id)
