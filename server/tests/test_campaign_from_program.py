"""The campaign comes from the Marketo program (AI-4170, P15).

No test reaches Marketo: the program snapshot is written directly, or by a Check against the
`StubMarketoClient`. What a pass proves: with Marketo on and a program whose Check passed, every
event response, the JSON export, the events list, and the settings form give the program's name
as the campaign, and the stored text stays in its column; a program with no passing Check yet,
and `MARKETO_PROVIDER=disabled`, keep the stored text; a PATCH that leaves `campaign_name` out
(what the phone sends unless the admin changed it) or repeats the shown campaign is a 200, and
any other campaign is a 422 that changes nothing; the SFDC campaign shows only when Marketo
linked one and its name differs. It does not prove that a real Marketo program and its SFDC
campaign keep matching names.
"""

import re
import uuid

import pytest
from sqlalchemy import func, select

from app.config import settings
from app.core import events as configuration
from app.core import marketo, marketo_sync
from app.core.marketo import STUB_PROGRAM_NO_SFDC, StubMarketoClient
from app.database import SessionLocal
from app.deps import CurrentUser
from app.models import AdminActivity, Event, User
from tests.helpers import auth, create_event, otp_login
from tests.test_marketo_controls import _settings
from tests.test_marketo_sync import _sql
from tests.test_web_auth import ORIGIN, csrf, web_login
from tests.test_web_auth import browser as browser  # noqa: PLC0414 — reused fixture

PROGRAM = "evt_261118_example_summit"
SFDC_ID = "701000000000004821"
SFDC_NAME = "261118 evt_example_summit"  # linked, with the numeric prefix Marketo can add
MESSAGE = "The campaign comes from the Marketo program."


@pytest.fixture
def marketo_on(monkeypatch):
    monkeypatch.setattr(settings, "marketo_provider", "stub")
    monkeypatch.setattr(settings, "marketo_base_url", "https://mkto.example")
    monkeypatch.setattr(settings, "marketo_client_id", "scanme-campaign-tests")


async def _owner(client) -> dict:
    return auth((await otp_login(client, "owner@example.com"))["access_token"])


async def _event(client, headers, *, campaign="RSAC-27") -> str:
    token = headers["Authorization"].removeprefix("Bearer ")
    event_id = (await create_event(client, token))["id"]
    r = await client.patch(f"/v1/events/{event_id}", json={"campaign_name": campaign},
                           headers=headers)
    assert r.status_code == 200, r.text
    return event_id


async def _program(event_id, *, name=PROGRAM, sfdc_id=SFDC_ID, sfdc_name=SFDC_NAME):
    """A program set on the event, as a passing Check stores it (name None: not Checked yet)."""
    await _sql(
        "UPDATE event SET marketo_program_id = 4821, marketo_program_name = :name, "
        "marketo_sfdc_campaign_id = :sid, marketo_sfdc_campaign_name = :sname WHERE id = :id",
        name=name, sid=sfdc_id, sname=sfdc_name, id=uuid.UUID(event_id),
    )


async def _row(event_id) -> Event:
    async with SessionLocal() as db:
        return await db.get(Event, uuid.UUID(event_id))


async def _updates() -> int:
    async with SessionLocal() as db:
        return (
            await db.execute(
                select(func.count()).where(AdminActivity.action == "event.updated")
            )
        ).scalar_one()


async def _campaigns(client, headers, event_id) -> set:
    """`campaign_name` from every event response: detail, list, and a PATCH reply."""
    detail = (await client.get(f"/v1/events/{event_id}", headers=headers)).json()
    listed = [e for e in (await client.get("/v1/events", headers=headers)).json()
              if e["id"] == event_id]
    patched = (await client.patch(f"/v1/events/{event_id}", json={}, headers=headers)).json()
    return {detail["campaign_name"], listed[0]["campaign_name"], patched["campaign_name"]}


async def _envelope(client, headers, event_id) -> dict:
    r = await client.get(f"/v1/events/{event_id}/export?format=json", headers=headers)
    assert r.status_code == 200, r.text
    return {k: v for k, v in r.json().items() if k != "leads"}


