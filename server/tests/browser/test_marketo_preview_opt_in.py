"""The Marketo lead preview in a real browser (spec MKT-2 amendment, MKT-5): the List upload
opt-in row appears only for a lead whose push would carry it, at desktop and 390 px, in both
appearances, and the page still fits with a long unicode name.

No test reaches Marketo: the preview takes no client, and the stub would refuse to be used.
"""

import pytest
from playwright.async_api import expect

from app.config import settings
from app.core.marketo import connection_fingerprint
from app.worker import sweep_marketo_eligibility
from tests.browser.test_marketo_pages import BANNER, _owner_id
from tests.browser.test_marketo_pages import stub as stub  # noqa: PLC0414
from tests.browser.test_sign_in import ARTIFACTS, assert_no_horizontal_overflow, otp_sign_in
from tests.browser.test_sign_in import browser_page as browser_page  # noqa: PLC0414
from tests.browser.test_sign_in import javascript_enabled as javascript_enabled  # noqa: PLC0414
from tests.browser.test_sign_in import portal as portal  # noqa: PLC0414
from tests.test_marketo_sync import _event, _lead

FIELD = "listUploadOptIn"
LABEL = "List upload opt-in"


@pytest.mark.parametrize(
    "width,theme", [(1280, "light"), (390, "light"), (1280, "dark"), (390, "dark")]
)
async def test_the_preview_shows_the_opt_in_row_only_for_a_consented_lead(
    portal, browser_page, stub, monkeypatch, width, theme
):
    monkeypatch.setattr(settings, "marketo_field_list_upload_opt_in", FIELD)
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
    granted = await _lead(
        event_id, owner, email="zoe.oconnor@example.com", first_name="Zoë",
        last_name="O’Connor-Łukasiewicz-Featherstonehaugh", company="Fictional Ünïcode GmbH",
        consent_basis="consent", consent_method="legacy_toggle", consent_decision="granted",
    )
    plain = await _lead(event_id, owner, email="li.only@example.com", first_name="Lee")
    await sweep_marketo_eligibility({})

    fields = page.locator("section[aria-labelledby='fields-title']")
    await page.goto(f"{portal}/admin/events/{event_id}/marketo/leads/{granted}")
    await expect(page.get_by_role("note").filter(has_text=BANNER)).to_be_visible()
    await expect(fields.locator("dt", has_text=LABEL)).to_have_count(1)
    await expect(fields.locator("dt", has_text=LABEL).locator("xpath=../dd")).to_have_text("Yes")
    await page.screenshot(
        path=str(ARTIFACTS / f"marketo-preview-opt-in-{width}-{theme}.png"), full_page=True
    )
    await assert_no_horizontal_overflow(page)

    await page.goto(f"{portal}/admin/events/{event_id}/marketo/leads/{plain}")
    await expect(fields.locator("dt", has_text="Email")).to_have_count(1)
    await expect(fields.locator("dt", has_text=LABEL)).to_have_count(0)
    await expect(page.get_by_text(FIELD)).to_have_count(0)
    await page.screenshot(
        path=str(ARTIFACTS / f"marketo-preview-no-opt-in-{width}-{theme}.png"), full_page=True
    )
    await assert_no_horizontal_overflow(page)
    assert stub.calls == []  # the preview never used the client
    assert errors == []
