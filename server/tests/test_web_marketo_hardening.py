"""Acceptance-gate tester checks for the portal's Marketo surfaces (spec MKT-5, PR 10): hostile
query strings and forms, the 100-row cap and its order, escaping and byte sizes in the table and
the preview, cross-event isolation of Retry and the preview, the label tables against the
schema's states and holds, the Company page's refusal paths, and a fixed query count for the
`/v1` list and the event page as the number of sync rows grows.

No test reaches Marketo: Check uses the shared stub from test_web_marketo, and every other
surface makes no client call.
"""

import re
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event as sa_event

from app.config import settings
from app.core import marketo_sync
from app.database import engine
from app.web import app as web_app
from app.worker import sweep_marketo_eligibility
from tests.helpers import auth, otp_login
from tests.test_marketo_sync import _event, _lead, _row, _sql
from tests.test_web_auth import ORIGIN, csrf, web_login
from tests.test_web_auth import browser as browser  # noqa: PLC0414 — reused fixture
from tests.test_web_company import _save as _company_save
from tests.test_web_marketo import (
    BANNER,
    _get,
    _owner_id,
    _post,
    _revision,
    _save,
    _signed_in,
)
from tests.test_web_marketo import marketo_on as marketo_on  # noqa: PLC0414 — reused fixture
from tests.test_web_marketo import stub as stub  # noqa: PLC0414 — reused fixture


class _Statements:
    """Counts the SQL statements the engine runs inside the block."""

    def __init__(self):
        self.seen: list[str] = []

    def _count(self, conn, cursor, statement, *args):
        self.seen.append(statement)

    def __enter__(self):
        sa_event.listen(engine.sync_engine, "before_cursor_execute", self._count)
        return self

    def __exit__(self, *exc):
        sa_event.remove(engine.sync_engine, "before_cursor_execute", self._count)


def _body_rows(html: str) -> list[str]:
    tbody = re.search(r"<tbody>(.*?)</tbody>", html, re.S)
    return [] if tbody is None else re.findall(r"<tr>.*?</tr>", tbody.group(1), re.S)


# --- hostile query strings and forms --------------------------------------------------------- #


@pytest.mark.parametrize("value", ["²", "³", "①"])
async def test_a_retried_flash_with_a_non_ascii_digit_is_not_a_server_error(
    browser, marketo_on, stub, value
):
    """`str.isdigit()` accepts superscripts and circled digits that `int()` refuses. A link a
    user can be sent must never be a 500."""
    _, event_id = await _signed_in(browser, marketo_on)
    try:
        r = await browser.get(f"/admin/events/{event_id}/marketo", params={"retried": value})
    except ValueError as exc:  # the ASGI transport re-raises the app's unhandled error
        pytest.fail(f"?retried={value} raised {exc!r} (an unhandled 500)")
    assert r.status_code < 500


async def test_a_retried_flash_with_a_huge_number_shows_no_flash(browser, marketo_on, stub):
    _, event_id = await _signed_in(browser, marketo_on)
    r = await browser.get(f"/admin/events/{event_id}/marketo", params={"retried": "9" * 5000})
    assert r.status_code == 200
    assert not re.search(r"Queued \d+ leads? again", r.text)


async def test_forged_saved_and_checked_flashes_show_nothing(browser, marketo_on, stub):
    _, event_id = await _signed_in(browser, marketo_on)  # enabled and checked
    event = await _get(event_id)
    path = f"/admin/events/{event_id}/marketo"
    for params in (
        {"saved": str(event.configuration_revision + 1)},
        {"saved": "abc"},
        {"checked": "2020-01-01T00:00:00+00:00"},
    ):
        r = await browser.get(path, params=params)
        assert r.status_code == 200, params
        assert 'role="status"' not in r.text, params


@pytest.mark.parametrize("revision", ["", "abc", "1.5"])
async def test_a_non_integer_revision_is_refused_and_nothing_is_called(
    browser, marketo_on, stub, revision
):
    _, event_id = await _signed_in(browser, marketo_on, enabled=False)
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    r = await _post(
        browser, f"/admin/events/{event_id}/marketo/check", page, expected_revision=revision
    )
    assert r.status_code == 400
    r = await _post(
        browser, f"/admin/events/{event_id}/marketo", page,
        expected_revision=revision, program_id="1001", member_status="Visited Booth",
    )
    assert r.status_code == 400
    assert stub.calls == [] and stub.closes == 0
    assert (await _get(event_id)).marketo_program_id is None


