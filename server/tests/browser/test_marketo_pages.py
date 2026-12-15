"""The event Marketo page in a real browser (spec MKT-5, PR 10): the push stays disabled until
a Check passes, a Check failure from the stub's fault queue is shown and stores nothing, a
passing Check unlocks the push, and Retry gives failed leads their attempts back — at desktop
and 375 px, in both appearances, with the simulated-Marketo banner on every Marketo surface.

No test reaches Marketo: the portal gets one `StubMarketoClient` whose faults the test scripts.
"""

import re

import pytest
from playwright.async_api import expect
from sqlalchemy import select

from app.config import settings
from app.core import marketo
from app.core.marketo import FieldInfo, MarketoError, StubMarketoClient, connection_fingerprint
from app.database import SessionLocal
from app.models import Event, MarketoSync, User
from app.worker import sweep_marketo_eligibility
from tests.browser.test_company_page import CONTRAST
from tests.browser.test_sign_in import ARTIFACTS, assert_no_horizontal_overflow, otp_sign_in
from tests.browser.test_sign_in import browser_page as browser_page  # noqa: PLC0414
from tests.browser.test_sign_in import javascript_enabled as javascript_enabled  # noqa: PLC0414
from tests.browser.test_sign_in import portal as portal  # noqa: PLC0414
from tests.test_marketo_sync import _event, _lead, _sql

BANNER = "Simulated Marketo — nothing is sent to Marketo."
ENABLE = "Send this event’s leads to Marketo"


class SharedStub(StubMarketoClient):
    """One stub for every request of the test, so the scripted faults persist; the portal
    closes each client it gets, so closing is a no-op here."""

    async def aclose(self):
        pass


@pytest.fixture
def stub(monkeypatch):
    monkeypatch.setattr(settings, "marketo_provider", "stub")
    monkeypatch.setattr(settings, "marketo_base_url", "https://mkto.example")
    monkeypatch.setattr(settings, "marketo_client_id", "scanme-browser-tests")
    monkeypatch.setattr(settings, "marketo_field_conference_notes", "conferenceNotes__c")
    client = SharedStub()
    client.lead_fields["conferenceNotes__c"] = FieldInfo("text", None, True)  # so Check finds it
    monkeypatch.setattr(marketo, "get_marketo_client", lambda: client)
    return client


async def _owner_id():
    async with SessionLocal() as db:
        return (
            await db.execute(select(User.id).where(User.email == "owner@example.com"))
        ).scalar_one()


async def _rows(event_id) -> dict:
    async with SessionLocal() as db:
        rows = (
            await db.execute(select(MarketoSync).where(MarketoSync.event_id == event_id))
        ).scalars()
        return {row.lead_id: (row.state, row.attempts) for row in rows}


async def assert_table_fits_its_card(page, card_id):
    table = await page.get_by_role("table").bounding_box()
    card = await page.locator(f"section[aria-labelledby='{card_id}']").bounding_box()
    assert table["x"] >= card["x"] - 1, (table, card)
    assert table["x"] + table["width"] <= card["x"] + card["width"] + 1, (table, card)


