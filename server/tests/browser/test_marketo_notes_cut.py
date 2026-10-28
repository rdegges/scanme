""""Notes cut to fit" in a real browser (AI-4178): the Marketo lead preview and the event's
Marketo page label a lead whose push cuts its Conference Notes, and only that lead, at desktop
and 390 px, in both appearances. The cut notes include an unbroken 600-character run and
unicode, so the pages must still fit the viewport with no horizontal scroll.

No test reaches Marketo: the preview takes no client, and the stub records every call.
"""

import pytest
from playwright.async_api import expect

from app.config import settings
from app.core.export import NOTES_TRUNCATED
from app.core.marketo import connection_fingerprint
from app.worker import sweep_marketo_eligibility
from tests.browser.test_marketo_pages import BANNER, _owner_id
from tests.browser.test_marketo_pages import stub as stub  # noqa: PLC0414
from tests.browser.test_sign_in import ARTIFACTS, assert_no_horizontal_overflow, otp_sign_in
from tests.browser.test_sign_in import browser_page as browser_page  # noqa: PLC0414
from tests.browser.test_sign_in import javascript_enabled as javascript_enabled  # noqa: PLC0414
from tests.browser.test_sign_in import portal as portal  # noqa: PLC0414
from tests.test_marketo_sync import _event, _lead

LABEL = "Notes cut to fit"
# The unbroken run comes first so that it survives the cut and reaches the page.
LONG_NOTES = "https://example.com/" + "a" * 600 + (
    " Wants the 会場 roadmap \U0001f680 and a follow-up demo for the platform team." * 40
)


@pytest.mark.parametrize(
    "width,theme", [(1280, "light"), (390, "light"), (1280, "dark"), (390, "dark")]
)
async def test_only_the_lead_whose_notes_are_cut_is_labelled(
    portal, browser_page, stub, monkeypatch, width, theme
):
    monkeypatch.setattr(settings, "marketo_conference_notes_max_bytes", 1000)
    page = browser_page
    await page.set_viewport_size({"width": width, "height": 844 if width < 600 else 800})
    await page.emulate_media(color_scheme=theme)
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    await otp_sign_in(page, portal, "owner@example.com")
    await expect(page.get_by_role("heading", name="Events", exact=True)).to_be_visible()
    owner = await _owner_id()
    event_id = await _event(owner, connection_fingerprint(settings))
    long = await _lead(
        event_id, owner, email="zoe.oconnor@example.com", first_name="Zoë",
        last_name="O’Connor-Łukasiewicz-Featherstonehaugh", notes=LONG_NOTES, hot_flag=True,
    )
    short = await _lead(event_id, owner, email="li.only@example.com", notes="Short note")
    await sweep_marketo_eligibility({})

    fields = page.locator("section[aria-labelledby='fields-title']")
    await page.goto(f"{portal}/admin/events/{event_id}/marketo/leads/{long}")
    await expect(page.get_by_role("note").filter(has_text=BANNER)).to_be_visible()
    await expect(page.get_by_text(LABEL)).to_have_count(1)
    await expect(page.get_by_text("1,000-byte limit")).to_be_visible()
    notes = fields.locator("dt", has_text="Conference Notes").locator("xpath=../dd")
    await expect(notes).to_have_count(1)
    sent = await notes.inner_text()
    assert sent.endswith(f"{NOTES_TRUNCATED}; Hot lead: yes") and len(sent.encode()) <= 1000
    assert "a" * 600 in sent
    await page.screenshot(
        path=str(ARTIFACTS / f"marketo-notes-cut-preview-{width}-{theme}.png"), full_page=True
    )
    await assert_no_horizontal_overflow(page)

    await page.goto(f"{portal}/admin/events/{event_id}/marketo/leads/{short}")
    await expect(fields.locator("dt", has_text="Email")).to_have_count(1)
    await expect(page.get_by_text(LABEL)).to_have_count(0)
    await assert_no_horizontal_overflow(page)

    await page.goto(f"{portal}/admin/events/{event_id}/marketo")
    long_row = page.locator("tr", has_text="zoe.oconnor@example.com")
    short_row = page.locator("tr", has_text="li.only@example.com")
    await expect(long_row.get_by_text(LABEL)).to_be_visible()
    await expect(short_row.get_by_text(LABEL)).to_have_count(0)
    await page.screenshot(
        path=str(ARTIFACTS / f"marketo-notes-cut-event-{width}-{theme}.png"), full_page=True
    )
    await assert_no_horizontal_overflow(page)
    assert stub.calls == []  # no page here used the client
    assert errors == []
