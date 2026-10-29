"""The event's Marketo leads table shows a kept lead's outcome (spec MKT-4 amendment): "Kept
at <hot status> in Marketo". The status name is Marketo's text, so the page escapes it. No
test reaches Marketo."""

from app.worker import sweep_marketo_eligibility
from tests.test_marketo_sync import _lead, _sql
from tests.test_web_auth import browser as browser  # noqa: PLC0414 — reused fixture
from tests.test_web_marketo import _signed_in
from tests.test_web_marketo import marketo_on as marketo_on  # noqa: PLC0414 — reused fixture
from tests.test_web_marketo import stub as stub  # noqa: PLC0414 — reused fixture
from tests.test_web_portal_polish import _cell, _rows


async def _kept(event_id, owner, email, status):
    lead_id = await _lead(event_id, owner, email=email)
    await sweep_marketo_eligibility({})
    await _sql(
        "UPDATE marketo_sync SET state = 'synced', phase = 'complete', upsert_outcome = "
        "'updated', membership_outcome = 'kept', sent_program_id = 1001, "
        "sent_member_status = :s, kept_member_status = :s, last_attempt_at = now() "
        "WHERE lead_id = :id",
        id=lead_id, s=status,
    )
    return lead_id


async def test_the_leads_table_says_kept_at_the_hot_status(browser, marketo_on, stub):
    owner, event_id = await _signed_in(browser, marketo_on)
    await _kept(event_id, owner, "kept@example.com", "Visited Booth - Hot Lead")
    rows = _rows((await browser.get(f"/admin/events/{event_id}/marketo")).text)
    assert _cell(rows["kept@example.com"], "Outcome") == (
        "Kept at Visited Booth - Hot Lead in Marketo"
    )


async def test_the_kept_status_name_is_escaped(browser, marketo_on, stub):
    owner, event_id = await _signed_in(browser, marketo_on)
    await _kept(event_id, owner, "markup@example.com", '<b>Hot & "Co"</b>')
    page = (await browser.get(f"/admin/events/{event_id}/marketo")).text
    assert "<b>Hot" not in page
    cell = _cell(_rows(page)["markup@example.com"], "Outcome")
    assert cell.startswith("Kept at &lt;b&gt;Hot &amp; "), cell
