"""Display and copy fixes from the portal dry run (AI-4124). Each test pins one finding: what
a marketer reads on the page. No Marketo sync, enrichment, payload, or export logic changes
here, and no test reaches Marketo, Sumble, or Anthropic."""

import re
from datetime import UTC, datetime

from app.worker import sweep_marketo_eligibility
from tests.test_marketo_sync import PROGRAM, STATUS, _lead, _sql
from tests.test_web_auth import ORIGIN, csrf
from tests.test_web_auth import browser as browser  # noqa: PLC0414 — reused fixture
from tests.test_web_marketo import _post, _revision, _save, _signed_in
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


# --- 3. plain marketer words ----------------------------------------------------------- #

JARGON = (
    "code 1006",
    "deployment’s credentials",
    "sync worker",
    "smart list",
    "mailable",
    "after Upserted",
    "upsert",
    "membership applied",
    "Rendered now",
    "payload",
)


async def test_the_marketo_pages_and_the_lead_card_use_plain_words(browser, marketo_on, stub):
    """The dry run found engineer words on the Marketo page, its preview, and the lead's
    Marketo card. API names and the request type stay behind Technical details."""
    owner, event_id = await _signed_in(browser, marketo_on)
    lead_id = await _lead(event_id, owner, email="plain@example.com")
    failing = await _lead(event_id, owner, email="failing@example.com")
    await sweep_marketo_eligibility({})
    await _sql(
        "UPDATE marketo_sync SET state = 'synced', phase = 'complete', "
        "upsert_outcome = 'created', membership_outcome = 'applied', last_attempt_at = now() "
        "WHERE lead_id = :id",
        id=lead_id,
    )
    await _sql(
        "UPDATE marketo_sync SET state = 'failed', attempts = 5, phase = 'upserted', "
        "upsert_outcome = 'updated', membership_outcome = 'failed', membership_code = 1013, "
        "last_error = 'Marketo 1013: unrecognized Marketo error' WHERE lead_id = :id",
        id=failing,
    )
    page = (await browser.get(f"/admin/events/{event_id}/marketo")).text
    preview = (await browser.get(f"/admin/events/{event_id}/marketo/leads/{lead_id}")).text
    plain_preview = preview.split("<summary>Technical details</summary>")[0]
    card = (await browser.get(f"/admin/leads/{lead_id}")).text
    card = card.split('id="marketo-title"', 1)[1].split("</section>", 1)[0]
    for words in JARGON:
        for name, text in (("page", page), ("preview", plain_preview), ("card", card)):
            assert words.lower() not in text.lower(), (name, words)
    rows = _rows(page)
    assert _cell(rows["plain@example.com"], "Outcome") == "Added to Marketo and to the program"
    assert _cell(rows["failing@example.com"], "Outcome").startswith(
        "Updated in Marketo, program status not set (Marketo 1013)"
    )
    assert (
        "Retry sends a failed lead again. If Marketo already has the person but not the "
        "program status, Retry only sets the status."
    ) in page
    assert "Check asks Marketo whether scanme can reach this program and its member" in page
    assert "See what scanme sends to Marketo" in card
    # The request type and the Marketo id are still there for whoever needs them.
    technical = preview.split("<summary>Technical details</summary>")[1]
    assert "<dt>Marketo request</dt>" in technical and "createOrUpdate" in technical
    assert "does not store it." in technical


# --- 5. one time format ------------------------------------------------------------------ #

MACHINE_TIME = re.compile(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}")


