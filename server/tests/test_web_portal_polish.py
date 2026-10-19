"""Display and copy fixes from the portal dry run (AI-4124). Each test pins one finding: what
a marketer reads on the page. No Marketo sync, enrichment, payload, or export logic changes
here, and no test reaches Marketo, Sumble, or Anthropic."""

import re

from app.worker import sweep_marketo_eligibility
from tests.test_marketo_sync import _lead, _sql
from tests.test_web_auth import browser as browser  # noqa: PLC0414 — reused fixture
from tests.test_web_marketo import _signed_in
from tests.test_web_marketo import marketo_on as marketo_on  # noqa: PLC0414 — reused fixture
from tests.test_web_marketo import stub as stub  # noqa: PLC0414 — reused fixture


def _cell(row: str, label: str) -> str:
    found = re.search(rf'<td data-label="{label}"[^>]*>(.*?)</td>', row, re.S)
    assert found is not None, label
    return found.group(1).strip()


def _rows(html: str) -> dict[str, str]:
    """The Marketo table's rows by lead email."""
    tbody = re.search(r"<tbody>(.*?)</tbody>", html, re.S)
    rows = [] if tbody is None else re.findall(r"<tr>.*?</tr>", tbody.group(1), re.S)
    return {re.search(r'class="person-email">([^<]*)<', r).group(1): r for r in rows}


# --- 2. attempts ------------------------------------------------------------------------- #


async def test_a_synced_row_shows_no_attempt_count_and_a_failing_row_does(
    browser, marketo_on, stub
):
    """The worker resets attempts to 0 when a send finishes, so "Attempts 0" on a synced lead
    read as if nothing was tried. The count shows only while a send is still being tried."""
    owner, event_id = await _signed_in(browser, marketo_on)
    synced = await _lead(event_id, owner, email="synced@example.com")
    failed = await _lead(event_id, owner, email="failed@example.com")
    queued = await _lead(event_id, owner, email="queued@example.com")
    await sweep_marketo_eligibility({})
    await _sql(
        "UPDATE marketo_sync SET state = 'synced', phase = 'complete', attempts = 0, "
        "upsert_outcome = 'created', membership_outcome = 'applied', last_attempt_at = now() "
        "WHERE lead_id = :id",
        id=synced,
    )
    for lead_id, state, attempts in ((failed, "failed", 5), (queued, "queued", 2)):
        await _sql(
            "UPDATE marketo_sync SET state = :s, attempts = :n WHERE lead_id = :id",
            s=state, n=attempts, id=lead_id,
        )
    rows = _rows((await browser.get(f"/admin/events/{event_id}/marketo")).text)
    assert _cell(rows["synced@example.com"], "Attempts") == "—"
    assert _cell(rows["failed@example.com"], "Attempts") == "5"
    assert _cell(rows["queued@example.com"], "Attempts") == "2"
