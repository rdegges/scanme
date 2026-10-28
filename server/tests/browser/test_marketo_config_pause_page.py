"""A paused event and a paused connection in a real browser (spec MKT-4 amendment of
2026-10-28): the event's Marketo page labels the `marketo_config` hold and says what to do, the
cross-event Marketo sync page counts the event's rows as paused and the connection's rows as
retrying, and the health banner shows once they waited past the maximum age — at desktop and
375 px, in both appearances.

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
from tests.test_marketo_sync import _event, _lead, _sql, _state

REFUSED = "Marketo refused the program or status"
OLD = "now() - interval '2 hours'"


@pytest.mark.parametrize(
    "width,theme", [(1280, "light"), (375, "light"), (1280, "dark"), (375, "dark")]
)
async def test_a_paused_event_and_a_paused_connection_on_the_portal(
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
    paused, down = await _event(owner, fp), await _event(owner, fp)
    await _sql("UPDATE event SET name = 'Paused Booth' WHERE id = :id", id=paused)
    await _sql("UPDATE event SET name = 'Refused Credentials Booth' WHERE id = :id", id=down)
    ada = await _lead(paused, owner, email="ada@example.com", first_name="Ada")
    zoe = await _lead(paused, owner, email="zoe@example.com", first_name="Zoë")
    grace = await _lead(down, owner, email="grace@example.com", first_name="Grace")
    await sweep_marketo_eligibility({})
    # The worker met a 1025 for the first event, and a 603 for the connection.
    await _sql("UPDATE event SET marketo_config_failed_at = now() WHERE id = :id", id=paused)
    await sweep_marketo_eligibility({})
    for lead_id in (ada, zoe):
        assert await _state(lead_id) == ("held", "marketo_config")
    await _sql(
        "UPDATE marketo_sync SET retries = 2, last_error = :e, "
        "next_attempt_at = now() + interval '10 minutes' WHERE lead_id = :id",
        e=str(MarketoError("603")), id=grace,
    )

    # Fresh: healthy, no banner. The event page already says why its leads wait.
    banner = page.get_by_role("note").filter(has_text=ATTENTION)
    await page.goto(f"{portal}/admin/events/{paused}/marketo")
    await expect(banner).to_have_count(0)
    rows = page.locator("#leads")
    await expect(rows.get_by_text(REFUSED)).to_have_count(2)
    await expect(rows.get_by_text("then run Check").first).to_be_visible()
    await expect(page.get_by_text(REFUSED, exact=True).first).to_be_visible()
    await page.screenshot(
        path=str(ARTIFACTS / f"marketo-config-pause-event-{width}-{theme}.png"), full_page=True
    )
    await assert_no_horizontal_overflow(page)

    # Waited past the maximum age: the banner shows and the sync page counts both.
    await _sql(f"UPDATE lead SET updated_at = {OLD}")
    await _sql(f"UPDATE marketo_sync SET created_at = {OLD}, queued_at = NULL")
    await page.goto(f"{portal}/admin/events")
    await expect(banner).to_be_visible()
    await expect(banner).to_contain_text("3 leads waited more than")
    assert await banner.locator("strong").evaluate(CONTRAST) >= 4.5
    await page.screenshot(
        path=str(ARTIFACTS / f"marketo-config-pause-banner-{width}-{theme}.png"), full_page=True
    )
    await assert_no_horizontal_overflow(page)
    await banner.get_by_role("link", name="Open Marketo sync").click()
    await expect(page.get_by_role("heading", name="Marketo sync", exact=True)).to_be_visible()
    table = page.get_by_role("table")
    paused_row = table.get_by_role("row").filter(has_text="Paused Booth")
    down_row = table.get_by_role("row").filter(has_text="Refused Credentials Booth")
    await expect(paused_row.locator('[data-label="Paused"]')).to_have_text("2")
    await expect(paused_row.locator('[data-label="Held"]')).to_contain_text(f"{REFUSED}: 2")
    await expect(down_row.locator('[data-label="Retrying"]')).to_have_text("1")
    await expect(table.get_by_text("Needs attention")).to_have_count(2)
    await page.screenshot(
        path=str(ARTIFACTS / f"marketo-config-pause-health-{width}-{theme}.png"), full_page=True
    )
    await assert_no_horizontal_overflow(page)
    assert not errors
