"""Edges of the campaign-from-program rule (AI-4170, P15) that the main file leaves out.

No test reaches Marketo: the snapshot is written directly, or a Check runs against the
`StubMarketoClient`. What a pass proves: a hostile or non-ASCII program name is escaped and
round-trips through the settings form; a program name over 200 characters still lets the portal
form save other fields; the conflict panel shows and compares the program's campaign; a stale
revision is a 409 before the campaign rule; a duplicate does not inherit the program's campaign;
with Marketo disabled the settings form keeps the free-text field. A Check that changes the
program name or its SFDC campaign moves the event's revision by one, so a settings form opened
before it gets the 409 conflict panel, not the campaign 422; a re-Check that reads the same
program does not move it.
"""

import dataclasses
import html
import uuid

from markupsafe import escape
from sqlalchemy import select

from app.config import settings
from app.core import marketo, marketo_sync
from app.core.marketo import StubMarketoClient
from app.database import SessionLocal
from app.deps import CurrentUser
from app.models import Event, User
from tests.test_campaign_from_program import (
    MESSAGE,
    _campaigns,
    _envelope,
    _event,
    _owner,
    _program,
    _row,
    _settings_form,
    marketo_on,  # noqa: F401 — fixture
)
from tests.test_marketo_controls import _settings
from tests.test_marketo_sync import _sql
from tests.test_web_auth import ORIGIN, web_login
from tests.test_web_auth import browser as browser  # noqa: PLC0414 — reused fixture

HOSTILE = 'Q4 "Launch" <script>alert(1)</script> & <b>co</b>'
UNICODE = "évènement 東京 – Größe 🎟"
LONG = "evt_" + "x" * 240  # Marketo allows longer names than EventPatch's 200


async def test_a_hostile_program_name_is_escaped_in_the_form_and_the_list(
    browser, client, marketo_on  # noqa: F811
):
    o = await _owner(client)
    event_id = await _event(client, o)
    await _program(event_id, name=HOSTILE, sfdc_name=HOSTILE + " (SFDC)")
    await web_login(browser, "owner@example.com")
    for path in (f"/admin/events/{event_id}/settings", "/admin/events"):
        page = await browser.get(path)
        assert page.status_code == 200
        assert "<script>alert(1)</script>" not in page.text, path
        assert "<b>co</b>" not in page.text, path
        assert str(escape(HOSTILE)) in page.text, path  # Jinja's autoescape


async def test_a_unicode_program_name_round_trips_through_the_settings_form(
    browser, client, marketo_on  # noqa: F811
):
    o = await _owner(client)
    event_id = await _event(client, o)
    await _program(event_id, name=UNICODE, sfdc_id=None, sfdc_name=None)
    await web_login(browser, "owner@example.com")
    path = f"/admin/events/{event_id}/settings"
    page = await browser.get(path)
    form = _settings_form(page)
    assert html.unescape(form["campaign_name"]) == UNICODE
    r = await browser.post(path, headers={"Origin": ORIGIN},
                           data=form | {"campaign_name": UNICODE, "location": "Hall Ü"})
    assert r.status_code == 303, r.text
    row = await _row(event_id)
    assert (row.location, row.campaign_name) == ("Hall Ü", "RSAC-27")
    # The API takes the same value back as "no change".
    r = await client.patch(f"/v1/events/{event_id}", json={"campaign_name": UNICODE}, headers=o)
    assert r.status_code == 200 and r.json()["campaign_name"] == UNICODE


async def test_a_program_name_over_200_characters_still_lets_the_portal_save(
    browser, client, marketo_on  # noqa: F811
):
    o = await _owner(client)
    event_id = await _event(client, o)
    await _program(event_id, name=LONG, sfdc_id=None, sfdc_name=None)
    assert await _campaigns(client, o, event_id) == {LONG}
    assert (await _envelope(client, o, event_id))["campaign_name"] == LONG
    await web_login(browser, "owner@example.com")
    path = f"/admin/events/{event_id}/settings"
    page = await browser.get(path)
    r = await browser.post(path, headers={"Origin": ORIGIN},
                           data=_settings_form(page) | {"location": "Hall D"})
    assert r.status_code == 303, r.text
    assert (await _row(event_id)).location == "Hall D"
    # Known limit (PR #58 body): the API schema refuses the name back at 200 characters.
    r = await client.patch(f"/v1/events/{event_id}", json={"campaign_name": LONG}, headers=o)
    assert r.status_code == 422