async def test_portal_times_use_the_human_format_with_the_zone_once_per_table(
    browser, marketo_on, stub
):
    """The leads list, the Check result, the Marketo table, and the lead's Marketo card said
    "2026-10-18 23:43 (America/Los_Angeles)"; every other page said "Oct 18, 2026, 11:41 PM
    Los Angeles time (PDT)". Prose uses the full form; a table cell the short one, with the
    zone in the column header."""
    owner, event_id = await _signed_in(browser, marketo_on)
    await _sql("UPDATE event SET timezone = 'America/Los_Angeles' WHERE id = :id", id=event_id)
    lead_id = await _lead(event_id, owner, email="times@example.com")
    await sweep_marketo_eligibility({})
    attempt = datetime(2026, 5, 4, 17, 30, tzinfo=UTC)
    await _sql(
        "UPDATE marketo_sync SET state = 'synced', phase = 'complete', last_attempt_at = :t, "
        "updated_at = :t WHERE lead_id = :id",
        t=attempt, id=lead_id,
    )
    marketo = (await browser.get(f"/admin/events/{event_id}/marketo")).text
    leads = (await browser.get(f"/admin/events/{event_id}/leads")).text
    lead = (await browser.get(f"/admin/leads/{lead_id}")).text
    for name, text in (("marketo", marketo), ("leads", leads), ("lead", lead)):
        assert not MACHINE_TIME.search(text), name
        assert "(America/Los_Angeles)" not in text, name
    human = r"[A-Z][a-z]{2} \d{1,2}, \d{4}, \d{1,2}:\d{2} [AP]M Los Angeles time \(P[DS]T\)"
    assert re.search(rf"Check passed at {human} for this connection", marketo)
    assert '<th scope="col">Last attempt (Los Angeles time)</th>' in marketo
    assert re.fullmatch(
        r"May 4(, 2026)?, 10:30 AM", _cell(_rows(marketo)["times@example.com"], "Last attempt")
    )
    assert re.search(rf"as of {human}", leads)
    assert '<th scope="col">Captured (Los Angeles time)</th>' in leads
    assert re.search(r">May 4(, 2026)?, 10:00 AM<", leads)  # captured 17:00 UTC
    assert "<dt>Last attempt</dt><dd>May 4, 2026, 10:30 AM Los Angeles time (PDT)</dd>" in lead
    assert "<dt>State since</dt><dd>May 4, 2026, 10:30 AM Los Angeles time (PDT)</dd>" in lead


# --- 6. help that fits the state -------------------------------------------------------- #

SAVE_FIRST = "Save the program id and the member status above first."
RETRY_NOTE = "Retry sends a failed lead again."


async def test_check_and_retry_help_show_only_when_they_apply(browser, marketo_on, stub):
    """After a passed Check the page still said to save first, said "Check passed." and then
    "Check passed at …", and explained Retry with no failed lead and no Retry button."""
    owner, event_id = await _signed_in(browser, marketo_on, enabled=False)
    path = f"/admin/events/{event_id}/marketo"
    unchecked = (await browser.get(path)).text
    assert SAVE_FIRST in unchecked and "Not checked yet." in unchecked

    await _sql(
        "UPDATE event SET marketo_program_id = :p, marketo_member_status = :s WHERE id = :id",
        p=PROGRAM, s=STATUS, id=event_id,
    )
    form = await browser.get(path)
    checked = await _post(browser, f"{path}/check", form, expected_revision=_revision(form))
    assert checked.status_code == 303, checked.text
    page = (await browser.get(checked.headers["location"])).text
    assert SAVE_FIRST not in page
    statuses = re.findall(r'<p class="status" role="status">(.*?)</p>', page, re.S)
    assert len(statuses) == 1 and statuses[0].startswith("Check passed at "), statuses
    assert page.count("Check passed") == 1
    assert RETRY_NOTE not in page  # no lead has failed, so there is no Retry button

    await _sql("UPDATE event SET marketo_enabled = true WHERE id = :id", id=event_id)
    lead_id = await _lead(event_id, owner, email="retry@example.com")
    await sweep_marketo_eligibility({})
    await _sql("UPDATE marketo_sync SET state = 'failed' WHERE lead_id = :id", id=lead_id)
    page = (await browser.get(path)).text
    assert RETRY_NOTE in page and "Retry all failed (1)" in page


async def test_the_preview_title_fits_a_lead_already_in_marketo(browser, marketo_on, stub):
    owner, event_id = await _signed_in(browser, marketo_on)
    lead_id = await _lead(event_id, owner, email="synced.preview@example.com")
    await sweep_marketo_eligibility({})
    await _sql(
        "UPDATE marketo_sync SET state = 'synced', phase = 'complete' WHERE lead_id = :id",
        id=lead_id,
    )
    page = (await browser.get(f"/admin/events/{event_id}/marketo/leads/{lead_id}")).text
    assert "What scanme sends to Marketo for this lead" in page
    assert "What a push would send" not in page


