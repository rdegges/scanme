"""Picking the member status and the hot-lead status from the program's channel in a real
browser (AI-4171, P13): the lists show each status's step and success mark and leave hidden
ones out, a hot status equal to the member status is refused, and the Check sentence names the
hot status, at desktop and 375 px in both appearances.

No test reaches Marketo: the program list is filled from a `StubMarketoClient`, and Check calls
the portal's stub.
"""

import re

import pytest
from playwright.async_api import expect

from app.config import settings
from app.core import marketo_assets
from app.core.marketo import STUB_HIDDEN_STATUS, StubMarketoClient, connection_fingerprint
from tests.browser.test_marketo_pages import _owner_id
from tests.browser.test_marketo_pages import stub as stub  # noqa: PLC0414
from tests.browser.test_sign_in import ARTIFACTS, assert_no_horizontal_overflow, otp_sign_in
from tests.browser.test_sign_in import browser_page as browser_page  # noqa: PLC0414
from tests.browser.test_sign_in import javascript_enabled as javascript_enabled  # noqa: PLC0414
from tests.browser.test_sign_in import portal as portal  # noqa: PLC0414
from tests.test_marketo_sync import _event, _sql

HOT = "Visited Booth - Hot Lead"


@pytest.fixture(autouse=True)
def unpaced(monkeypatch):
    monkeypatch.setattr(marketo_assets, "CALL_SPACING_SECONDS", 0)


async def _setup(page, portal):
    """A filled program list (with the channels), a signed-in owner, and an event on program
    1001 with no member status yet."""
    await marketo_assets.refresh(StubMarketoClient())
    await otp_sign_in(page, portal, "owner@example.com")
    await expect(page.get_by_role("heading", name="Events", exact=True)).to_be_visible()
    event_id = await _event(await _owner_id(), connection_fingerprint(settings), enabled=False)
    await _sql("UPDATE event SET marketo_program_id = 1001 WHERE id = :id", id=event_id)
    return event_id


@pytest.mark.parametrize(
    "width,theme", [(1280, "light"), (375, "light"), (1280, "dark"), (375, "dark")]
)
async def test_pick_both_statuses_save_and_check(portal, browser_page, stub, width, theme):
    page = browser_page
    await page.set_viewport_size({"width": width, "height": 900})
    await page.emulate_media(color_scheme=theme)
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    event_id = await _setup(page, portal)
    await page.goto(f"{portal}/admin/events/{event_id}/marketo")

    member = page.get_by_label("Member status")
    hot = page.get_by_label("Hot-lead status")
    await expect(member.locator("option", has_text="Visited Booth (step 30)")).to_have_count(1)
    await expect(hot.locator("option").first).to_have_text("No hot-lead status")
    await expect(hot).to_have_value("")
    await expect(member.locator("option", has_text=STUB_HIDDEN_STATUS)).to_have_count(0)
    await expect(hot.locator("option", has_text=STUB_HIDDEN_STATUS)).to_have_count(0)
    await page.screenshot(
        path=str(ARTIFACTS / f"marketo-status-lists-{width}-{theme}.png"), full_page=True
    )
    await assert_no_horizontal_overflow(page)

    # The same status in both fields is refused, and nothing is saved.
    await member.select_option(label="Visited Booth (step 30)")
    await hot.select_option(label="Visited Booth (step 30)")
    await page.get_by_role("button", name="Save").click()
    await expect(page.get_by_role("alert")).to_have_text(
        "Pick a hot-lead status that differs from the member status, or pick No hot-lead "
        "status."
    )

    await page.get_by_label("Hot-lead status").select_option(label=f"{HOT} (step 30, success)")
    await page.get_by_role("button", name="Save").click()
    await expect(page.get_by_role("status")).to_have_text("Marketo settings saved.")
    await expect(page.get_by_label("Member status")).to_have_value("Visited Booth")
    await expect(page.get_by_label("Hot-lead status")).to_have_value(HOT)

    await page.get_by_role("button", name="Run Check").click()
    await expect(page.get_by_role("status")).to_have_text(
        re.compile(
            r"^Check passed at .+ for this connection, program, and status, and for the "
            rf"hot-lead status {re.escape(HOT)}\.$"
        )
    )
    await expect(page.locator("#check").get_by_text(HOT, exact=True)).to_be_visible()
    await page.screenshot(
        path=str(ARTIFACTS / f"marketo-status-checked-{width}-{theme}.png"), full_page=True
    )
    await assert_no_horizontal_overflow(page)
    assert stub.calls == ["check", "describe_lead_fields"]
    assert errors == []


@pytest.mark.parametrize("javascript_enabled", [False])
async def test_without_javascript_a_typed_program_gets_text_fields(
    portal, browser_page, stub, javascript_enabled
):
    """A program the list does not have: both statuses are typed, and Check decides."""
    page = browser_page
    await page.set_viewport_size({"width": 375, "height": 900})
    event_id = await _setup(page, portal)
    await _sql("UPDATE event SET marketo_program_id = 999999 WHERE id = :id", id=event_id)
    await page.goto(f"{portal}/admin/events/{event_id}/marketo")
    await page.get_by_label("Member status").fill("Visited Booth")
    await page.get_by_label("Hot-lead status").fill("Booked Demo")
    await page.get_by_role("button", name="Save").click()
    await expect(page.get_by_role("status")).to_have_text("Marketo settings saved.")
    await expect(page.get_by_label("Hot-lead status")).to_have_value("Booked Demo")
    await page.screenshot(path=str(ARTIFACTS / "marketo-status-typed-375.png"), full_page=True)
    await assert_no_horizontal_overflow(page)
