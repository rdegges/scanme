"""Check validates the field mapping against Marketo (T-OPT, BDFL M15).

No test reaches Marketo. Check calls a `StubMarketoClient`, or the live client over the strict
`httpx.MockTransport` ledger. What a pass proves: a Check reads Describe once, fails naming the
API name of a field that a push writes and Marketo does not have, cannot write, or that does not
take text; leaves a custom field with a blank setting unchecked; reports the Conference Notes
length only when Describe gives one; and its stored digest binds the custom field names, so a
new name stops the push until a Check validates it. It does not prove the API user's role may
write the fields.
"""

import asyncio
import hashlib
import pickle
import re

import pytest

from app.config import settings
from app.core import marketo, marketo_sync
from app.core.marketo import FieldInfo, MarketoError, StubMarketoClient, connection_fingerprint
from tests.marketo_contract import CHANNEL, DESCRIBE, TOKEN
from tests.marketo_contract import PROGRAM as PROGRAM_ROUTE
from tests.test_marketo_client import Ledger, build, ok, token
from tests.test_marketo_client_assets import channel_entry, describe, field_row, program_entry
from tests.test_marketo_controls import _actor, _check, _get, _open_transactions, _settings
from tests.test_marketo_sync import PROGRAM, STATUS, _event, _sql
from tests.test_web_auth import browser as browser  # noqa: PLC0414 — reused fixture
from tests.test_web_auth import web_login
from tests.test_web_marketo import SharedStub, _owner_id, _post, _revision

NOTES, OPT_IN = "Conference_Notes__c", "listUploadOptIn"  # the stub's fixture names


@pytest.fixture
def marketo_on(monkeypatch):
    monkeypatch.setattr(settings, "marketo_provider", "stub")
    monkeypatch.setattr(settings, "marketo_base_url", "https://mkto.example")
    monkeypatch.setattr(settings, "marketo_client_id", "scanme-tests")
    monkeypatch.setattr(settings, "marketo_field_conference_notes", NOTES)
    monkeypatch.setattr(settings, "marketo_field_list_upload_opt_in", OPT_IN)
    return connection_fingerprint(settings)


async def _checkable(marketo_on):
    """A saved, unchecked event with the program and status set."""
    actor = await _actor()
    event_id = await _event(actor.id, marketo_on, enabled=False)
    await _settings(actor, event_id, program_id=PROGRAM, member_status=STATUS)
    return actor, event_id


async def _refused(actor, event_id, stub) -> marketo_sync.MarketoFieldRefused:
    with pytest.raises(marketo_sync.MarketoFieldRefused) as raised:
        await _check(actor, event_id, stub)
    event = await _get(event_id)
    assert (event.marketo_checked_at, event.marketo_check_digest) == (None, None)
    assert stub.calls == ["check", "describe_lead_fields"]
    return raised.value


# --- the rule ------------------------------------------------------------------------------- #


async def test_a_passing_check_reads_describe_once_and_stores_the_field_names(marketo_on):
    actor, event_id = await _checkable(marketo_on)
    stub = StubMarketoClient()
    result = await _check(actor, event_id, stub)
    assert stub.calls == ["check", "describe_lead_fields"]
    event = await _get(event_id)
    assert event.marketo_checked_at == result.checked_at
    assert event.marketo_check_digest == marketo_sync.check_digest(marketo_on, PROGRAM, STATUS)
    # The stub's notes field is as live: text, with no length.
    assert result.notes_length is None


async def test_a_missing_custom_field_fails_the_check_with_its_name(marketo_on, monkeypatch):
    monkeypatch.setattr(settings, "marketo_field_conference_notes", "Missing_Notes__c")
    actor, event_id = await _checkable(marketo_on)
    error = await _refused(actor, event_id, StubMarketoClient())
    assert (error.code, error.field, error.kind) == (
        "field_not_found", "Missing_Notes__c", "config",
    )
    assert "Missing_Notes__c" not in str(error)  # the message stays the fixed one


async def test_a_missing_standard_field_fails_the_check_with_its_name(marketo_on):
    actor, event_id = await _checkable(marketo_on)
    stub = StubMarketoClient()
    del stub.lead_fields["title"]
    error = await _refused(actor, event_id, stub)
    assert (error.code, error.field) == ("field_not_found", "title")


