"""Edges of the Check's field-mapping rule (T-OPT, BDFL M15) that test_marketo_field_check does
not reach: the deploy path (a Check stored before the release, then field names set), the
worker gate end to end, the Company page's choice among several events, the notes-length
boundary, hostile and unicode field names on the portal, and malformed Describe answers.

No test reaches Marketo: the stub, or the live client over the strict MockTransport ledger.
"""

import hashlib
import re

import pytest
from sqlalchemy import select

from app.config import settings
from app.core import marketo, marketo_sync
from app.core.marketo import FieldInfo, MarketoError, StubMarketoClient, connection_fingerprint
from app.database import SessionLocal
from app.models import Event, Lead
from app.worker import sweep_marketo_eligibility
from tests.marketo_contract import CHANNEL, DESCRIBE, TOKEN
from tests.marketo_contract import PROGRAM as PROGRAM_ROUTE
from tests.test_marketo_client import Ledger, build, ok, token
from tests.test_marketo_client_assets import channel_entry, describe, field_row, program_entry
from tests.test_marketo_controls import _actor, _check, _get, _settings
from tests.test_marketo_sync import PROGRAM, STATUS, _event, _lead, _sql, _state
from tests.test_web_auth import browser as browser  # noqa: PLC0414 — reused fixture
from tests.test_web_auth import web_login
from tests.test_web_marketo import SharedStub, _owner_id, _post, _revision

NOTES, OPT_IN = "Conference_Notes__c", "listUploadOptIn"  # the stub's fixture names
_PUSH_CALLS = {"lookup", "upsert_by_email", "update_by_id", "set_program_status"}


@pytest.fixture
def marketo_on(monkeypatch):
    monkeypatch.setattr(settings, "marketo_provider", "stub")
    monkeypatch.setattr(settings, "marketo_base_url", "https://mkto.example")
    monkeypatch.setattr(settings, "marketo_client_id", "scanme-tests")
    monkeypatch.setattr(settings, "marketo_field_conference_notes", NOTES)
    monkeypatch.setattr(settings, "marketo_field_list_upload_opt_in", OPT_IN)
    return connection_fingerprint(settings)


async def _run(client):
    async with SessionLocal() as db, db.begin():
        connection = await marketo_sync.register_connection(db)
    return await marketo_sync.sync_marketo_leads(client, connection)


async def _checked_and_enabled(marketo_on, stub=None, actor=None, program=PROGRAM):
    actor = actor or await _actor()
    event_id = await _event(actor.id, marketo_on, enabled=False)
    await _settings(actor, event_id, program_id=program, member_status=STATUS)
    await _check(actor, event_id, stub or StubMarketoClient())
    await _settings(actor, event_id, enabled=True)
    return actor, event_id


# --- the deploy path ------------------------------------------------------------------------ #


async def test_a_check_stored_before_the_release_stops_the_push_once_field_names_are_set(
    marketo_on, monkeypatch
):
    """Regression for the flagged deploy impact: production has both names set, and every
    stored digest predates the field check. Those events must hold their leads (never push on
    a Check that did not validate the fields) until a new Check passes; then they push."""
    actor = await _actor()
    legacy = hashlib.sha256(f"{marketo_on}\n{PROGRAM}\n{STATUS}".encode()).hexdigest()
    event_id = await _event(actor.id, marketo_on)  # enabled, checked
    lead_id = await _lead(event_id, actor.id)
    # The lead was queued before the release, as in production.
    await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("queued", None)
    await _sql("UPDATE event SET marketo_check_digest = :d WHERE id = :id", d=legacy, id=event_id)

    # With no field name set the old digest is stale too: no old Check ran the field rule.
    monkeypatch.setattr(settings, "marketo_field_conference_notes", "")
    monkeypatch.setattr(settings, "marketo_field_list_upload_opt_in", "")
    assert not marketo_sync.check_current(await _get(event_id))
    await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("held", "disabled")
    stub = StubMarketoClient()
    await _run(stub)
    assert _PUSH_CALLS.isdisjoint(stub.calls), stub.calls
    await _check(actor, event_id, StubMarketoClient())
    await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("queued", None)

    monkeypatch.setattr(settings, "marketo_field_conference_notes", NOTES)
    monkeypatch.setattr(settings, "marketo_field_list_upload_opt_in", OPT_IN)
    assert not marketo_sync.check_current(await _get(event_id))
    await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("held", "disabled")
    stub = StubMarketoClient()
    await _run(stub)
    assert _PUSH_CALLS.isdisjoint(stub.calls), stub.calls

    await _check(actor, event_id, StubMarketoClient())
    await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("queued", None)
    stub = StubMarketoClient()
    assert (await _run(stub)).synced == 1
    (record,) = [p for p in stub.people.values() if p["email"] == "pat.lane@example.com"]
    assert record.get(OPT_IN) is None  # the fixture lead gave no opt-in: never "No" or ""
    assert record.get("firstName") == "Pat"