@pytest.mark.parametrize(
    "width,theme", [(1280, "light"), (375, "light"), (1280, "dark"), (375, "dark")]
)
async def test_check_unlocks_the_push_and_retry_resets_attempts(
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
    event_id = await _event(owner, connection_fingerprint(settings), enabled=False)

    # Reached the way an admin reaches it: from the event's overview.
    await page.goto(f"{portal}/admin/events/{event_id}")
    await page.get_by_role("link", name="Marketo", exact=True).click()
    await expect(page.get_by_role("heading", name="Marketo", exact=True)).to_be_visible()
    banner = page.get_by_role("note").filter(has_text=BANNER)
    await expect(banner).to_be_visible()
    assert await banner.locator("strong").evaluate(CONTRAST) >= 4.5
    enable = page.get_by_label(ENABLE)
    await expect(enable).to_be_disabled()  # disabled until a Check passes

    await page.get_by_label("Program id").fill("1001")
    await page.get_by_label("Member status").fill("Visited Booth")
    await page.get_by_role("button", name="Save").click()
    await expect(page.get_by_role("status")).to_have_text("Marketo settings saved.")
    await expect(page.get_by_label(ENABLE)).to_be_disabled()

    # A Check failure from the stub's fault queue: shown, nothing stored, still disabled.
    stub.fail_next("check", MarketoError("program_not_found"))
    await page.get_by_role("button", name="Run Check").click()
    await expect(page.get_by_role("alert")).to_have_text(
        "Check failed: Marketo has no program 1001, or these credentials cannot read it. "
        "Check the program id."
    )
    await expect(page.get_by_label(ENABLE)).to_be_disabled()
    await expect(page.get_by_text("Not checked yet.")).to_be_visible()
    await page.screenshot(
        path=str(ARTIFACTS / f"marketo-check-failed-{width}-{theme}.png"), full_page=True
    )
    await assert_no_horizontal_overflow(page)
    async with SessionLocal() as db:
        assert (await db.get(Event, event_id)).marketo_checked_at is None

    # A passing Check unlocks the push; turning it on is a separate, explicit save.
    await page.get_by_role("button", name="Run Check").click()
    # One line says the Check passed, and when (AI-4124: no second "Check passed." line).
    await expect(page.get_by_role("status")).to_have_text(
        re.compile(r"^Check passed at .+ for this connection, program, and status\.$")
    )
    await expect(page.get_by_label(ENABLE)).to_be_enabled()
    await page.get_by_label(ENABLE).check()
    await page.get_by_role("button", name="Save").click()
    await expect(page.get_by_role("status")).to_have_text("Marketo settings saved.")
    await expect(page.get_by_text("Push: On", exact=False)).to_be_visible()
    assert stub.calls == ["check", "check", "describe_lead_fields"]

    # Leads reach the page through the sweep; two of them have used up their attempts.
    names = ("Ada", "Grace", "Linus")
    leads = [
        await _lead(event_id, owner, email=f"{name.lower()}@example.com", first_name=name)
        for name in names
    ]
    await _lead(event_id, owner, email="review@example.com", first_name="Rita", needs_review=True)
    await sweep_marketo_eligibility({})
    for lead_id in leads[:2]:
        await _sql(
            "UPDATE marketo_sync SET state = 'failed', attempts = :n, "
            "last_error = 'Marketo 606: rate limit reached (100 calls per 20 seconds)', "
            "last_attempt_at = now() WHERE lead_id = :id",
            n=settings.marketo_max_tries, id=lead_id,
        )
    await page.reload()
    await expect(page.get_by_role("table")).to_contain_text("Ada")
    await expect(page.get_by_role("table")).to_contain_text("Needs review")
    await expect(page.locator(".stat-grid")).to_contain_text("Failed")
    await page.screenshot(path=str(ARTIFACTS / f"marketo-{width}-{theme}.png"), full_page=True)
    await assert_no_horizontal_overflow(page)
    await assert_table_fits_its_card(page, "rows-title")

    # Retry one lead from its row, from the keyboard; then every remaining failure.
    retry_ada = page.get_by_role("button", name="Retry Ada")
    await retry_ada.focus()
    await expect(retry_ada).to_be_focused()
    await page.keyboard.press("Enter")
    await expect(page.get_by_role("status")).to_have_text(
        "Queued 1 lead again. Reload this page to see their progress."
    )
    rows = await _rows(event_id)
    assert rows[leads[0]] == ("queued", 0) and rows[leads[1]][0] == "failed"
    await page.get_by_role("button", name="Retry all failed (1)").click()
    await expect(page.get_by_role("status")).to_have_text(
        "Queued 1 lead again. Reload this page to see their progress."
    )
    rows = await _rows(event_id)
    assert rows[leads[1]] == ("queued", 0)
    await expect(page.get_by_role("button", name="Retry all failed", exact=False)).to_have_count(0)
    await assert_no_horizontal_overflow(page)

    # The preview, the lead detail, and the Company page carry the same banner.
    await page.get_by_role("link", name="Preview Linus").click()
    await expect(page.get_by_role("heading", name="Preview: Linus")).to_be_visible()
    await expect(page.get_by_role("note").filter(has_text=BANNER)).to_be_visible()
    fields = page.locator("section[aria-labelledby='fields-title']")
    await expect(fields.locator("dl").first).to_contain_text("First name")
    await expect(page.get_by_role("table")).to_be_hidden()  # API names wait behind a disclosure
    await page.get_by_text("Technical details").click()
    await expect(page.get_by_role("table")).to_contain_text("firstName")
    await page.screenshot(
        path=str(ARTIFACTS / f"marketo-preview-{width}-{theme}.png"), full_page=True
    )
    await assert_no_horizontal_overflow(page)
    await page.goto(f"{portal}/admin/leads/{leads[2]}")
    await expect(
        page.locator("section[aria-labelledby='marketo-title']").get_by_text(BANNER)
    ).to_be_visible()
    await page.goto(f"{portal}/admin/company")
    connection = page.locator("section[aria-labelledby='marketo-title']")
    await expect(connection.get_by_text(BANNER)).to_be_visible()
    await expect(connection).to_contain_text("conferenceNotes__c")
    await expect(connection).not_to_contain_text("scanme-browser-tests")
    await assert_no_horizontal_overflow(page)
    # Nothing after Check reached the stub.
    assert stub.calls == ["check", "check", "describe_lead_fields"]
    assert not errors