async def test_the_checked_program_name_beats_the_stored_text(client, marketo_on):
    o = await _owner(client)
    event_id = await _event(client, o)
    await _program(event_id)
    assert await _campaigns(client, o, event_id) == {PROGRAM}
    assert (await _row(event_id)).campaign_name == "RSAC-27"  # kept, not overwritten


async def test_a_program_with_no_passing_check_keeps_the_stored_text(client, marketo_on):
    o = await _owner(client)
    event_id = await _event(client, o)
    await _program(event_id, name=None, sfdc_id=None, sfdc_name=None)
    assert await _campaigns(client, o, event_id) == {"RSAC-27"}
    # No name to derive from, so the free text is still the admin's to edit.
    r = await client.patch(f"/v1/events/{event_id}", json={"campaign_name": "RSAC-28"},
                           headers=o)
    assert r.status_code == 200 and r.json()["campaign_name"] == "RSAC-28"


async def test_an_ios_edit_of_other_fields_with_campaign_name_unset_is_200(client, marketo_on):
    """The phone's EventPatch encodes campaignName only when the admin changed it (BDFL M16)."""
    o = await _owner(client)
    event_id = await _event(client, o)
    await _program(event_id)
    before = await _updates()
    r = await client.patch(
        f"/v1/events/{event_id}", json={"location": "Moscone West", "name": "RSAC 2027"},
        headers=o,
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["location"], body["name"], body["campaign_name"]) == (
        "Moscone West", "RSAC 2027", PROGRAM
    )
    assert await _updates() == before + 1


async def test_sending_back_the_shown_campaign_changes_nothing(client, marketo_on):
    o = await _owner(client)
    event_id = await _event(client, o)
    await _program(event_id)
    revision = (await _row(event_id)).configuration_revision
    before = await _updates()
    for value in (PROGRAM, f"  {PROGRAM} "):
        r = await client.patch(f"/v1/events/{event_id}", json={"campaign_name": value},
                               headers=o)
        assert r.status_code == 200, r.text
        assert r.json()["campaign_name"] == PROGRAM
    row = await _row(event_id)
    assert (row.campaign_name, row.configuration_revision) == ("RSAC-27", revision)
    assert await _updates() == before
    # With another field it saves that field only.
    r = await client.patch(
        f"/v1/events/{event_id}", json={"campaign_name": PROGRAM, "location": "Hall D"}, headers=o
    )
    assert r.status_code == 200 and r.json()["location"] == "Hall D"
    assert (await _row(event_id)).campaign_name == "RSAC-27"


async def test_a_changed_campaign_is_422_and_changes_nothing(client, marketo_on):
    o = await _owner(client)
    event_id = await _event(client, o)
    await _program(event_id)
    revision = (await _row(event_id)).configuration_revision
    for body in (
        {"campaign_name": "Something else"},
        {"campaign_name": None},
        {"campaign_name": "", "location": "Hall D"},
        {"campaign_name": "RSAC-27"},  # the stored text is not the campaign now either
    ):
        r = await client.patch(f"/v1/events/{event_id}", json=body, headers=o)
        assert r.status_code == 422 and r.json()["detail"] == MESSAGE, (body, r.text)
    row = await _row(event_id)
    assert (row.campaign_name, row.location, row.configuration_revision) == (
        "RSAC-27", None, revision
    )


async def test_with_marketo_disabled_the_stored_text_is_the_campaign(client, monkeypatch):
    monkeypatch.setattr(settings, "marketo_provider", "disabled")
    o = await _owner(client)
    event_id = await _event(client, o)
    await _program(event_id)  # left over from when Marketo was on
    assert await _campaigns(client, o, event_id) == {"RSAC-27"}
    r = await client.patch(f"/v1/events/{event_id}", json={"campaign_name": "Free text"},
                           headers=o)
    assert r.status_code == 200 and r.json()["campaign_name"] == "Free text"
    assert (await _envelope(client, o, event_id))["campaign_name"] == "Free text"