async def test_a_read_only_field_fails_the_check(marketo_on):
    actor, event_id = await _checkable(marketo_on)
    stub = StubMarketoClient()
    stub.lead_fields[OPT_IN] = FieldInfo("string", 255, False)
    error = await _refused(actor, event_id, stub)
    assert (error.code, error.field) == ("field_not_writable", OPT_IN)


@pytest.mark.parametrize("data_type", ["boolean", "integer", "email", "phone", None])
async def test_a_custom_field_that_does_not_take_text_fails_the_check(marketo_on, data_type):
    actor, event_id = await _checkable(marketo_on)
    stub = StubMarketoClient()
    stub.lead_fields[NOTES] = FieldInfo(data_type, None, True)
    error = await _refused(actor, event_id, stub)
    assert (error.code, error.field) == ("field_not_writable", NOTES)


@pytest.mark.parametrize("data_type", ["string", "text", "textarea"])
async def test_string_text_and_textarea_fields_pass(marketo_on, data_type):
    actor, event_id = await _checkable(marketo_on)
    stub = StubMarketoClient()
    for name in (NOTES, OPT_IN, "company"):
        stub.lead_fields[name] = FieldInfo(data_type, None, True)
    await _check(actor, event_id, stub)
    assert (await _get(event_id)).marketo_checked_at is not None


async def test_a_standard_field_may_have_its_own_marketo_type_but_no_other(marketo_on):
    """email and phone are Marketo's own types for those standard fields; firstName is not an
    email field, and email is not boolean."""
    actor, event_id = await _checkable(marketo_on)
    await _check(actor, event_id, StubMarketoClient())  # email "email", phone "phone"
    for name, data_type in (("firstName", "email"), ("email", "boolean"), ("phone", "email")):
        stub = StubMarketoClient()
        stub.lead_fields[name] = FieldInfo(data_type, 255, True)
        with pytest.raises(marketo_sync.MarketoFieldRefused) as raised:
            await _check(actor, event_id, stub)
        assert (raised.value.code, raised.value.field) == ("field_not_writable", name)


@pytest.mark.parametrize("blank", ["", "  "])
async def test_a_blank_setting_means_that_field_is_not_checked(marketo_on, monkeypatch, blank):
    monkeypatch.setattr(settings, "marketo_field_conference_notes", blank)
    monkeypatch.setattr(settings, "marketo_field_list_upload_opt_in", blank)
    actor, event_id = await _checkable(marketo_on)
    stub = StubMarketoClient()
    del stub.lead_fields[NOTES], stub.lead_fields[OPT_IN]
    result = await _check(actor, event_id, stub)
    assert result.notes_length is None
    assert marketo_sync.written_fields() == list(marketo_sync._REST_FIELDS.values())
    # One blank, one set: only the set one is checked.
    monkeypatch.setattr(settings, "marketo_field_list_upload_opt_in", "Missing_OptIn__c")
    with pytest.raises(marketo_sync.MarketoFieldRefused) as raised:
        await _check(actor, event_id, stub)
    assert raised.value.field == "Missing_OptIn__c"


async def test_the_notes_length_is_reported_only_when_describe_gives_one(marketo_on):
    actor, event_id = await _checkable(marketo_on)
    stub = StubMarketoClient()
    stub.lead_fields[NOTES] = FieldInfo("string", 255, True)
    assert (await _check(actor, event_id, stub)).notes_length == 255
    stub.lead_fields[NOTES] = FieldInfo("text", None, True)  # as live: length absent
    assert (await _check(actor, event_id, stub)).notes_length is None


async def test_a_describe_error_fails_the_check_and_stores_nothing(marketo_on):
    actor, event_id = await _checkable(marketo_on)
    stub = StubMarketoClient()
    stub.fail_next("describe_lead_fields", MarketoError("606"))
    with pytest.raises(MarketoError) as raised:
        await _check(actor, event_id, stub)
    assert raised.value.code == "606"
    assert (await _get(event_id)).marketo_checked_at is None


class _DescribeProbe(StubMarketoClient):
    """Counts the sessions of the test database that sit inside a transaction while Describe
    answers, as test_marketo_controls does for the program read."""

    seen: int | None = None

    async def describe_lead_fields(self):
        self.seen = await _open_transactions()
        return await super().describe_lead_fields()


