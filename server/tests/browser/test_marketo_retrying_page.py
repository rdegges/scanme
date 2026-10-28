"""A long Marketo outage in a real browser (spec MKT-4 amendment, docs/operations.md "A long
Marketo outage"): a lead that a Marketo server error keeps retrying is not failed, so the pages
offer no Retry for it; the cross-event page counts it as retrying, and once it has waited past
MARKETO_HEALTH_MAX_AGE_MINUTES the banner says so on every page. The event's own page shows the
lead queued with its last error. At desktop and 375 px, in both appearances.

No test reaches Marketo: the provider is the stub, and the page views make no client call.
"""

import pytest
from playwright.async_api import expect

from app.config import settings
from app.core.marketo import MarketoError, connection_fingerprint
from app.worker import sweep_marketo_eligibility
from tests.browser.test_company_page import CONTRAST
from tests.browser.test_marketo_health_page import ATTENTION, _owner_id
from tests.browser.test_marketo_health_page import stub as stub  # noqa: PLC0414
from tests.browser.test_sign_in import ARTIFACTS, assert_no_horizontal_overflow, otp_sign_in
from tests.browser.test_sign_in import browser_page as browser_page  # noqa: PLC0414
from tests.browser.test_sign_in import javascript_enabled as javascript_enabled  # noqa: PLC0414
from tests.browser.test_sign_in import portal as portal  # noqa: PLC0414
from tests.test_marketo_sync import _event, _lead, _sql

HTTP_5XX = str(MarketoError("http_5xx"))


@pytest.mark.parametrize(
    "width,theme", [(1280, "light"), (375, "light"), (1280, "dark"), (375, "dark")]
)
async def test_a_lead_retrying_through_an_outage_is_late_not_failed(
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
    event_id = await _event(owner, connection_fingerprint(settings))
    await _lead(event_id, owner, email="ada@example.com", first_name="Ada")
    await sweep_marketo_eligibility({})

    banner = page.get_by_role("note").filter(has_text=ATTENTION)
    # Two minutes into the outage: retrying, still healthy.
    await _sql(
        "UPDATE marketo_sync SET state = 'queued', attempts = 0, retries = 3, last_error = :e, "
        "last_attempt_at = now(), next_attempt_at = now() + interval '4 min'",
        e=HTTP_5XX,
    )
    await page.goto(portal + "/admin/marketo")
    await expect(page.get_by_text("Healthy.", exact=False)).to_be_visible()
    await expect(banner).to_have_count(0)
    retrying = page.locator("td[data-label='Retrying']")
    await expect(retrying).to_have_text("1")
    await expect(page.locator("td[data-label='Failed']")).to_have_text("0")
    await page.screenshot(
        path=str(ARTIFACTS / f"marketo-retrying-healthy-{width}-{theme}.png"), full_page=True
    )

    # Three hours into the outage: late, never failed, and nothing to Retry.
    await _sql(
        "UPDATE marketo_sync SET retries = 12, created_at = now() - interval '3 hours', "
        "next_attempt_at = now() + interval '50 min'"
    )
    await _sql("UPDATE lead SET updated_at = now() - interval '3 hours'")
    for path in ("/admin/events", "/admin/team"):
        await page.goto(portal + path)
        await expect(banner).to_be_visible()
        await expect(banner).to_contain_text("1 lead waited more than 15 minutes for Marketo.")
        await expect(banner).not_to_contain_text("failed")
    assert await banner.locator("strong").evaluate(CONTRAST) >= 4.5
    await page.screenshot(
        path=str(ARTIFACTS / f"marketo-retrying-banner-{width}-{theme}.png"), full_page=True
    )
    await assert_no_horizontal_overflow(page)

    await page.goto(portal + "/admin/marketo")
    await expect(page.get_by_text("Needs attention.", exact=True)).to_be_visible()
    late = page.get_by_text("1 lead waited more than 15 minutes for Marketo.")
    await expect(late).to_be_visible()
    await expect(retrying).to_have_text("1")
    await expect(page.locator("td[data-label='Failed']")).to_have_text("0")
    await expect(page.locator("td[data-label='Oldest unsynced']")).not_to_have_text("—")
    await expect(page.get_by_role("button", name="Retry all failed", exact=False)).to_have_count(0)
    await page.screenshot(
        path=str(ARTIFACTS / f"marketo-retrying-page-{width}-{theme}.png"), full_page=True
    )
    await assert_no_horizontal_overflow(page)

    await page.goto(portal + f"/admin/events/{event_id}/marketo")
    table = page.get_by_role("table")
    await expect(table).to_contain_text("Queued")
    await expect(table).to_contain_text(HTTP_5XX)
    await expect(page.get_by_role("button", name="Retry", exact=False)).to_have_count(0)
    await page.screenshot(
        path=str(ARTIFACTS / f"marketo-retrying-event-{width}-{theme}.png"), full_page=True
    )
    await assert_no_horizontal_overflow(page)
    assert not errors