async def test_with_marketo_disabled_the_export_reports_no_leftover_program(
    client, monkeypatch
):
    monkeypatch.setattr(settings, "marketo_provider", "disabled")
    o = await _owner(client)
    event_id = await _event(client, o)
    await _program(event_id)  # program and snapshot left over from an earlier setup
    envelope = await _envelope(client, o, event_id)
    assert {k: envelope[k] for k in (
        "campaign_name", "marketo_program_id", "marketo_program_name", "sfdc_campaign_id"
    )} == {
        "campaign_name": "RSAC-27",
        "marketo_program_id": None,
        "marketo_program_name": None,
        "sfdc_campaign_id": None,
    }


async def test_the_campaign_follows_the_provider_on_off_on(client, monkeypatch):
    o = await _owner(client)
    event_id = await _event(client, o)
    await _program(event_id)
    seen = []
    for provider in ("stub", "disabled", "stub"):
        monkeypatch.setattr(settings, "marketo_provider", provider)
        seen.append(await _campaigns(client, o, event_id))
    assert seen == [{PROGRAM}, {"RSAC-27"}, {PROGRAM}]


async def test_the_json_export_names_the_program_and_its_sfdc_campaign(client, marketo_on):
    o = await _owner(client)
    event_id = await _event(client, o)
    plain = await _envelope(client, o, event_id)
    assert (plain["campaign_name"], plain["marketo_program_id"], plain["marketo_program_name"],
            plain["sfdc_campaign_id"]) == ("RSAC-27", None, None, None)
    await _program(event_id)
    assert await _envelope(client, o, event_id) == {
        "event_id": event_id,
        "event_name": "RSAC 2026",
        "campaign_name": PROGRAM,
        "event_description": None,
        "marketo_program_id": 4821,
        "marketo_program_name": PROGRAM,
        "sfdc_campaign_id": SFDC_ID,
        "count": 0,
    }
    # Not linked to an SFDC campaign yet: the id is null, never a guess.
    await _program(event_id, sfdc_id=None, sfdc_name=None)
    assert (await _envelope(client, o, event_id))["sfdc_campaign_id"] is None


async def test_the_csv_export_has_no_campaign_and_does_not_change(client, marketo_on):
    o = await _owner(client)
    event_id = await _event(client, o)
    path = f"/v1/events/{event_id}/export?format=csv"
    before = (await client.get(path, headers=o)).content
    await _program(event_id)
    assert (await client.get(path, headers=o)).content == before
    assert b"RSAC-27" not in before and PROGRAM.encode() not in before


def test_the_sfdc_campaign_shows_only_when_linked_and_named_differently(monkeypatch):
    monkeypatch.setattr(settings, "marketo_provider", "stub")

    def event(**values) -> Event:
        base = {"campaign_name": "RSAC-27", "marketo_program_id": 4821,
                "marketo_program_name": PROGRAM, "marketo_sfdc_campaign_id": SFDC_ID,
                "marketo_sfdc_campaign_name": SFDC_NAME}
        return Event(**(base | values))

    assert configuration.sfdc_campaign_name(event()) == SFDC_NAME
    assert configuration.sfdc_campaign_name(event(marketo_sfdc_campaign_name=PROGRAM)) is None
    assert configuration.sfdc_campaign_name(event(marketo_sfdc_campaign_id=None)) is None
    assert configuration.sfdc_campaign_name(event(marketo_sfdc_campaign_name=None)) is None
    assert configuration.sfdc_campaign_name(event(marketo_program_name=None)) is None
    monkeypatch.setattr(settings, "marketo_provider", "disabled")
    assert configuration.sfdc_campaign_name(event()) is None
    assert configuration.campaign_for(event()) == "RSAC-27"


def _settings_form(page) -> dict:
    return {
        "csrf_token": csrf(page),
        "expected_revision": _hidden(page, "expected_revision"),
        "name": "RSAC 2026",
        "starts_at": "2026-05-04",
        "ends_at": "2026-05-07",
        "timezone": "America/Los_Angeles",
        "location": "",
        "description": "",
        "campaign_name": _value(page, "campaign_name"),
        "leaderboard_enabled": "on",
        "action": "save",
    }


def _hidden(page, name) -> str:
    return re.search(rf'name="{name}" value="([^"]*)"', page.text).group(1)


def _value(page, name) -> str:
    return re.search(rf'name="{name}" type="text"[^>]* value="([^"]*)"', page.text).group(1)