async def test_renaming_a_field_holds_queued_leads_and_the_worker_sends_nothing(
    marketo_on, monkeypatch
):
    actor, event_id = await _checked_and_enabled(marketo_on)
    lead_id = await _lead(event_id, actor.id)
    await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("queued", None)

    monkeypatch.setattr(settings, "marketo_field_list_upload_opt_in", "Renamed_OptIn__c")
    await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("held", "disabled")
    stub = StubMarketoClient()
    assert (await _run(stub)).synced == 0
    assert _PUSH_CALLS.isdisjoint(stub.calls), stub.calls


# --- the Company page's "Lead fields" row --------------------------------------------------- #


async def test_fields_checked_at_is_the_latest_check_that_still_stands(marketo_on):
    actor, older = await _checked_and_enabled(marketo_on)
    _, newer = await _checked_and_enabled(marketo_on, actor=actor, program=1234)
    older_at = (await _get(older)).marketo_checked_at
    newer_at = (await _get(newer)).marketo_checked_at
    assert newer_at > older_at
    async with SessionLocal() as db:
        assert (await marketo_sync.connection_summary(db)).fields_checked_at == newer_at

    # The newer event's Check goes stale (its status changed under it): the older one counts.
    await _sql("UPDATE event SET marketo_member_status = 'Attended' WHERE id = :id", id=newer)
    async with SessionLocal() as db:
        assert (await marketo_sync.connection_summary(db)).fields_checked_at == older_at


async def test_fields_checked_at_is_none_when_marketo_is_off(marketo_on, monkeypatch):
    await _checked_and_enabled(marketo_on)
    monkeypatch.setattr(settings, "marketo_provider", "disabled")
    async with SessionLocal() as db:
        assert (await marketo_sync.connection_summary(db)).fields_checked_at is None


async def test_a_check_from_before_the_release_is_no_field_check_with_no_field_name(
    browser, marketo_on, monkeypatch
):
    """With both settings blank, an event that holds a digest from before the field rule
    counts as no field check: the Company page does not say the fields passed."""
    monkeypatch.setattr(settings, "marketo_field_conference_notes", "")
    monkeypatch.setattr(settings, "marketo_field_list_upload_opt_in", "")
    await web_login(browser, "owner@example.com")
    event_id = await _event(await _owner_id(), marketo_on)  # enabled, checked
    legacy = hashlib.sha256(f"{marketo_on}\n{PROGRAM}\n{STATUS}".encode()).hexdigest()
    await _sql("UPDATE event SET marketo_check_digest = :d WHERE id = :id", d=legacy, id=event_id)
    async with SessionLocal() as db:
        assert (await marketo_sync.connection_summary(db)).fields_checked_at is None
    page = await browser.get("/admin/company")
    assert page.status_code == 200
    assert "Passed at" not in page.text and "Not checked with these field names yet." in page.text


# --- the rule's boundaries ------------------------------------------------------------------ #


@pytest.mark.parametrize(
    ("length", "warned"), [(1, True), (29999, True), (30000, False), (32000, False)]
)
async def test_the_notes_length_warning_boundary_is_the_byte_cap(
    browser, marketo_on, monkeypatch, length, warned
):
    """A field of N characters always holds N bytes of UTF-8, so the warning is needed only
    when N < cap."""
    monkeypatch.setattr(settings, "marketo_conference_notes_max_bytes", 30000)
    client = SharedStub()
    client.lead_fields[NOTES] = FieldInfo("textarea", length, True)
    monkeypatch.setattr(marketo, "get_marketo_client", lambda: client)
    event_id, page = await _portal_event(browser, marketo_on)
    r = await _post_check(browser, event_id, page)
    assert ("notes_chars=" in r.headers["location"]) is warned
    landed = (await browser.get(r.headers["location"])).text
    assert ("holds at most" in landed) is warned
    if warned:
        assert f"holds at most {length:,} characters" in landed