# --- 8. units ---------------------------------------------------------------------------- #


async def test_the_preview_says_1_byte_and_2_bytes(browser, marketo_on, stub):
    owner, event_id = await _signed_in(browser, marketo_on)
    lead_id = await _lead(event_id, owner, email="units@example.com", country="X", company="Co")
    await sweep_marketo_eligibility({})
    page = (await browser.get(f"/admin/events/{event_id}/marketo/leads/{lead_id}")).text
    technical = page.split("<summary>Technical details</summary>")[1]
    assert re.search(r"<code>country</code>.*?>1 byte</td>", technical, re.S)
    assert re.search(r"<code>company</code>.*?>2 bytes</td>", technical, re.S)
    assert not re.search(r"\b1 bytes", page)


# --- 9. short flags in the address bar -------------------------------------------------- #


async def test_save_and_check_land_on_short_flags_with_true_messages(browser, marketo_on, stub):
    """The address bar showed `?checked=2026-10-19T06:43:34.407167Z#check` and `?saved=2`.
    Both are short flags now; the page still says what happened, and "Check passed" shows
    only while a Check for the current settings stands."""
    _, event_id = await _signed_in(browser, marketo_on, enabled=False)
    path = f"/admin/events/{event_id}/marketo"
    page = await browser.get(path)
    saved = await _save(browser, event_id, page, program_id=str(PROGRAM), member_status=STATUS)
    assert saved.status_code == 303, saved.text
    assert saved.headers["location"] == f"{path}?saved=1"
    page = await browser.get(saved.headers["location"])
    assert '<p class="status" role="status">Marketo settings saved.</p>' in page.text

    checked = await _post(browser, f"{path}/check", page, expected_revision=_revision(page))
    assert checked.headers["location"] == f"{path}?checked=1#check"
    page = await browser.get(checked.headers["location"])
    assert '<p class="status" role="status">Check passed at ' in page.text

    # A new program clears the Check: the same link can no longer claim that it passed.
    await _save(browser, event_id, page, program_id=str(PROGRAM + 1), member_status=STATUS)
    stale = (await browser.get(f"{path}?checked=1")).text
    assert "Check passed" not in stale and "Not checked yet." in stale


# --- 10. favicon and the lead page's tab title ------------------------------------------ #


async def test_every_page_names_a_favicon_and_the_lead_tab_names_the_lead(
    browser, marketo_on, stub
):
    icon = await browser.get("/admin/static/favicon.svg")
    assert icon.status_code == 200
    assert icon.headers["content-type"].startswith("image/svg+xml")
    assert icon.text.startswith("<svg ") and "<script" not in icon.text
    link = '<link rel="icon" href="/admin/static/favicon.svg" type="image/svg+xml">'
    assert link in (await browser.get("/admin/auth/sign-in")).text  # signed out, too
    owner, event_id = await _signed_in(browser, marketo_on)
    lead_id = await _lead(event_id, owner, email="tab@example.com")
    page = (await browser.get(f"/admin/leads/{lead_id}")).text
    assert link in page
    assert "<title>Pat Lane · scanme</title>" in page


# --- 11. search help a marketer can use ------------------------------------------------- #


async def test_the_search_help_says_what_search_matches(browser, marketo_on, stub):
    owner, event_id = await _signed_in(browser, marketo_on)
    await _lead(event_id, owner, email="pat@fictional.example", company="Acme Widgets")
    path = f"/admin/events/{event_id}/leads"
    page = await browser.get(path)
    assert "never part of the page address" not in page.text
    assert "Type part of a first name, last name, email, or company." in page.text
    # And it is true: part of a company, in another case, finds the lead.
    found = await browser.post(
        f"{path}/search", headers={"Origin": ORIGIN}, data={"csrf_token": csrf(page), "q": "aCME"}
    )
    assert found.status_code == 303
    assert "1 of 1 matching lead" in (await browser.get(found.headers["location"])).text