async def test_marketo_forms_with_a_forged_token_or_another_origin_change_nothing(
    browser, marketo_on, stub
):
    owner, event_id = await _signed_in(browser, marketo_on)
    lead_id = await _lead(event_id, owner)
    await sweep_marketo_eligibility({})
    await _sql("UPDATE marketo_sync SET state = 'failed', attempts = 5 WHERE lead_id = :id",
               id=lead_id)
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    revision = _revision(page)
    forms = (
        ("/marketo/check", {"expected_revision": revision}),
        ("/marketo", {"expected_revision": revision, "program_id": "77", "member_status": "x"}),
        ("/marketo/retry", {}),
    )
    for path, data in forms:
        url = f"/admin/events/{event_id}{path}"
        forged = await browser.post(
            url, headers={"Origin": ORIGIN}, data={"csrf_token": "forged", **data}
        )
        cross = await browser.post(
            url, headers={"Origin": "https://evil.example"}, data={"csrf_token": csrf(page), **data}
        )
        assert forged.status_code == 403 and cross.status_code == 403, path
    assert stub.calls == [] and stub.closes == 0
    event = await _get(event_id)
    assert event.marketo_program_id != 77 and event.marketo_enabled is True
    row = await _row(lead_id)
    assert (row.state, row.attempts) == ("failed", 5)


async def test_an_out_of_range_program_id_is_a_sentence_not_a_server_error(
    browser, marketo_on, stub
):
    _, event_id = await _signed_in(browser, marketo_on, enabled=False)
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    for program_id in ("0", "2147483648", "99999999999999999999", "١٢٣", "-5"):
        r = await _save(browser, event_id, page, program_id=program_id, member_status="S")
        assert r.status_code == 422, program_id
        assert "Enter the Marketo program id as a positive whole number." in r.text
    assert (await _get(event_id)).marketo_program_id is None
    # Past Python's int-string limit, the digits still go to core as text and get its sentence.
    r = await _save(browser, event_id, page, program_id="9" * 5000, member_status="S")
    assert r.status_code == 422
    assert "Enter the Marketo program id as a positive whole number." in r.text
    # Surrounding whitespace is not a different id.
    r = await _save(browser, event_id, page, program_id="  2147483647 ", member_status="S")
    assert r.status_code == 303, r.text
    assert (await _get(event_id)).marketo_program_id == 2147483647


async def test_with_marketo_off_the_program_and_status_can_still_be_saved(browser):
    """The page says so when the deployment has Marketo disabled."""
    assert settings.marketo_provider == "disabled"
    await web_login(browser, "owner@example.com")
    event_id = await _event(await _owner_id(), "unused", enabled=False)
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    assert "You can still save the program and the status." in page.text
    r = await _save(browser, event_id, page, program_id="1001", member_status="Visited Booth")
    assert r.status_code == 303, r.text
    event = await _get(event_id)
    assert (event.marketo_program_id, event.marketo_member_status) == (1001, "Visited Booth")
    page = await browser.get(r.headers["location"])
    assert "Marketo settings saved." in page.text
    assert 'disabled>Run Check' in page.text.replace("\n", "")


# --- the per-lead table ---------------------------------------------------------------------- #


async def test_the_table_shows_one_hundred_rows_failures_then_holds_first(
    browser, marketo_on, stub
):
    owner, event_id = await _signed_in(browser, marketo_on)
    ids = [
        await _lead(event_id, owner, email=f"bulk{n:03d}@example.com", first_name=f"Bulk{n:03d}")
        for n in range(103)
    ]
    await sweep_marketo_eligibility({})
    old = datetime.now(UTC) - timedelta(days=30)
    # The urgent rows are the oldest, so only the attention order can lift them to the top.
    for lead_id, state, hold in (
        (ids[101], "failed", None), (ids[102], "failed", None), (ids[100], "held", "review"),
    ):
        await _sql(
            "UPDATE marketo_sync SET state = :s, hold_reason = :h, updated_at = :t "
            "WHERE lead_id = :id",
            s=state, h=hold, t=old, id=lead_id,
        )
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    rows = _body_rows(page.text)
    assert len(rows) == marketo_sync.ROWS_SHOWN == 100
    assert "Showing 100 of 103 leads, the ones that need attention first." in page.text
    assert {"Bulk101", "Bulk102"} == {
        re.search(r"Bulk\d{3}", row).group(0) for row in rows[:2]
    }
    assert all(">Failed<" in row for row in rows[:2])
    assert "Bulk100" in rows[2] and "Needs review" in rows[2]

    failed = await browser.get(f"/admin/events/{event_id}/marketo", params={"state": "failed"})
    assert len(_body_rows(failed.text)) == 2 and "Showing" not in failed.text
    synced = await browser.get(f"/admin/events/{event_id}/marketo", params={"state": "synced"})
    assert _body_rows(synced.text) == [] and "No lead is in this state." in synced.text


