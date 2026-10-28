"""The program picker's script under failure and racing answers, in a real browser (AI-4169,
P11), beyond tests/browser/test_marketo_picker.py.

No test reaches Marketo: the list is filled from a `StubMarketoClient`. What a pass proves:
when the in-page search fails, the plain Search still runs (the page reloads with the matches);
an older search answer that arrives after a newer one never replaces the newer list; pressing
Enter in the search box searches and never saves the settings; and a search does not count as
an unsaved settings edit, while a real edit still does.
"""

import asyncio
import dataclasses
from urllib.parse import parse_qs, urlparse

import pytest
from playwright.async_api import expect

from app.config import settings
from app.core import marketo_assets
from app.core.marketo import STUB_PROGRAM_NO_SFDC, StubMarketoClient, connection_fingerprint
from app.database import SessionLocal
from app.models import Event
from tests.browser.test_marketo_pages import _owner_id
from tests.browser.test_marketo_pages import stub as stub  # noqa: PLC0414
from tests.browser.test_sign_in import ARTIFACTS, assert_no_horizontal_overflow, otp_sign_in
from tests.browser.test_sign_in import browser_page as browser_page  # noqa: PLC0414
from tests.browser.test_sign_in import javascript_enabled as javascript_enabled  # noqa: PLC0414
from tests.browser.test_sign_in import portal as portal  # noqa: PLC0414
from tests.test_marketo_sync import _event, _sql

SUMMIT = "evt_261027_example_summit"


async def _marketo_page(page, portal):
    await marketo_assets.refresh(StubMarketoClient())
    await otp_sign_in(page, portal, "owner@example.com")
    await expect(page.get_by_role("heading", name="Events", exact=True)).to_be_visible()
    event_id = await _event(await _owner_id(), connection_fingerprint(settings), enabled=False)
    await page.goto(f"{portal}/admin/events/{event_id}/marketo")
    await expect(page.get_by_label("Find the program")).to_be_visible()
    return event_id


def _searches(route_url: str) -> bool:
    query = parse_qs(urlparse(route_url).query)
    return "q" in query or "channel" in query


async def test_a_failed_in_page_search_falls_back_to_the_plain_search(
    portal, browser_page, stub, monkeypatch
):
    monkeypatch.setattr(marketo_assets, "CALL_SPACING_SECONDS", 0)
    page = browser_page
    event_id = await _marketo_page(page, portal)
    failed = []

    async def fail_once(route):
        if _searches(route.request.url) and route.request.resource_type == "fetch":
            failed.append(route.request.url)
            await route.fulfill(status=500, body="no")
        else:
            await route.continue_()

    await page.route("**/admin/events/*/marketo?*", fail_once)
    await page.get_by_label("Find the program").fill("summit")
    # The script's fetch failed, so it submitted the search form: a real navigation.
    await expect(page).to_have_url(
        f"{portal}/admin/events/{event_id}/marketo?q=summit&channel=#settings-title"
    )
    assert failed
    program = page.get_by_label("Program", exact=True)
    await expect(program.locator("option", has_text=f"{SUMMIT} (1001)")).to_have_count(1)
    assert stub.calls == []


async def test_an_older_answer_never_replaces_a_newer_list(
    portal, browser_page, stub, monkeypatch
):
    monkeypatch.setattr(marketo_assets, "CALL_SPACING_SECONDS", 0)
    page = browser_page
    await _marketo_page(page, portal)
    release = asyncio.Event()

    async def slow_summit(route):
        query = parse_qs(urlparse(route.request.url).query)
        if query.get("q") == ["summit"]:
            await release.wait()  # held until the newer search has been shown
        await route.continue_()

    await page.route("**/admin/events/*/marketo?*", slow_summit)
    search = page.get_by_label("Find the program")
    program = page.get_by_label("Program", exact=True)
    await search.fill("summit")
    await page.wait_for_timeout(400)  # past the 250 ms pause: the summit fetch is in flight
    await search.fill("workshop")
    workshop = program.locator("option", has_text="evt_260922_example_workshop (1234)")
    await expect(workshop).to_have_count(1)
    release.set()
    await page.wait_for_timeout(500)  # the held answer arrives now, late
    await expect(workshop).to_have_count(1)
    await expect(program.locator("option", has_text=SUMMIT)).to_have_count(0)