async def test_a_custom_field_name_that_is_a_standard_name_takes_text_only(
    marketo_on, monkeypatch
):
    """A custom setting that names a standard field keeps the custom rule: email's own
    Marketo type does not pass for the notes text."""
    monkeypatch.setattr(settings, "marketo_field_conference_notes", "email")
    actor = await _actor()
    event_id = await _event(actor.id, marketo_on, enabled=False)
    await _settings(actor, event_id, program_id=PROGRAM, member_status=STATUS)
    with pytest.raises(marketo_sync.MarketoFieldRefused) as raised:
        await _check(actor, event_id, StubMarketoClient())
    assert (raised.value.code, raised.value.field) == ("field_not_writable", "email")


@pytest.mark.xfail(
    reason="PRE-EXISTING DEFECT, not introduced by P14: marketo_payload maps two template "
    "columns to one Marketo name when a custom field setting repeats a standard name or the "
    "other setting, so one value silently overwrites the other; the new field Check still "
    "passes such a mapping.",
    strict=True,
)
@pytest.mark.parametrize(
    ("notes", "opt_in"), [("title", OPT_IN), (OPT_IN, OPT_IN)], ids=["notes=title", "same"]
)
async def test_a_mapping_that_writes_two_values_to_one_field_never_loses_a_value(
    marketo_on, monkeypatch, notes, opt_in
):
    """Invariant: either Check refuses the mapping, or every value the lead has reaches
    Marketo. No fix shape is assumed."""
    monkeypatch.setattr(settings, "marketo_field_conference_notes", notes)
    monkeypatch.setattr(settings, "marketo_field_list_upload_opt_in", opt_in)
    actor = await _actor()
    event_id = await _event(actor.id, marketo_on, enabled=False)
    await _settings(actor, event_id, program_id=PROGRAM, member_status=STATUS)
    try:
        await _check(actor, event_id, StubMarketoClient())
    except MarketoError:
        return  # refused: the operator learns of it before any lead is sent
    monkeypatch.setattr(marketo_sync.consent, "marketing_opt_in", lambda lead: True)
    lead_id = await _lead(event_id, actor.id, job_title="VP Booths", notes="Wants a demo")
    async with SessionLocal() as db:
        lead = await db.get(Lead, lead_id)
    payload = marketo_sync.marketo_payload(lead, {})
    sent = " ".join(payload.values())
    lost = [value for value in ("VP Booths", "Wants a demo", "Yes") if value not in sent]
    assert not lost, (payload, lost)


# --- the live client: Describe answers the rule cannot read --------------------------------- #


@pytest.fixture
def ledger():
    ledger = Ledger()
    yield ledger
    ledger.verify()


@pytest.mark.parametrize(
    "answer",
    [ok([]), ok([{"name": "API Lead", "fields": "nope"}]), ok([{"name": "API Lead"}])],
    ids=["no-result", "fields-not-a-list", "no-fields"],
)
async def test_a_malformed_describe_fails_the_check_and_stores_nothing(
    ledger, marketo_on, answer
):
    actor = await _actor()
    event_id = await _event(actor.id, marketo_on, enabled=False)
    await _settings(actor, event_id, program_id=PROGRAM, member_status=STATUS)
    ledger.expect(TOKEN, token())
    ledger.expect(PROGRAM_ROUTE, ok([program_entry(PROGRAM)]), program_id=PROGRAM)
    ledger.expect(CHANNEL, ok([channel_entry()]))
    ledger.expect(DESCRIBE, answer)
    live, _ = build(ledger)
    try:
        with pytest.raises(MarketoError) as raised:
            await _check(actor, event_id, live)
    finally:
        await live.aclose()
    assert not isinstance(raised.value, marketo_sync.MarketoFieldRefused)
    assert raised.value.code == "malformed"
    event = await _get(event_id)
    assert (event.marketo_checked_at, event.marketo_check_digest) == (None, None)


