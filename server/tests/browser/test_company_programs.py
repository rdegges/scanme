"""The Company page's Marketo program list in a real browser (T-ASSET, P10): how many programs
the list holds and as of when, the folders and the count outside them, a stopped refresh, and
"Refresh list" with its cooldown, at desktop and 375 px in both appearances.

No test reaches Marketo or Redis: the list is filled from a `StubMarketoClient`, and the
portal's Redis is an in-memory fake that records the queued job.
"""

import pytest
from playwright.async_api import expect
from sqlalchemy import select

from app.config import settings
from app.core import marketo_assets
from app.core.marketo import STUB_EVENTS_FOLDER, MarketoError, StubMarketoClient
from app.database import SessionLocal
from app.models import MarketoProgramRefresh
from app.web.app import _human_time
from tests.browser.test_company_page import CONTRAST, assert_focus_is_visible
from tests.browser.test_sign_in import ARTIFACTS, assert_no_horizontal_overflow, otp_sign_in
from tests.browser.test_sign_in import browser_page as browser_page  # noqa: PLC0414
from tests.browser.test_sign_in import javascript_enabled as javascript_enabled  # noqa: PLC0414
from tests.browser.test_sign_in import portal as portal  # noqa: PLC0414
from tests.test_marketo_assets import FakeRedis


@pytest.fixture
def marketo_on(monkeypatch):
    monkeypatch.setattr(settings, "marketo_provider", "stub")
    monkeypatch.setattr(settings, "marketo_base_url", "https://mkto.example")
    monkeypatch.setattr(settings, "marketo_client_id", "scanme-browser-tests")
    monkeypatch.setattr(settings, "marketo_program_folder_ids", str(STUB_EVENTS_FOLDER))
    redis = FakeRedis()

    async def connect():
        return redis

    monkeypatch.setattr(marketo_assets, "_redis", connect)
    monkeypatch.setattr(marketo_assets, "CALL_SPACING_SECONDS", 0)
    return redis


async def _state() -> MarketoProgramRefresh:
    async with SessionLocal() as db:
        return (await db.execute(select(MarketoProgramRefresh))).scalar_one()


def _row(page, label):
    return page.locator("section[aria-labelledby='programs-title'] dl > div").filter(
        has=page.locator("dt").get_by_text(label, exact=True)
    ).locator("dd")


@pytest.mark.parametrize(
    "width,theme", [(1280, "light"), (375, "light"), (1280, "dark"), (375, "dark")]
)
async def test_the_program_list_shows_as_of_and_refresh_list_queues_once(
    portal, browser_page, marketo_on, width, theme
):
    page = browser_page
    await page.set_viewport_size({"width": width, "height": 900})
    await page.emulate_media(color_scheme=theme)
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    stub = StubMarketoClient()
    complete = await marketo_assets.refresh(stub)
    refreshed = await _state()
    # Then a run that stopped on a spent daily quota, as the nightly job would leave it.
    stub.fail_next("browse_programs", MarketoError("607"))
    await marketo_assets.refresh(stub)
    stopped = await _state()

    await otp_sign_in(page, portal, "owner@example.com")
    await expect(page.get_by_role("heading", name="Events", exact=True)).to_be_visible()
    await page.get_by_role("navigation").get_by_role("link", name="Company").click()
    card = page.locator("section[aria-labelledby='programs-title']")
    await expect(card.get_by_role("heading", name="Marketo programs")).to_be_visible()
    await expect(_row(page, "Programs in the list")).to_have_text(str(complete.kept))
    await expect(_row(page, "List as of")).to_have_text(
        _human_time(refreshed.refreshed_at, "UTC")
    )
    await expect(_row(page, "Folders")).to_have_text(f"{STUB_EVENTS_FOLDER}, to 10 levels below")
    await expect(_row(page, "Outside the fetched folders")).to_have_text(str(complete.outside))
    stop = _row(page, "Last refresh stopped")
    await expect(stop).to_have_text(
        f"Marketo 607: daily API quota reached at {_human_time(stopped.stopped_at, 'UTC')}. "
        "The next run continues from there."
    )
    assert await stop.locator(".error-inline").evaluate(CONTRAST) >= 4.5
    await expect(_row(page, "Refresh")).to_have_text(
        "Paused. The run at minute 53 of each hour continues it. Until it ends, the list can "
        "still show programs that were removed in Marketo."
    )
    await page.screenshot(
        path=str(ARTIFACTS / f"company-programs-{width}-{theme}.png"), full_page=True
    )
    await assert_no_horizontal_overflow(page)

    # Keyboard: the button is reachable, has a visible focus ring, and Enter sends it.
    refresh = card.get_by_role("button", name="Refresh list")
    await refresh.focus()
    await assert_focus_is_visible(refresh)
    await page.keyboard.press("Enter")
    await expect(card.get_by_role("status")).to_have_text(
        "Refresh requested. The list updates within a few minutes."
    )
    assert [name for name, _ in marketo_on.jobs] == ["refresh_marketo_programs"]
    await page.screenshot(
        path=str(ARTIFACTS / f"company-programs-queued-{width}-{theme}.png"), full_page=True
    )
    await assert_no_horizontal_overflow(page)

    await card.get_by_role("button", name="Refresh list").click()
    await expect(card.get_by_role("status")).to_have_text(
        "A refresh was requested less than 5 minutes ago. Try again later."
    )
    assert len(marketo_on.jobs) == 1
    await assert_no_horizontal_overflow(page)
    assert errors == []


async def test_with_marketo_off_the_company_page_shows_no_program_list(portal, browser_page):
    page = browser_page
    await otp_sign_in(page, portal, "owner@example.com")
    await expect(page.get_by_role("heading", name="Events", exact=True)).to_be_visible()
    await page.goto(portal + "/admin/company")
    await expect(page.get_by_role("heading", name="Marketo connection")).to_be_visible()
    await expect(page.get_by_role("heading", name="Marketo programs")).to_have_count(0)
    await expect(page.get_by_role("button", name="Refresh list")).to_have_count(0)