async def test_enter_in_the_search_box_searches_and_never_saves(
    portal, browser_page, stub, monkeypatch
):
    monkeypatch.setattr(marketo_assets, "CALL_SPACING_SECONDS", 0)
    page = browser_page
    event_id = await _marketo_page(page, portal)
    async with SessionLocal() as db:
        before = (await db.get(Event, event_id)).configuration_revision
    await page.get_by_label("Member status").fill("Visited Booth")
    await page.get_by_label("Find the program").fill("expo")
    await page.get_by_label("Find the program").press("Enter")
    program = page.get_by_label("Program", exact=True)
    expo = program.locator("option", has_text="evt_251105_example_expo (77)")
    await expect(expo).to_have_count(1)
    await expect(page.get_by_text("Marketo settings saved.")).to_have_count(0)
    # The unsaved member status is still in its field: the search did not leave the page.
    await expect(page.get_by_label("Member status")).to_have_value("Visited Booth")
    async with SessionLocal() as db:
        event = await db.get(Event, event_id)
        assert event.configuration_revision == before and event.marketo_member_status is None


async def _leave(page, crumb) -> None:
    """Follow the breadcrumb, dismissing any leave-the-page prompt (so the page stays)."""
    await crumb.click(no_wait_after=True)
    await page.wait_for_timeout(500)


def _prompts(page) -> list[str]:
    seen: list[str] = []

    async def dismiss(dialog):
        seen.append(dialog.type)
        await dialog.dismiss()

    page.on("dialog", dismiss)
    return seen


async def test_a_settings_edit_asks_before_leaving(portal, browser_page, stub, monkeypatch):
    """The guard the search must not trip still works on this page."""
    monkeypatch.setattr(marketo_assets, "CALL_SPACING_SECONDS", 0)
    page = browser_page
    await _marketo_page(page, portal)
    prompts = _prompts(page)
    await page.get_by_label("Member status").fill("Attended")
    crumb = page.get_by_role("navigation", name="Breadcrumb").get_by_role("link", name="Sync Booth")
    await _leave(page, crumb)
    assert prompts == ["beforeunload"]
    await expect(page.get_by_label("Member status")).to_have_value("Attended")


async def test_a_channel_filter_alone_is_no_unsaved_edit(portal, browser_page, stub, monkeypatch):
    monkeypatch.setattr(marketo_assets, "CALL_SPACING_SECONDS", 0)
    page = browser_page
    event_id = await _marketo_page(page, portal)
    prompts = _prompts(page)
    await page.get_by_label("Channel").select_option("Events")
    await expect(page.locator("#choice-help")).to_contain_text("newest")
    crumb = page.get_by_role("navigation", name="Breadcrumb").get_by_role("link", name="Sync Booth")
    await _leave(page, crumb)
    assert prompts == []
    await expect(page).to_have_url(f"{portal}/admin/events/{event_id}")


async def test_typing_a_search_and_clicking_away_is_no_unsaved_edit(
    portal, browser_page, stub, monkeypatch
):
    """marketo-picker.js promises that a search is not an unsaved settings edit. The search box
    sits inside the settings form; the script stops its `input` events, but the `change` event
    the box fires when it loses focus still reaches forms.js, which marks the form dirty."""
    monkeypatch.setattr(marketo_assets, "CALL_SPACING_SECONDS", 0)
    page = browser_page
    event_id = await _marketo_page(page, portal)
    prompts = _prompts(page)
    await page.get_by_label("Find the program").fill("summit")
    await expect(
        page.get_by_label("Program", exact=True).locator("option", has_text=SUMMIT)
    ).to_have_count(1)
    crumb = page.get_by_role("navigation", name="Breadcrumb").get_by_role("link", name="Sync Booth")
    await _leave(page, crumb)  # the click moves focus off the search box first
    assert prompts == [], "a search alone asked before leaving the page"
    await expect(page).to_have_url(f"{portal}/admin/events/{event_id}")


