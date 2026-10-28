"""The Marketo health banner and the cross-event Marketo sync page in a real browser (spec MKT-5
amendment): the banner shows on every page while a lead failed and hides once it synced, the
page lists each event and retries every failed lead from the keyboard, and live Marketo without
a webhook says that no alert target is configured — at desktop and 375 px, in both appearances.

No test reaches Marketo: the provider is the stub, and the page views make no client call.
"""

import pytest
from playwright.async_api import expect
from sqlalchemy import select

from app.config import settings
from app.core.marketo import connection_fingerprint
from app.database import SessionLocal
from app.models import MarketoSync, User
from app.worker import sweep_marketo_eligibility
from tests.browser.test_company_page import CONTRAST
from tests.browser.test_sign_in import ARTIFACTS, assert_no_horizontal_overflow, otp_sign_in
from tests.browser.test_sign_in import browser_page as browser_page  # noqa: PLC0414
from tests.browser.test_sign_in import javascript_enabled as javascript_enabled  # noqa: PLC0414
from tests.browser.test_sign_in import portal as portal  # noqa: PLC0414
from tests.test_marketo_sync import _event, _lead, _sql, _synced

ATTENTION = "The Marketo sync needs attention."
NO_TARGET = "No alert target is configured."


@pytest.fixture
def stub(monkeypatch):
    monkeypatch.setattr(settings, "marketo_provider", "stub")
    monkeypatch.setattr(settings, "marketo_base_url", "https://mkto.example")
    monkeypatch.setattr(settings, "marketo_client_id", "scanme-browser-tests")


async def _owner_id():
    async with SessionLocal() as db:
        return (
            await db.execute(select(User.id).where(User.email == "owner@example.com"))
        ).scalar_one()


async def _states(event_ids) -> list[str]:
    async with SessionLocal() as db:
        return sorted(
            (
                await db.execute(
                    select(MarketoSync.state).where(MarketoSync.event_id.in_(event_ids))
                )
            ).scalars()
        )


@pytest.mark.parametrize(
    "width,theme", [(1280, "light"), (375, "light"), (1280, "dark"), (375, "dark")]
)
async def test_the_banner_shows_while_unhealthy_and_the_page_retries_every_failed_lead(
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
    owner = await _owner_id()
    fp = connection_fingerprint(settings)
    first, second = await _event(owner, fp), await _event(owner, fp)
    await _sql("UPDATE event SET name = 'Second Booth' WHERE id = :id", id=second)
    ada = await _lead(first, owner, email="ada@example.com", first_name="Ada")
    grace = await _lead(second, owner, email="grace@example.com", first_name="Grace")
    await sweep_marketo_eligibility({})

    banner = page.get_by_role("note").filter(has_text=ATTENTION)
    await page.reload()
    await expect(banner).to_have_count(0)  # healthy: no banner

    await _sql("UPDATE marketo_sync SET state = 'failed', attempts = 5")
    for path in ("/admin/events", f"/admin/events/{first}", "/admin/team"):
        await page.goto(portal + path)
        await expect(banner).to_be_visible()
        await expect(banner).to_contain_text("2 leads failed.")
    assert await banner.locator("strong").evaluate(CONTRAST) >= 4.5
    await page.screenshot(
        path=str(ARTIFACTS / f"marketo-health-banner-{width}-{theme}.png"), full_page=True
    )
    await assert_no_horizontal_overflow(page)

    # From the banner to the cross-event page.
    await banner.get_by_role("link", name="Open Marketo sync").click()
    await expect(page.get_by_role("heading", name="Marketo sync", exact=True)).to_be_visible()
    table = page.get_by_role("table")
    await expect(table).to_contain_text("Second Booth")
    await expect(table).to_contain_text("Sync Booth")
    await expect(table.get_by_text("Needs attention")).to_have_count(2)
    await expect(page.get_by_role("link", name="Marketo sync", exact=True)).to_have_attribute(
        "aria-current", "page"
    )
    await page.screenshot(
        path=str(ARTIFACTS / f"marketo-health-page-{width}-{theme}.png"), full_page=True
    )
    await assert_no_horizontal_overflow(page)

    retry = page.get_by_role("button", name="Retry all failed (2)")
    await retry.focus()
    await expect(retry).to_be_focused()
    await page.keyboard.press("Enter")
    await expect(page.get_by_role("status")).to_have_text(
        "Queued 2 leads again. Reload this page to see their progress."
    )
    assert await _states([first, second]) == ["queued", "queued"]
    await expect(page.get_by_role("button", name="Retry all failed", exact=False)).to_have_count(0)

    # Synced: the banner goes away on every page.
    await _synced(ada)
    await _synced(grace)
    for path in ("/admin/marketo", "/admin/events"):
        await page.goto(portal + path)
        await expect(banner).to_have_count(0)
    await expect(page.get_by_role("note").filter(has_text=NO_TARGET)).to_have_count(0)
    assert not errors


@pytest.mark.parametrize("width,theme", [(1280, "light"), (375, "dark")])
async def test_live_marketo_without_a_webhook_says_no_alert_target_is_configured(
    portal, browser_page, stub, monkeypatch, width, theme
):
    page = browser_page
    await page.set_viewport_size({"width": width, "height": 900})
    await page.emulate_media(color_scheme=theme)
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    await otp_sign_in(page, portal, "owner@example.com")
    await expect(page.get_by_role("heading", name="Events", exact=True)).to_be_visible()
    note = page.get_by_role("note").filter(has_text=NO_TARGET)
    await expect(note).to_have_count(0)  # the stub is not live
    monkeypatch.setattr(settings, "marketo_provider", "live")  # page views make no call
    await page.reload()
    await expect(note).to_be_visible()
    assert await note.locator("strong").evaluate(CONTRAST) >= 4.5
    await page.screenshot(
        path=str(ARTIFACTS / f"marketo-no-alert-target-{width}-{theme}.png"), full_page=True
    )
    await assert_no_horizontal_overflow(page)
    monkeypatch.setattr(settings, "alert_webhook_url", "https://hooks.example/services/x")
    await page.reload()
    await expect(note).to_have_count(0)