async def test_check_holds_no_transaction_open_while_describe_answers(marketo_on):
    actor, event_id = await _checkable(marketo_on)
    probe = _DescribeProbe()
    await _check(actor, event_id, probe)
    assert probe.seen == 0


class _SlowDescribe(StubMarketoClient):
    async def describe_lead_fields(self):
        await asyncio.sleep(5)
        return await super().describe_lead_fields()


async def test_describe_has_the_check_deadline(marketo_on, monkeypatch):
    monkeypatch.setattr(marketo_sync, "CHECK_TIMEOUT", 0.05)
    actor, event_id = await _checkable(marketo_on)
    with pytest.raises(MarketoError) as raised:
        await _check(actor, event_id, _SlowDescribe())
    assert raised.value.code == "timeout"
    assert raised.value.__cause__ is None and raised.value.__context__ is None
    assert (await _get(event_id)).marketo_checked_at is None


def test_the_field_codes_are_config_codes_with_fixed_messages_and_pickle_with_the_field():
    for code in ("field_not_found", "field_not_writable"):
        assert MarketoError(code).kind == "config" and code in marketo_sync.CONFIG_CODES
    copy = pickle.loads(pickle.dumps(marketo_sync.MarketoFieldRefused("field_not_found", NOTES)))
    assert (type(copy), copy.code, copy.field) == (
        marketo_sync.MarketoFieldRefused, "field_not_found", NOTES,
    )


# --- the live client ------------------------------------------------------------------------ #


@pytest.fixture
def ledger():
    ledger = Ledger()
    yield ledger
    ledger.verify()


def _live_fields(**override) -> list[dict]:
    rows = {name: field_row(name) for name in marketo_sync._REST_FIELDS.values()}
    rows["email"] = field_row("email", "email")
    rows["phone"] = field_row("phone", "phone")
    rows["mobilePhone"] = field_row("mobilePhone", "phone")
    rows[NOTES] = field_row(NOTES, "text", length=None)  # as the live probe read it
    rows[OPT_IN] = field_row(OPT_IN, "string", length=255)
    rows |= override
    return [row for row in rows.values() if row is not None]


async def _live_check(ledger, marketo_on, fields):
    actor, event_id = await _checkable(marketo_on)
    ledger.expect(TOKEN, token())
    ledger.expect(PROGRAM_ROUTE, ok([program_entry(PROGRAM)]), program_id=PROGRAM)
    ledger.expect(CHANNEL, ok([channel_entry()]))
    ledger.expect(DESCRIBE, describe(fields))
    live, _ = build(ledger)
    try:
        return event_id, await _check(actor, event_id, live), live.calls
    finally:
        await live.aclose()


async def test_a_live_check_reads_describe2_and_passes_with_no_notes_length(ledger, marketo_on):
    event_id, result, calls = await _live_check(ledger, marketo_on, _live_fields())
    assert calls == ["token", "check", "check", "describe_lead_fields"]
    assert result.notes_length is None
    assert (await _get(event_id)).marketo_checked_at == result.checked_at


async def test_a_live_check_fails_on_a_field_describe2_does_not_list(ledger, marketo_on):
    with pytest.raises(marketo_sync.MarketoFieldRefused) as raised:
        await _live_check(ledger, marketo_on, _live_fields(**{OPT_IN: None}))
    assert (raised.value.code, raised.value.field) == ("field_not_found", OPT_IN)


# --- the digest binds the custom field names ----------------------------------------------- #


def test_no_digest_from_before_the_field_rule_matches_even_with_no_field_name(monkeypatch):
    monkeypatch.setattr(settings, "marketo_field_conference_notes", "")
    monkeypatch.setattr(settings, "marketo_field_list_upload_opt_in", " ")
    old = hashlib.sha256(f"fp\n{PROGRAM}\n{STATUS}".encode()).hexdigest()
    blank = marketo_sync.check_digest("fp", PROGRAM, STATUS)
    assert blank != old  # no Check from before the release ran the field rule
    monkeypatch.setattr(settings, "marketo_field_conference_notes", NOTES)
    with_notes = marketo_sync.check_digest("fp", PROGRAM, STATUS)
    monkeypatch.setattr(settings, "marketo_field_conference_notes", "")
    monkeypatch.setattr(settings, "marketo_field_list_upload_opt_in", NOTES)
    with_opt_in = marketo_sync.check_digest("fp", PROGRAM, STATUS)
    assert len({blank, with_notes, with_opt_in}) == 3  # which setting holds the name counts