async def test_a_stale_revision_is_a_409_before_the_campaign_rule(client, marketo_on):  # noqa: F811
    o = await _owner(client)
    event_id = await _event(client, o)
    await _program(event_id)
    stale = (await _row(event_id)).configuration_revision - 1
    r = await client.patch(
        f"/v1/events/{event_id}",
        json={"campaign_name": "Something else", "expected_revision": stale},
        headers=o,
    )
    assert r.status_code == 409, r.text


async def test_the_conflict_panel_shows_and_compares_the_program_campaign(
    browser, client, marketo_on  # noqa: F811
):
    o = await _owner(client)
    event_id = await _event(client, o)
    await _program(event_id)
    await web_login(browser, "owner@example.com")
    path = f"/admin/events/{event_id}/settings"
    page = await browser.get(path)
    form = _settings_form(page)
    # A colleague saves another field in between.
    r = await client.patch(f"/v1/events/{event_id}", json={"location": "Hall Z"}, headers=o)
    assert r.status_code == 200
    r = await browser.post(path, headers={"Origin": ORIGIN}, data=form | {"location": "Hall D"})
    assert r.status_code == 409, r.text
    panel = r.text.split("<dt>Campaign name</dt>", 1)
    assert len(panel) == 2
    assert panel[1].split("</dd>", 1)[0].endswith("evt_261118_example_summit")
    # The admin sent back the shown campaign, so the panel must not flag it.
    campaign_row = r.text.split("<dt>Campaign name</dt>", 1)[0].rsplit("<div", 1)[1]
    assert "differs" not in campaign_row
    location_row = r.text.split("<dt>Location</dt>", 1)[0].rsplit("<div", 1)[1]
    assert "differs" in location_row
    assert (await _row(event_id)).campaign_name == "RSAC-27"


async def test_with_marketo_disabled_the_settings_form_keeps_the_free_text_field(
    browser, client, monkeypatch
):
    monkeypatch.setattr(settings, "marketo_provider", "disabled")
    o = await _owner(client)
    event_id = await _event(client, o)
    await _program(event_id)  # left over from when Marketo was on
    await web_login(browser, "owner@example.com")
    path = f"/admin/events/{event_id}/settings"
    page = await browser.get(path)
    assert 'name="campaign_name" type="text" maxlength="200" value="RSAC-27"' in page.text
    assert " readonly " not in page.text and "SFDC" not in page.text
    r = await browser.post(path, headers={"Origin": ORIGIN},
                           data=_settings_form(page) | {"campaign_name": "Edited"})
    assert r.status_code == 303, r.text
    assert (await _row(event_id)).campaign_name == "Edited"
    page = await browser.get("/admin/events")
    assert '<span class="person-email">Edited</span>' in page.text


async def test_a_duplicate_does_not_inherit_the_program_campaign(
    browser, client, marketo_on  # noqa: F811
):
    o = await _owner(client)
    event_id = await _event(client, o)
    await _program(event_id)
    revision = (await _row(event_id)).configuration_revision
    r = await client.post(
        f"/v1/events/{event_id}/duplicate",
        json={"source_revision": revision, "name": "RSAC 2027", "starts_at": "2027-05-04",
              "campaign_name": "RSAC-28"},
        headers=o,
    )
    assert r.status_code in (200, 201), r.text
    copy = r.json()
    assert copy["campaign_name"] == "RSAC-28"
    row = await _row(copy["id"])
    assert (row.marketo_program_id, row.campaign_name) == (None, "RSAC-28")
    # The portal's duplicate form offers the free-text field, empty.
    await web_login(browser, "owner@example.com")
    page = await browser.get(f"/admin/events/{event_id}/duplicate")
    assert 'name="campaign_name" type="text" maxlength="200" value=""' in page.text
    assert " readonly " not in page.text


async def _check(stub, event_id):
    async with SessionLocal() as db:
        owner = (
            await db.execute(select(User.id).where(User.email == "owner@example.com"))
        ).scalar_one()
    actor = CurrentUser(id=owner, role="owner")
    return actor, lambda: marketo_sync.check_event(
        stub, actor=actor, request_id="t", event_id=uuid.UUID(event_id)
    )


def _conflict_panel(r) -> None:
    """The portal's configuration_changed answer: the 409 conflict panel, not the 422."""
    assert r.status_code == 409, r.status_code
    assert "Someone else changed this event first." in r.text
    assert MESSAGE not in r.text