async def test_attendee_text_and_marketo_errors_are_escaped(browser, marketo_on, stub):
    owner, event_id = await _signed_in(browser, marketo_on)
    hostile = '<script>alert("x")</script>'
    lead_id = await _lead(
        event_id, owner, email="hostile@example.com", first_name=hostile,
        company='<img src=x onerror="alert(1)">',
    )
    await sweep_marketo_eligibility({})
    await _sql(
        "UPDATE marketo_sync SET state = 'failed', last_error = :e WHERE lead_id = :id",
        e="<b>bold</b> error", id=lead_id,
    )
    for path in (
        f"/admin/events/{event_id}/marketo",
        f"/admin/events/{event_id}/marketo/leads/{lead_id}",
    ):
        page = await browser.get(path)
        assert page.status_code == 200, path
        assert "<script>alert" not in page.text and "<img src=x" not in page.text, path
        assert "&lt;script&gt;" in page.text, path
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    assert "<b>bold</b>" not in page.text and "&lt;b&gt;bold&lt;/b&gt; error" in page.text


async def test_the_preview_reports_sizes_in_utf8_bytes(browser, marketo_on, stub):
    owner, event_id = await _signed_in(browser, marketo_on)
    company = "Ünïcødé 株式会社 🚀"
    lead_id = await _lead(
        event_id, owner, email="zoë@example.com", first_name="Zoë", company=company
    )
    page = await browser.get(f"/admin/events/{event_id}/marketo/leads/{lead_id}")
    assert page.status_code == 200
    row = re.search(r"<tr><td data-label=\"Marketo field\"><code>company</code>.*?</tr>",
                    page.text, re.S)
    assert row is not None
    assert company in row.group(0)
    assert f"{len(company.encode())} bytes" in row.group(0)
    assert len(company.encode()) != len(company)  # the case is meaningful
    assert "Not in Marketo sync" in page.text  # the lead has no row yet


async def test_retry_and_preview_never_reach_another_events_leads(browser, marketo_on, stub):
    owner, event_id = await _signed_in(browser, marketo_on)
    other_event = await _event(owner, marketo_on)
    other_lead = await _lead(other_event, owner, email="elsewhere@example.com")
    await sweep_marketo_eligibility({})
    await _sql("UPDATE marketo_sync SET state = 'failed', attempts = 5 WHERE lead_id = :id",
               id=other_lead)
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    r = await _post(
        browser, f"/admin/events/{event_id}/marketo/retry", page, lead_id=str(other_lead)
    )
    assert r.status_code == 303 and r.headers["location"].endswith("?retried=0#leads")
    r = await _post(browser, f"/admin/events/{event_id}/marketo/retry", page)
    assert r.headers["location"].endswith("?retried=0#leads")
    row = await _row(other_lead)
    assert (row.state, row.attempts) == ("failed", 5)
    missing = uuid.uuid4()
    assert (
        await browser.get(f"/admin/events/{event_id}/marketo/leads/{missing}")
    ).status_code == 404
    assert (
        await browser.get(f"/admin/events/{missing}/marketo/leads/{other_lead}")
    ).status_code == 404
    r = await _post(browser, f"/admin/events/{missing}/marketo/retry", page)
    assert r.status_code == 404


def test_every_state_and_hold_reason_has_a_label():
    """A state or hold the schema allows but the page cannot name would show a raw code."""
    assert set(web_app._MARKETO_STATES) == set(marketo_sync.STATES)
    assert set(web_app._HOLD_LABELS) == set(marketo_sync.HOLD_REASONS)
    assert set(web_app._HOLD_HELP) <= set(marketo_sync.HOLD_REASONS)