LONG = "evt_261118_" + "very_long_regional_partner_summit_name_" * 3 + "ünïcödé_東京"


@pytest.mark.parametrize(
    "width,theme", [(1280, "light"), (375, "light"), (1280, "dark"), (375, "dark")]
)
async def test_a_long_unicode_program_with_no_sfdc_campaign_fits_every_page(
    portal, browser_page, stub, monkeypatch, width, theme
):
    """The Check card's snapshot (Program, Type, Channel, SFDC campaign "None linked in Marketo
    yet") and the name on the overview and the events list, with a long unicode name."""
    monkeypatch.setattr(marketo_assets, "CALL_SPACING_SECONDS", 0)
    page = browser_page
    await page.set_viewport_size({"width": width, "height": 900})
    await page.emulate_media(color_scheme=theme)
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    stub.programs[STUB_PROGRAM_NO_SFDC] = dataclasses.replace(
        stub.programs[STUB_PROGRAM_NO_SFDC], name=LONG
    )
    event_id = await _marketo_page(page, portal)
    await page.get_by_label("Program id").fill(str(STUB_PROGRAM_NO_SFDC))
    await page.get_by_label("Member status").fill("Attended")
    await page.get_by_role("button", name="Save").click()
    await expect(page.get_by_role("status")).to_have_text("Marketo settings saved.")
    await page.get_by_role("button", name="Run Check").click()
    check = page.locator("#check")
    await expect(check.get_by_text("None linked in Marketo yet")).to_be_visible()
    label = f"Attended in {LONG} ({STUB_PROGRAM_NO_SFDC})"
    await expect(check.get_by_text(label)).to_be_visible()
    await assert_no_horizontal_overflow(page)
    await check.screenshot(path=str(ARTIFACTS / f"picker-edge-check-{width}-{theme}.png"))
    for path, name in ((f"/admin/events/{event_id}", "overview"), ("/admin/events", "events")):
        await page.goto(f"{portal}{path}")
        await expect(page.get_by_text(label)).to_be_visible()
        await assert_no_horizontal_overflow(page)
        await page.screenshot(
            path=str(ARTIFACTS / f"picker-edge-{name}-{width}-{theme}.png"), full_page=True
        )


@pytest.mark.parametrize("width", [1280, 375])
async def test_the_empty_list_and_a_search_with_no_match_read_clearly(
    portal, browser_page, stub, monkeypatch, width
):
    monkeypatch.setattr(marketo_assets, "CALL_SPACING_SECONDS", 0)
    page = browser_page
    await page.set_viewport_size({"width": width, "height": 900})
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    event_id = await _marketo_page(page, portal)
    await page.get_by_label("Find the program").fill("no_such_program_anywhere")
    program = page.get_by_label("Program", exact=True)
    await expect(program.locator("option")).to_have_text(["No program matches"])
    await expect(page.locator("#choice-help")).to_contain_text("No program in the list matches.")
    await assert_no_horizontal_overflow(page)
    await page.locator("#settings-title").locator("..").screenshot(
        path=str(ARTIFACTS / f"picker-edge-no-match-{width}.png")
    )
    await _sql("DELETE FROM marketo_program")
    await page.goto(f"{portal}/admin/events/{event_id}/marketo")
    await expect(page.get_by_text("The Marketo program list is empty")).to_be_visible()
    await expect(page.get_by_label("Find the program")).to_have_count(0)
    await page.locator("#settings-title").locator("..").screenshot(
        path=str(ARTIFACTS / f"picker-edge-empty-list-{width}.png")
    )
