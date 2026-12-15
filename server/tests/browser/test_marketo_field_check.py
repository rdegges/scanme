"""Check validates the field mapping (T-OPT, P14) in a real browser: a Check that Marketo's
Describe refuses names the field, a passing one warns when the Conference Notes field is shorter
than the byte cap, and the Company page shows the field result of the last Check, at desktop and
375 px, in both appearances.

No test reaches Marketo: the portal gets one `StubMarketoClient`, whose lead fields the test sets.
"""

import re

import pytest
from playwright.async_api import expect

from app.config import settings
from app.core.marketo import FieldInfo, connection_fingerprint
from tests.browser.test_marketo_pages import _owner_id
from tests.browser.test_marketo_pages import stub as stub  # noqa: PLC0414
from tests.browser.test_sign_in import ARTIFACTS, assert_no_horizontal_overflow, otp_sign_in
from tests.browser.test_sign_in import browser_page as browser_page  # noqa: PLC0414
from tests.browser.test_sign_in import javascript_enabled as javascript_enabled  # noqa: PLC0414
from tests.browser.test_sign_in import portal as portal  # noqa: PLC0414
from tests.test_marketo_sync import PROGRAM, STATUS, _event, _sql

# A long API name: the alert and the Company page must still fit 375 px.
OPT_IN = "List_Upload_Opt_In_For_Conference_Leads_And_Booth_Visitors__c"


@pytest.mark.parametrize(
    "width,theme", [(1280, "light"), (375, "light"), (1280, "dark"), (375, "dark")]
)
async def test_check_names_a_refused_field_and_warns_about_a_short_notes_field(
    portal, browser_page, stub, monkeypatch, width, theme
):
    monkeypatch.setattr(settings, "marketo_field_list_upload_opt_in", OPT_IN)
    stub.lead_fields["conferenceNotes__c"] = FieldInfo("string", 255, True)
    page = browser_page
    await page.set_viewport_size({"width": width, "height": 900})
    await page.emulate_media(color_scheme=theme)
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    await otp_sign_in(page, portal, "owner@example.com")
    await expect(page.get_by_role("heading", name="Events", exact=True)).to_be_visible()
    event_id = await _event(await _owner_id(), connection_fingerprint(settings), enabled=False)
    await _sql(
        "UPDATE event SET marketo_program_id = :p, marketo_member_status = :s WHERE id = :id",
        p=PROGRAM, s=STATUS, id=event_id,
    )

    await page.goto(f"{portal}/admin/company")
    fields = page.locator("dt", has_text="Lead fields").locator("xpath=../dd")
    await expect(fields).to_have_text(
        "Not checked with these field names yet. Run Check on an event’s Marketo page."
    )

    # Marketo has no such field: the Check names it, and stores nothing.
    await page.goto(f"{portal}/admin/events/{event_id}/marketo")
    await page.get_by_role("button", name="Run Check").click()
    await expect(page.get_by_role("alert")).to_have_text(
        f"Check failed: Marketo has no lead field {OPT_IN}. scanme writes this field. Correct "
        "the field in Marketo, or its API name in the server settings."
    )
    await expect(page.get_by_text("Not checked yet.")).to_be_visible()
    await page.screenshot(
        path=str(ARTIFACTS / f"marketo-field-refused-{width}-{theme}.png"), full_page=True
    )
    await assert_no_horizontal_overflow(page)

    # With the field in Marketo, the Check passes and warns that the notes field is shorter.
    stub.lead_fields[OPT_IN] = FieldInfo("string", 255, True)
    await page.get_by_role("button", name="Run Check").click()
    await expect(page.get_by_role("status")).to_have_text(
        re.compile(r"^Check passed at .+ for this connection, program, and status\.$")
    )
    await expect(page.locator("#check").get_by_role("note")).to_have_text(
        "Marketo’s Conference Notes field conferenceNotes__c holds at most 255 characters. "
        "scanme sends up to 30,000 bytes of notes, so a long note may not fit. To make every "
        "note fit, an operator sets MARKETO_CONFERENCE_NOTES_MAX_BYTES to 255 or less."
    )
    await page.screenshot(
        path=str(ARTIFACTS / f"marketo-field-notes-warning-{width}-{theme}.png"), full_page=True
    )
    await assert_no_horizontal_overflow(page)

    # A reload of the plain page keeps the Check and drops the one-time warning.
    await page.goto(f"{portal}/admin/events/{event_id}/marketo")
    await expect(page.get_by_text("Check passed at", exact=False)).to_be_visible()
    await expect(page.locator("#check").get_by_role("note")).to_have_count(0)

    await page.goto(f"{portal}/admin/company")
    await expect(fields).to_have_text(
        re.compile(
            r"^Passed at .+, the latest passing Check that still applies to these settings\. "
            r"Then each field that scanme writes was in Marketo, was writable, and took text\. "
            r"A failed Check shows only on its event’s Marketo page\.$"
        )
    )
    await expect(page.locator("section[aria-labelledby='marketo-title']")).to_contain_text(OPT_IN)
    await page.screenshot(
        path=str(ARTIFACTS / f"marketo-field-company-{width}-{theme}.png"), full_page=True
    )
    await assert_no_horizontal_overflow(page)
    assert stub.calls == ["check", "describe_lead_fields"] * 2
    assert errors == []