async def test_a_new_field_name_stops_the_push_until_a_check_validates_it(marketo_on, monkeypatch):
    actor, event_id = await _checkable(marketo_on)
    stub = StubMarketoClient()
    await _check(actor, event_id, stub)
    await _settings(actor, event_id, enabled=True)
    assert marketo_sync.event_live(await _get(event_id), marketo_on)

    # A -> B: the stored Check did not validate the new name.
    stub.lead_fields["Notes_B__c"] = FieldInfo("textarea", 32000, True)
    monkeypatch.setattr(settings, "marketo_field_conference_notes", "Notes_B__c")
    event = await _get(event_id)
    assert not marketo_sync.event_live(event, marketo_on) and not marketo_sync.check_current(event)
    await _check(actor, event_id, stub)
    assert marketo_sync.event_live(await _get(event_id), marketo_on)

    # B -> A: back to the first name, which the last Check did not validate either.
    monkeypatch.setattr(settings, "marketo_field_conference_notes", NOTES)
    assert not marketo_sync.event_live(await _get(event_id), marketo_on)
    await _check(actor, event_id, stub)
    assert marketo_sync.event_live(await _get(event_id), marketo_on)


# --- the portal ----------------------------------------------------------------------------- #


@pytest.fixture
def stub(monkeypatch):
    client = SharedStub()
    monkeypatch.setattr(marketo, "get_marketo_client", lambda: client)
    return client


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


def _text(html: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))


def _check_error(html: str) -> str:
    return re.search(r'<p class="error" role="alert">(.*?)</p>', html).group(1)


async def test_the_portal_names_the_field_a_check_refused(browser, marketo_on, stub, monkeypatch):
    monkeypatch.setattr(settings, "marketo_field_conference_notes", "Missing_Notes__c")
    event_id, page = await _portal_event(browser, marketo_on)
    r = await _post_check(browser, event_id, page)
    assert r.status_code == 303
    assert r.headers["location"] == (
        f"/admin/events/{event_id}/marketo?check_failed=marketo-field_not_found"
        "&field=Missing_Notes__c#check"
    )
    landed = await browser.get(r.headers["location"])
    assert _check_error(landed.text) == (
        "Check failed: Marketo has no lead field Missing_Notes__c. scanme writes this field. "
        "Correct the field in Marketo, or its API name in the server settings."
    )

    stub.lead_fields["Missing_Notes__c"] = FieldInfo("text", None, True)
    stub.lead_fields["title"] = FieldInfo("string", 255, False)
    r = await _post_check(browser, event_id, page)
    landed = await browser.get(r.headers["location"])
    # A standard field has no setting to correct.
    assert _check_error(landed.text) == (
        "Check failed: the Marketo lead field title is read-only, or does not take text. "
        "scanme writes this field."
    )


async def test_a_forged_field_name_in_the_address_is_never_shown(browser, marketo_on, stub):
    event_id, _ = await _portal_event(browser, marketo_on)
    page = await browser.get(
        f"/admin/events/{event_id}/marketo?check_failed=marketo-field_not_found"
        "&field=Forged_Sentinel_QZ"
    )
    assert "Forged_Sentinel_QZ" not in page.text
    assert _check_error(page.text) == (
        "Check failed: Marketo field_not_found: a lead field scanme writes is not in Marketo."
    )


async def test_the_length_warning_shows_after_a_check_when_the_field_is_shorter(
    browser, marketo_on, stub, monkeypatch
):
    monkeypatch.setattr(settings, "marketo_conference_notes_max_bytes", 30000)
    stub.lead_fields[NOTES] = FieldInfo("string", 255, True)
    event_id, page = await _portal_event(browser, marketo_on)
    r = await _post_check(browser, event_id, page)
    assert r.headers["location"] == (
        f"/admin/events/{event_id}/marketo?checked=1&notes_chars=255#check"
    )
    landed = _text((await browser.get(r.headers["location"])).text)
    assert (
        "Marketo’s Conference Notes field Conference_Notes__c holds at most 255 characters. "
        "scanme sends up to 30,000 bytes of notes, so a long note may not fit. To make every "
        "note fit, an operator sets MARKETO_CONFERENCE_NOTES_MAX_BYTES to 255 or less."
    ) in landed

    # A cap that fits the field: no warning, and nothing in the address.
    monkeypatch.setattr(settings, "marketo_conference_notes_max_bytes", 255)
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    r = await _post_check(browser, event_id, page)
    assert r.headers["location"] == f"/admin/events/{event_id}/marketo?checked=1#check"
    assert "holds at most" not in (await browser.get(r.headers["location"])).text


