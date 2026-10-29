"""A kept lead on the event's Marketo page in a real browser (spec MKT-4 amendment, BDFL M11):
the Outcome cell says "Kept at <hot status> in Marketo", next to the other outcomes, with a
long unicode status name that must wrap, not overflow — at desktop and 375 px, in both
appearances.

No test reaches Marketo: the provider is the stub, and the page view makes no client call.
"""

import pytest
from playwright.async_api import expect

from app.config import settings
from app.core.marketo import connection_fingerprint
from app.worker import sweep_marketo_eligibility
from tests.browser.test_company_page import CONTRAST
from tests.browser.test_marketo_health_page import _owner_id
from tests.browser.test_marketo_health_page import stub as stub  # noqa: PLC0414
from tests.browser.test_sign_in import ARTIFACTS, assert_no_horizontal_overflow, otp_sign_in
from tests.browser.test_sign_in import browser_page as browser_page  # noqa: PLC0414
from tests.browser.test_sign_in import javascript_enabled as javascript_enabled  # noqa: PLC0414
from tests.browser.test_sign_in import portal as portal  # noqa: PLC0414
from tests.test_marketo_sync import _event, _lead, _sql

HOT = "Visited Booth - Hot Lead"
LONG = ("Stand visité – Lead chaud prioritaire 🔥 " * 3)[:80]


async def _synced(lead_id, membership, status):
    await _sql(
        "UPDATE marketo_sync SET state = 'synced', phase = 'complete', upsert_outcome = "
        "'updated', membership_outcome = :m, sent_program_id = 1001, sent_member_status = :s, "
        "kept_member_status = :k, last_attempt_at = now() WHERE lead_id = :id",
        id=lead_id, m=membership, s=status, k=status if membership == "kept" else None,
    )


@pytest.mark.parametrize(
    "width,theme", [(1280, "light"), (375, "light"), (1280, "dark"), (375, "dark")]
)
async def test_a_kept_lead_on_the_event_marketo_page(portal, browser_page, stub, width, theme):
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
    await _sql("UPDATE event SET name = 'Hot Booth' WHERE id = :id", id=event_id)
    kept = await _lead(event_id, owner, email="ada@example.com", first_name="Ada")
    long = await _lead(event_id, owner, email="zoe@example.com", first_name="Zoë")
    applied = await _lead(event_id, owner, email="grace@example.com", first_name="Grace")
    await sweep_marketo_eligibility({})
    await _synced(kept, "kept", HOT)
    await _synced(long, "kept", LONG)
    await _synced(applied, "applied", "Visited Booth")

    await page.goto(f"{portal}/admin/events/{event_id}/marketo")
    rows = page.locator("#leads")
    cell = rows.get_by_role("row").filter(has_text="ada@example.com").locator(
        '[data-label="Outcome"]'
    )
    await expect(cell).to_have_text(f"Kept at {HOT} in Marketo")
    long_cell = rows.get_by_role("row").filter(has_text="zoe@example.com").locator(
        '[data-label="Outcome"]'
    )
    await expect(long_cell).to_have_text(f"Kept at {LONG} in Marketo")
    await expect(
        rows.get_by_role("row").filter(has_text="grace@example.com").locator(
            '[data-label="Outcome"]'
        )
    ).to_have_text("Updated in Marketo, added to the program as Visited Booth")
    assert await cell.evaluate(CONTRAST) >= 4.5
    # The long name wraps inside its cell: the cell is no wider than the table.
    assert await long_cell.evaluate(
        "c => c.getBoundingClientRect().right <= c.closest('table').getBoundingClientRect()"
        ".right + 1"
    )
    await page.screenshot(
        path=str(ARTIFACTS / f"marketo-kept-event-{width}-{theme}.png"), full_page=True
    )
    await assert_no_horizontal_overflow(page)
    assert not errors
