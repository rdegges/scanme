"""The portal's view of a config pause (spec MKT-4 amendment of 2026-10-28): the event's
Marketo page labels the `marketo_config` hold and says what to do, and the cross-event Marketo
sync page counts the row as paused. Page views make no Marketo call."""

from app.worker import sweep_marketo_eligibility
from tests.test_marketo_sync import _lead, _sql, _state
from tests.test_web_marketo import _signed_in
from tests.test_web_marketo import browser as browser  # noqa: PLC0414 — reused fixture
from tests.test_web_marketo import marketo_on as marketo_on  # noqa: PLC0414
from tests.test_web_marketo import stub as stub  # noqa: PLC0414

NOTICE = "Marketo refused this event’s program or member status"


async def test_the_event_and_health_pages_show_a_config_pause(browser, marketo_on, stub):
    owner, event_id = await _signed_in(browser, marketo_on)  # enabled and checked
    lead_id = await _lead(event_id, owner, email="ada@example.com", first_name="Ada")
    await sweep_marketo_eligibility({})
    unpaused = await browser.get(f"/admin/events/{event_id}/marketo")
    assert unpaused.status_code == 200
    assert NOTICE not in unpaused.text
    await _sql("UPDATE event SET marketo_config_failed_at = now() WHERE id = :id", id=event_id)
    await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("held", "marketo_config")
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    assert page.status_code == 200
    assert NOTICE in page.text
    # The row's label and help, and the "Why leads wait" count.
    assert page.text.count("Marketo refused the program or status") == 2
    assert "then run Check: a passing Check sends this lead again." in page.text
    status = await browser.get("/admin/marketo")
    assert status.status_code == 200
    assert "Marketo refused the program or status: 1" in status.text
    assert '<td data-label="Paused">1</td>' in status.text