@pytest.mark.parametrize("updateable", ["true", 1, None], ids=["string", "one", "absent"])
async def test_updateable_must_be_the_json_true(ledger, marketo_on, updateable):
    rows = [field_row(name, {"email": "email", "phone": "phone", "mobilePhone": "phone"}.get(
        name, "string")) for name in marketo_sync.written_fields()]
    for row in rows:
        if row["name"] == OPT_IN:
            row["updateable"] = updateable
            if updateable is None:
                del row["updateable"]
    actor = await _actor()
    event_id = await _event(actor.id, marketo_on, enabled=False)
    await _settings(actor, event_id, program_id=PROGRAM, member_status=STATUS)
    ledger.expect(TOKEN, token())
    ledger.expect(PROGRAM_ROUTE, ok([program_entry(PROGRAM)]), program_id=PROGRAM)
    ledger.expect(CHANNEL, ok([channel_entry()]))
    ledger.expect(DESCRIBE, describe(rows))
    live, _ = build(ledger)
    try:
        with pytest.raises(marketo_sync.MarketoFieldRefused) as raised:
            await _check(actor, event_id, live)
    finally:
        await live.aclose()
    assert (raised.value.code, raised.value.field) == ("field_not_writable", OPT_IN)


# --- the portal: hostile and unicode names -------------------------------------------------- #


async def _portal_event(browser, marketo_on):
    await web_login(browser, "owner@example.com")
    owner = await _owner_id()
    event_id = await _event(owner, marketo_on, enabled=False)
    await _sql(
        "UPDATE event SET marketo_program_id = :p, marketo_member_status = :s WHERE id = :id",
        p=PROGRAM, s=STATUS, id=event_id,
    )
    return event_id, await browser.get(f"/admin/events/{event_id}/marketo")


async def _post_check(browser, event_id, page):
    return await _post(
        browser, f"/admin/events/{event_id}/marketo/check", page, expected_revision=_revision(page)
    )


@pytest.mark.parametrize(
    "name", ['Notes_<b onmouseover="x">é</b>', "Notizen_Größe__c", "メモ__c"],
    ids=["markup", "latin", "cjk"],
)
async def test_a_refused_field_name_round_trips_escaped(browser, marketo_on, monkeypatch, name):
    monkeypatch.setattr(settings, "marketo_field_conference_notes", name)
    client = SharedStub()
    monkeypatch.setattr(marketo, "get_marketo_client", lambda: client)
    event_id, page = await _portal_event(browser, marketo_on)
    r = await _post_check(browser, event_id, page)
    assert "check_failed=marketo-field_not_found" in r.headers["location"]
    html = (await browser.get(r.headers["location"])).text
    alert = re.search(r'<p class="error" role="alert">(.*?)</p>', html).group(1)
    assert "<b" not in alert and "onmouseover=\"" not in alert
    escaped = name.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    escaped = escaped.replace('"', "&#34;")
    assert f"Marketo has no lead field {escaped}." in alert, alert


async def test_a_field_code_with_a_written_but_unrefused_name_shows_only_fixed_text(
    browser, marketo_on, monkeypatch
):
    """`field=` with a non-field code falls through to the code table; the name is not shown."""
    client = SharedStub()
    monkeypatch.setattr(marketo, "get_marketo_client", lambda: client)
    event_id, _ = await _portal_event(browser, marketo_on)
    html = (
        await browser.get(f"/admin/events/{event_id}/marketo?check_failed=marketo-606&field=title")
    ).text
    alert = re.search(r'<p class="error" role="alert">(.*?)</p>', html).group(1)
    assert "title" not in alert and alert.startswith("Check failed: Marketo 606")


async def test_events_are_read_only_for_the_company_page(browser, marketo_on, monkeypatch):
    """A Company page view registers nothing and changes no event."""
    client = SharedStub()
    monkeypatch.setattr(marketo, "get_marketo_client", lambda: client)
    await _checked_and_enabled(marketo_on)
    async with SessionLocal() as db:
        before = (await db.execute(select(Event.id, Event.marketo_check_digest))).all()
    await web_login(browser, "owner@example.com")
    assert (await browser.get("/admin/company")).status_code == 200
    async with SessionLocal() as db:
        assert (await db.execute(select(Event.id, Event.marketo_check_digest))).all() == before
    assert client.calls == []