# --- the lead detail ------------------------------------------------------------------------- #


async def test_lead_detail_follows_the_row_and_the_events_push(browser, marketo_on):
    owner, event_id = await _signed_in(browser, marketo_on)
    lead_id = await _lead(event_id, owner)
    page = await browser.get(f"/admin/leads/{lead_id}")
    # Enabled, no row yet.
    assert 'id="marketo-title"' in page.text and "Not in Marketo sync yet." in page.text
    await sweep_marketo_eligibility({})
    await _sql(
        "UPDATE marketo_sync SET state = 'held', hold_reason = 'marketo_suppressed', "
        "last_attempt_at = now() WHERE lead_id = :id",
        id=lead_id,
    )
    assert "unsubscribed or suspended as of" in (await browser.get(f"/admin/leads/{lead_id}")).text
    # Off for the event: the row is still shown, the stale suppression warning is not, as in /v1.
    await _sql("UPDATE event SET marketo_enabled = false WHERE id = :id", id=event_id)
    page = await browser.get(f"/admin/leads/{lead_id}")
    assert 'id="marketo-title"' in page.text and BANNER in page.text
    assert "Unsubscribed or suspended in Marketo" in page.text  # the hold label
    assert "unsubscribed or suspended as of" not in page.text  # the warning


# --- the Company page refusal paths ---------------------------------------------------------- #


async def test_company_refusals_still_render_the_marketo_section(browser, client, marketo_on):
    await web_login(browser, "owner@example.com")
    page = await browser.get("/admin/company")
    r = await _company_save(browser, page, 0, privacy_policy_url="http://plain.example.com")
    assert r.status_code == 422
    assert 'id="marketo-title"' in r.text and BANNER in r.text
    owner = auth((await otp_login(client, "owner@example.com"))["access_token"])
    patched = await client.patch(
        "/v1/company", json={"expected_revision": 0, "display_name": "Colleague Co"},
        headers=owner,
    )
    assert patched.status_code == 200
    r = await _company_save(browser, page, 0, display_name="My Entry Co")
    assert r.status_code == 409
    assert 'id="marketo-title"' in r.text and "conferenceNotes__c" in r.text


# --- scaling: a fixed number of statements --------------------------------------------------- #


async def test_the_v1_list_costs_the_same_statements_for_one_or_many_sync_rows(
    client, marketo_on
):
    headers = auth((await otp_login(client, "owner@example.com"))["access_token"])
    owner = await _owner_id()
    event_id = await _event(owner, marketo_on)
    await _lead(event_id, owner, email="first@example.com")
    await sweep_marketo_eligibility({})

    async def statements() -> tuple[int, list]:
        with _Statements() as s:
            r = await client.get(f"/v1/events/{event_id}/leads", headers=headers)
        assert r.status_code == 200, r.text
        return len(s.seen), r.json()["leads"]

    few, _ = await statements()
    for n in range(12):
        await _lead(event_id, owner, email=f"many{n}@example.com")
    await sweep_marketo_eligibility({})
    await _sql(
        "UPDATE marketo_sync SET state = 'held', hold_reason = 'marketo_suppressed', "
        "last_attempt_at = now() WHERE event_id = :id",
        id=event_id,
    )
    many, leads = await statements()
    assert len(leads) == 13
    assert all([w["code"] for w in lead["warnings"]] == ["marketo_suppressed"] for lead in leads)
    assert many == few


async def test_the_event_page_costs_the_same_statements_for_one_or_many_rows(
    browser, marketo_on, stub
):
    owner, event_id = await _signed_in(browser, marketo_on)
    await _lead(event_id, owner, email="first@example.com")
    await sweep_marketo_eligibility({})

    async def statements() -> int:
        with _Statements() as s:
            r = await browser.get(f"/admin/events/{event_id}/marketo")
        assert r.status_code == 200
        return len(s.seen)

    few = await statements()
    for n in range(15):
        await _lead(event_id, owner, email=f"row{n}@example.com")
    await sweep_marketo_eligibility({})
    await _sql("UPDATE marketo_sync SET state = 'failed' WHERE event_id = :id", id=event_id)
    assert await statements() == few


# --- remaining branches of the changed handlers ---------------------------------------------- #


