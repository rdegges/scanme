"""Acceptance-gate tester checks for the event Marketo page in a real browser (spec MKT-5, PR
10): the states the main scenario does not reach. Long unbroken attendee text, the longest
Marketo error the column holds, and every holding sentence must fit at 375 px and at desktop
width; the connection-changed notice and a stale-form conflict must be visible and readable
in both appearances; with Marketo off, Run Check is disabled and the page still saves.

No test reaches Marketo: Check is never pressed with a live provider.
"""

import pytest
from playwright.async_api import expect

from app.config import settings
from app.core import marketo_sync
from app.core.marketo import connection_fingerprint
from app.database import SessionLocal
from app.deps import CurrentUser
from app.worker import sweep_marketo_eligibility
from tests.browser.test_company_page import CONTRAST
from tests.browser.test_marketo_pages import _owner_id, assert_table_fits_its_card
from tests.browser.test_marketo_pages import stub as stub  # noqa: PLC0414
from tests.browser.test_sign_in import ARTIFACTS, assert_no_horizontal_overflow, otp_sign_in
from tests.browser.test_sign_in import browser_page as browser_page  # noqa: PLC0414
from tests.browser.test_sign_in import javascript_enabled as javascript_enabled  # noqa: PLC0414
from tests.browser.test_sign_in import portal as portal  # noqa: PLC0414
from tests.test_marketo_sync import PROGRAM, STATUS, _event, _lead, _sql

LONG_NAME = "Maximiliana" + "x" * 60 + " Ünïcødé-Ōkubo-株式会社"
LONG_EMAIL = "a" * 70 + "@very-long-subdomain-for-overflow.example.com"


@pytest.mark.parametrize(
    "width,theme", [(1280, "light"), (375, "light"), (1280, "dark"), (375, "dark")]
)
async def test_long_content_holds_and_the_connection_notice_fit(
    portal, browser_page, stub, monkeypatch, width, theme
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
    failing = await _lead(event_id, owner, email=LONG_EMAIL, first_name=LONG_NAME)
    holds = {
        reason: await _lead(event_id, owner, email=f"{reason}@example.com", first_name=reason)
        for reason in ("marketo_person_collision", "marketo_email_conflict", "marketo_suppressed")
    }
    await sweep_marketo_eligibility({})
    await _sql(
        "UPDATE marketo_sync SET state = 'failed', attempts = 5, phase = 'upserted', "
        "upsert_outcome = 'created', membership_outcome = 'failed', membership_code = 1013, "
        "last_error = :e, last_attempt_at = now() WHERE lead_id = :id",
        # The worker writes fixed code-table sentences (MKT-4), so a long error has spaces.
        e=("Marketo 1013: unrecognized Marketo error " * 5).strip()[:200], id=failing,
    )
    for reason, lead_id in holds.items():
        await _sql(
            "UPDATE marketo_sync SET state = 'held', hold_reason = :r WHERE lead_id = :id",
            r=reason, id=lead_id,
        )

    # A new instance is configured; the rows still belong to the old one.
    monkeypatch.setattr(settings, "marketo_base_url", "https://other-mkto.example")
    await page.goto(f"{portal}/admin/events/{event_id}/marketo")
    notice = page.get_by_role("note").filter(has_text="Marketo connection changed")
    await expect(notice).to_be_visible()
    assert await notice.evaluate(CONTRAST) >= 4.5
    await expect(page.get_by_role("table")).to_contain_text("Correct this lead’s email")
    await expect(page.get_by_role("table")).to_contain_text(
        "Added to Marketo, program status not set (Marketo 1013)"
    )
    await page.screenshot(
        path=str(ARTIFACTS / f"marketo-long-{width}-{theme}.png"), full_page=True
    )
    await assert_no_horizontal_overflow(page)
    await assert_table_fits_its_card(page, "rows-title")

    # Retry is reachable by keyboard with a visible focus ring.
    retry = page.get_by_role("button", name="Retry " + LONG_NAME)
    await retry.focus()
    await expect(retry).to_be_focused()
    assert await retry.evaluate("e => getComputedStyle(e).outlineStyle") != "none"

    # A colleague saves while the form is open: the conflict is shown with both values.
    async with SessionLocal() as db, db.begin():
        await marketo_sync.set_marketo_settings(
            db, actor=CurrentUser(id=owner, role="owner"), request_id="t", event_id=event_id,
            program_id=PROGRAM, member_status=STATUS + " Late", hot_member_status=None,
            dry_run=True, enabled=False,
        )
    await page.get_by_label("Member status").fill("My Entry Status")
    await page.get_by_role("button", name="Save").click()
    conflict = page.locator("section.conflict")
    await expect(conflict).to_contain_text("Someone else changed this event first.")
    await expect(conflict).to_contain_text(STATUS + " Late")
    await expect(page.get_by_label("Member status")).to_have_value("My Entry Status")
    await page.screenshot(
        path=str(ARTIFACTS / f"marketo-conflict-{width}-{theme}.png"), full_page=True
    )
    await assert_no_horizontal_overflow(page)

    # The lead detail section and the preview fit the same long content.
    await page.goto(f"{portal}/admin/leads/{failing}")
    await expect(page.locator("section[aria-labelledby='marketo-title']")).to_be_visible()
    await assert_no_horizontal_overflow(page)
    await page.goto(f"{portal}/admin/events/{event_id}/marketo/leads/{failing}")
    fields = page.locator("section[aria-labelledby='fields-title']")
    await expect(fields.locator("dl").first).to_contain_text(LONG_EMAIL)
    await assert_no_horizontal_overflow(page)
    await page.get_by_text("Technical details").click()
    await expect(page.get_by_role("table")).to_contain_text(LONG_EMAIL)
    await page.screenshot(
        path=str(ARTIFACTS / f"marketo-preview-long-{width}-{theme}.png"), full_page=True
    )
    await assert_no_horizontal_overflow(page)
    assert stub.calls == []
    assert not errors


@pytest.mark.parametrize("width", [1280, 375])
async def test_marketo_off_disables_check_and_still_saves(portal, browser_page, width):
    page = browser_page
    await page.set_viewport_size({"width": width, "height": 900})
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    assert settings.marketo_provider == "disabled"
    await otp_sign_in(page, portal, "owner@example.com")
    await expect(page.get_by_role("heading", name="Events", exact=True)).to_be_visible()
    event_id = await _event(await _owner_id(), "unused", enabled=False)
    await page.goto(f"{portal}/admin/events/{event_id}/marketo")
    await expect(page.get_by_role("note").filter(has_text="Marketo is off")).to_be_visible()
    await expect(page.get_by_role("button", name="Run Check")).to_be_disabled()
    await expect(page.get_by_text("Simulated Marketo")).to_have_count(0)
    await page.get_by_label("Program id").fill("1001")
    await page.get_by_label("Member status").fill("Visited Booth")
    await page.get_by_role("button", name="Save").click()
    await expect(page.get_by_role("status")).to_have_text("Marketo settings saved.")
    await page.screenshot(path=str(ARTIFACTS / f"marketo-off-{width}.png"), full_page=True)
    await assert_no_horizontal_overflow(page)