async def test_no_length_warning_when_describe_gives_no_length(browser, marketo_on, stub):
    assert stub.lead_fields[NOTES] == FieldInfo("text", None, True)  # as live
    event_id, page = await _portal_event(browser, marketo_on)
    r = await _post_check(browser, event_id, page)
    assert r.headers["location"] == f"/admin/events/{event_id}/marketo?checked=1#check"
    landed = await browser.get(r.headers["location"])
    assert "Check passed at" in landed.text and "holds at most" not in landed.text


async def test_no_length_warning_without_a_check_or_without_the_field(
    browser, marketo_on, stub, monkeypatch
):
    event_id, _ = await _portal_event(browser, marketo_on)
    url = f"/admin/events/{event_id}/marketo?checked=1&notes_chars=255"
    assert "holds at most" not in (await browser.get(url)).text  # no Check stands
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    await _post_check(browser, event_id, page)
    # Positive control: while a Check stands, the number is display-only, like `retried`.
    assert "holds at most 255" in (await browser.get(url)).text
    for raw in ("30000", "-1", "２５５", "9" * 10, "x"):
        page = await browser.get(f"/admin/events/{event_id}/marketo?checked=1&notes_chars={raw}")
        assert "holds at most" not in page.text, raw
    # A blank notes setting: no field to warn about (and the Check it needs is new).
    monkeypatch.setattr(settings, "marketo_field_conference_notes", "")
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    await _post_check(browser, event_id, page)
    assert "holds at most" not in (await browser.get(url)).text


async def test_the_company_page_shows_field_validity_as_of_the_last_check(
    browser, marketo_on, stub, monkeypatch
):
    event_id, page = await _portal_event(browser, marketo_on)
    company = _text((await browser.get("/admin/company")).text)
    assert "Lead fields Not checked with these field names yet." in company

    await _post_check(browser, event_id, page)
    company = _text((await browser.get("/admin/company")).text)
    assert re.search(
        r"Lead fields Passed at .+?, the latest passing Check that still applies to these "
        r"settings\. Then each field that scanme writes was in Marketo, was writable, and took "
        r"text\. A failed Check shows only on its event’s Marketo page\.", company
    )

    # A new name: the Check no longer covers the fields. The old name again: it does.
    monkeypatch.setattr(settings, "marketo_field_list_upload_opt_in", "Other_OptIn__c")
    company = _text((await browser.get("/admin/company")).text)
    assert "Lead fields Not checked with these field names yet." in company
    monkeypatch.setattr(settings, "marketo_field_list_upload_opt_in", OPT_IN)
    company = _text((await browser.get("/admin/company")).text)
    assert "the latest passing Check that still applies to these settings" in company

    # A failed Check stores nothing, so the page still reports the last passing one.
    stub.lead_fields[OPT_IN] = FieldInfo("string", 255, False)
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    r = await _post_check(browser, event_id, page)
    assert "check_failed=marketo-field_not_writable" in r.headers["location"]
    company = _text((await browser.get("/admin/company")).text)
    assert "the latest passing Check that still applies to these settings" in company

    monkeypatch.setattr(settings, "marketo_provider", "disabled")
    assert "Lead fields —" in _text((await browser.get("/admin/company")).text)
    assert stub.calls == ["check", "describe_lead_fields"] * 2


async def test_a_disabled_deployment_makes_no_describe_call(
    browser, marketo_on, stub, monkeypatch
):
    event_id, page = await _portal_event(browser, marketo_on)
    monkeypatch.setattr(settings, "marketo_provider", "disabled")
    r = await _post(
        browser, f"/admin/events/{event_id}/marketo/check", page, expected_revision=_revision(page)
    )
    assert r.headers["location"].endswith("check_failed=off#check")
    assert stub.calls == []