async def test_a_dry_run_row_says_so_and_blank_settings_clear_the_program(
    browser, marketo_on, stub
):
    owner, event_id = await _signed_in(browser, marketo_on, dry_run=True)
    lead_id = await _lead(event_id, owner)
    await sweep_marketo_eligibility({})
    await _sql(
        "UPDATE marketo_sync SET state = 'dry_run', phase = 'complete', sent_mode = 'dry_run' "
        "WHERE lead_id = :id",
        id=lead_id,
    )
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    [row] = _body_rows(page.text)
    assert "Dry run recorded" in row and "Dry run, nothing sent" in row
    assert "Push: <strong>On, as a dry run</strong>" in page.text
    # Both fields blank: the program and the status are cleared, the push goes off.
    r = await _save(browser, event_id, page, program_id="  ", member_status="")
    assert r.status_code == 303, r.text
    event = await _get(event_id)
    assert (event.marketo_program_id, event.marketo_member_status) == (None, None)
    assert (event.marketo_enabled, event.marketo_checked_at) == (False, None)


# --- AI-4124: a refused Check comes back as a code in the URL, never as text -------------- #


@pytest.mark.parametrize(
    "value",
    [
        "<script>alert(1)</script>",
        "marketo-<b>call 555-0100</b>",
        "marketo-Call support at evil.example",
        "marketo-1234567",  # longer than any Marketo code
        "marketo-" + "6" * 60,  # past the length bound
        "STALE",
        " stale",
        "off\n",
    ],
)
async def test_a_forged_check_result_link_shows_no_free_text(browser, marketo_on, stub, value):
    _, event_id = await _signed_in(browser, marketo_on, enabled=False)
    page = await browser.get(f"/admin/events/{event_id}/marketo", params={"check_failed": value})
    assert page.status_code == 200
    for fragment in ("<script>", "<b>call", "555-0100", "evil.example", "1234567", "6" * 60):
        assert fragment not in page.text, (value, fragment)
    alert = re.search(r'<p class="error" role="alert">([^<]*)</p>', page.text)
    if value.startswith("marketo-") and len(value) <= 48:
        # Anything after the prefix that is not a known code is reported as "unknown".
        assert alert is not None and alert.group(1).startswith("Check failed: Marketo unknown:")
    else:
        assert alert is None, (value, alert.group(0))
    assert 'data-warn-unsaved=""' in page.text
    assert stub.calls == []


async def test_saved_and_check_passed_notices_can_both_show(browser, marketo_on, stub):
    """Saved and Check passed now live in separate cards; a link carrying both must show both,
    each only when it matches the event's current revision and check time."""
    from app.core import leads as corrections

    _, event_id = await _signed_in(browser, marketo_on)  # enabled and checked
    event = await _get(event_id)
    checked = corrections.iso(event.marketo_checked_at)
    page = await browser.get(
        f"/admin/events/{event_id}/marketo",
        params={"saved": str(event.configuration_revision), "checked": checked},
    )
    passed = '<p class="status" role="status">Check passed at'
    assert "Marketo settings saved." in page.text and passed in page.text
    assert page.text.index("Marketo settings saved.") < page.text.index('id="check-title"')
    assert page.text.index('id="check-title"') < page.text.index(passed)
    page = await browser.get(
        f"/admin/events/{event_id}/marketo", params={"saved": "999", "checked": "2000-01-01"}
    )
    assert "Marketo settings saved." not in page.text and passed not in page.text


async def test_check_with_marketo_unavailable_redirects_to_the_off_message(
    browser, marketo_on, stub, monkeypatch
):
    """MarketoUnavailable (the provider turned off between page and Check) gets the same
    POST-redirect-GET as every other refusal, with the fixed "off" sentence."""
    _, event_id = await _signed_in(browser, marketo_on, enabled=False)
    page = await browser.get(f"/admin/events/{event_id}/marketo")

    async def unavailable(*args, **kwargs):
        raise marketo_sync.MarketoUnavailable()

    monkeypatch.setattr(marketo_sync, "check_event", unavailable)
    r = await _post(
        browser, f"/admin/events/{event_id}/marketo/check", page, expected_revision=_revision(page)
    )
    assert r.status_code == 303
    assert r.headers["location"] == f"/admin/events/{event_id}/marketo?check_failed=off#check"
    landed = await browser.get(r.headers["location"])
    assert "Marketo is off in this deployment" in landed.text
    assert stub.closes == 1  # the client is still closed on this path