async def test_a_form_opened_before_the_first_check_gets_the_conflict_panel(
    browser, client, marketo_on, monkeypatch  # noqa: F811
):
    stub = StubMarketoClient()
    monkeypatch.setattr(marketo, "get_marketo_client", lambda: stub)
    o = await _owner(client)
    event_id = await _event(client, o)
    actor, check = await _check(stub, event_id)
    await _settings(actor, uuid.UUID(event_id), program_id=1001,
                    member_status="Visited Booth", dry_run=False, enabled=False)
    await web_login(browser, "owner@example.com")
    path = f"/admin/events/{event_id}/settings"
    page = await browser.get(path)  # free text: no Check yet
    form = _settings_form(page)
    assert form["campaign_name"] == "RSAC-27"
    await check()  # a colleague runs the Check on the Marketo page
    r = await browser.post(path, headers={"Origin": ORIGIN}, data=form | {"location": "Hall D"})
    _conflict_panel(r)
    assert (await _row(event_id)).location is None


async def test_a_renamed_program_on_recheck_gets_the_conflict_panel(
    browser, client, marketo_on, monkeypatch  # noqa: F811
):
    stub = StubMarketoClient()
    monkeypatch.setattr(marketo, "get_marketo_client", lambda: stub)
    o = await _owner(client)
    event_id = await _event(client, o)
    actor, check = await _check(stub, event_id)
    await _settings(actor, uuid.UUID(event_id), program_id=1001,
                    member_status="Visited Booth", dry_run=False, enabled=False)
    await check()
    await web_login(browser, "owner@example.com")
    path = f"/admin/events/{event_id}/settings"
    page = await browser.get(path)
    form = _settings_form(page)
    old = stub.programs[1001].name
    assert form["campaign_name"] == old
    stub.programs[1001] = dataclasses.replace(stub.programs[1001], name=old + "_renamed")
    await check()
    assert (await _row(event_id)).marketo_program_name == old + "_renamed"
    r = await browser.post(path, headers={"Origin": ORIGIN}, data=form | {"location": "Hall D"})
    _conflict_panel(r)
    assert (await _row(event_id)).location is None


async def test_a_check_that_names_the_campaign_moves_the_revision(
    client, marketo_on, monkeypatch  # noqa: F811
):
    stub = StubMarketoClient()
    monkeypatch.setattr(marketo, "get_marketo_client", lambda: stub)
    o = await _owner(client)
    event_id = await _event(client, o)
    actor, check = await _check(stub, event_id)
    await _settings(actor, uuid.UUID(event_id), program_id=1001,
                    member_status="Visited Booth", dry_run=False, enabled=False)
    before = (await client.get(f"/v1/events/{event_id}", headers=o)).json()
    await check()
    after = (await client.get(f"/v1/events/{event_id}", headers=o)).json()
    assert before["campaign_name"] != after["campaign_name"]
    assert after["configuration_revision"] == before["configuration_revision"] + 1


async def test_a_recheck_that_reads_the_same_program_leaves_the_revision(
    client, marketo_on, monkeypatch  # noqa: F811
):
    stub = StubMarketoClient()
    monkeypatch.setattr(marketo, "get_marketo_client", lambda: stub)
    o = await _owner(client)
    event_id = await _event(client, o)
    actor, check = await _check(stub, event_id)
    await _settings(actor, uuid.UUID(event_id), program_id=1001,
                    member_status="Visited Booth", dry_run=False, enabled=False)
    await check()
    first = await _row(event_id)
    await check()
    again = await _row(event_id)
    snapshot = ("marketo_program_name", "marketo_sfdc_campaign_id", "marketo_sfdc_campaign_name")
    assert [getattr(again, c) for c in snapshot] == [getattr(first, c) for c in snapshot]
    assert again.marketo_checked_at > first.marketo_checked_at  # the Check did run
    assert again.configuration_revision == first.configuration_revision


async def test_clearing_the_program_brings_the_stored_text_back(client, marketo_on):  # noqa: F811
    o = await _owner(client)
    event_id = await _event(client, o)
    await _program(event_id)
    assert await _campaigns(client, o, event_id) == {"evt_261118_example_summit"}
    await _sql("UPDATE event SET marketo_program_id = NULL WHERE id = :id",
               id=uuid.UUID(event_id))
    assert await _campaigns(client, o, event_id) == {"RSAC-27"}
    async with SessionLocal() as db:
        assert (await db.get(Event, uuid.UUID(event_id))).campaign_name == "RSAC-27"