async def test_the_settings_form_shows_the_program_campaign_read_only(
    browser, client, marketo_on
):
    o = await _owner(client)
    event_id = await _event(client, o)
    await _program(event_id)
    await web_login(browser, "owner@example.com")
    path = f"/admin/events/{event_id}/settings"
    page = await browser.get(path)
    assert f'name="campaign_name" type="text" value="{PROGRAM}" readonly' in page.text
    assert f"SFDC campaign: {SFDC_NAME}." in page.text
    assert f'href="/admin/events/{event_id}/marketo"' in page.text

    # Saving another field posts the shown campaign back: saved, and the stored text is kept.
    r = await browser.post(path, headers={"Origin": ORIGIN},
                           data=_settings_form(page) | {"location": "Hall D"})
    assert r.status_code == 303, r.text
    row = await _row(event_id)
    assert (row.location, row.campaign_name) == ("Hall D", "RSAC-27")

    # A replayed or edited form with another campaign is refused with the sentence.
    page = await browser.get(path)
    r = await browser.post(path, headers={"Origin": ORIGIN},
                           data=_settings_form(page) | {"campaign_name": "Edited"})
    assert r.status_code == 422 and MESSAGE in r.text
    assert (await _row(event_id)).campaign_name == "RSAC-27"


async def test_the_form_never_implies_an_sfdc_campaign_that_is_not_linked(
    browser, client, marketo_on
):
    o = await _owner(client)
    event_id = await _event(client, o)
    await web_login(browser, "owner@example.com")
    path = f"/admin/events/{event_id}/settings"
    await _program(event_id, sfdc_id=None, sfdc_name=None)
    page = await browser.get(path)
    assert "No SFDC campaign is linked to the program in Marketo yet." in page.text
    assert "SFDC campaign:" not in page.text
    await _program(event_id, sfdc_name=PROGRAM)  # linked, same name: nothing to add
    page = await browser.get(path)
    assert "SFDC campaign" not in page.text
    # No passing Check yet: the free-text field, as before.
    await _program(event_id, name=None, sfdc_id=None, sfdc_name=None)
    page = await browser.get(path)
    assert 'name="campaign_name" type="text" maxlength="200" value="RSAC-27"' in page.text
    assert " readonly " not in page.text


async def test_the_events_list_shows_the_campaign_and_a_different_sfdc_name(
    browser, client, marketo_on
):
    o = await _owner(client)
    event_id = await _event(client, o)
    await web_login(browser, "owner@example.com")
    await _program(event_id)
    page = await browser.get("/admin/events")
    assert f'<span class="person-email">{PROGRAM} · SFDC: {SFDC_NAME}</span>' in page.text
    assert "RSAC-27" not in page.text
    await _program(event_id, sfdc_id=None, sfdc_name=None)
    page = await browser.get("/admin/events")
    assert f'<span class="person-email">{PROGRAM}</span>' in page.text and "SFDC" not in page.text


async def test_a_stub_check_makes_the_program_the_campaign(client, marketo_on, monkeypatch):
    stub = StubMarketoClient()
    monkeypatch.setattr(marketo, "get_marketo_client", lambda: stub)
    o = await _owner(client)
    event_id = await _event(client, o)
    async with SessionLocal() as db:
        owner = (
            await db.execute(select(User.id).where(User.email == "owner@example.com"))
        ).scalar_one()
    actor = CurrentUser(id=owner, role="owner")
    for program_id, sfdc in ((1001, True), (STUB_PROGRAM_NO_SFDC, False)):
        await _settings(actor, uuid.UUID(event_id), program_id=program_id,
                        member_status="Visited Booth", dry_run=False, enabled=False)
        assert await _campaigns(client, o, event_id) == {"RSAC-27"}  # saved, not checked
        await marketo_sync.check_event(stub, actor=actor, request_id="t",
                                       event_id=uuid.UUID(event_id))
        name = stub.programs[program_id].name
        assert await _campaigns(client, o, event_id) == {name}
        envelope = await _envelope(client, o, event_id)
        assert (envelope["marketo_program_name"], envelope["sfdc_campaign_id"] is not None) == (
            name, sfdc
        )
