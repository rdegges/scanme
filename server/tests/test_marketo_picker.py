"""Picking the Marketo program from the list, and the program as Check saw it (AI-4169, P11).

No test reaches Marketo: the list is filled from a `StubMarketoClient`, and Check calls the stub
or the live client over httpx.MockTransport. What a pass proves: the event Marketo page lists
the cached programs of the current connection that match a search, newest first and by
channel; a program another event has is named and cannot be saved; the list, the typed id, and
an empty or disabled list each still save a program; an unknown id fails Check with a message
that names it; and the event's program name, type, channel, URL, and SFDC campaign are written
by a passing Check only, cleared by a new program id, and shown on the Marketo page, the event
overview, and the events list. It does not prove that a real Marketo instance numbers its
programs in creation order, or that its program URLs open.
"""

import asyncio
import dataclasses
import re
import uuid

import pytest
from sqlalchemy import func, select

from app.config import settings
from app.core import marketo, marketo_assets, marketo_sync
from app.core.marketo import (
    STUB_PROGRAM_NO_SFDC,
    MarketoError,
    StubMarketoClient,
    connection_fingerprint,
)
from app.database import SessionLocal
from app.deps import CurrentUser
from app.models import Event, MarketoConnection, MarketoProgram, User
from tests.marketo_contract import CHANNEL, DESCRIBE, PROGRAM, TOKEN
from tests.test_marketo_client import Ledger, build, ok, token
from tests.test_marketo_client_assets import channel_entry, passing_describe, program_entry
from tests.test_marketo_controls import _actor, _settings
from tests.test_marketo_sync import _event, _sql
from tests.test_web_auth import ORIGIN, csrf, web_login
from tests.test_web_auth import browser as browser  # noqa: PLC0414 — reused fixture

SUMMIT = "evt_261027_example_summit"  # the stub's program 1001, linked to an SFDC campaign
SNAPSHOT = (
    "marketo_program_name",
    "marketo_program_type",
    "marketo_program_channel",
    "marketo_program_url",
    "marketo_sfdc_campaign_id",
    "marketo_sfdc_campaign_name",
)


@pytest.fixture(autouse=True)
def unpaced(monkeypatch):
    monkeypatch.setattr(marketo_assets, "CALL_SPACING_SECONDS", 0)


@pytest.fixture
def marketo_on(monkeypatch):
    monkeypatch.setattr(settings, "marketo_provider", "stub")
    monkeypatch.setattr(settings, "marketo_base_url", "https://mkto.example")
    monkeypatch.setattr(settings, "marketo_client_id", "scanme-picker-tests")
    monkeypatch.setattr(settings, "marketo_program_folder_ids", "")
    return connection_fingerprint(settings)


class SharedStub(StubMarketoClient):
    async def aclose(self):
        pass


@pytest.fixture
def stub(monkeypatch):
    client = SharedStub()
    monkeypatch.setattr(marketo, "get_marketo_client", lambda: client)
    return client


async def _get(event_id) -> Event:
    async with SessionLocal() as db:
        return await db.get(Event, event_id)


def _snapshot(event: Event) -> tuple:
    return tuple(getattr(event, column) for column in SNAPSHOT)


async def _named_event(owner, fp, name: str) -> uuid.UUID:
    event_id = await _event(owner, fp, enabled=False)
    await _sql("UPDATE event SET name = :n WHERE id = :id", n=name, id=event_id)
    return event_id


async def _picker(event_id, **search) -> marketo_assets.Picker | None:
    async with SessionLocal() as db:
        return await marketo_assets.picker(db, event_id, **search)


async def _web_owner() -> CurrentUser:
    """The owner `web_login` created (`_actor` would create another)."""
    async with SessionLocal() as db:
        owner = (
            await db.execute(select(User.id).where(User.email == "owner@example.com"))
        ).scalar_one()
    return CurrentUser(id=owner, role="owner")


async def _signed_in(browser, fp) -> tuple[uuid.UUID, uuid.UUID]:
    await web_login(browser, "owner@example.com")
    owner = (await _web_owner()).id
    return owner, await _event(owner, fp, enabled=False)


def _revision(page) -> str:
    return re.search(r'name="expected_revision" value="(\d+)"', page.text).group(1)


async def _save(browser, event_id, page, **values):
    body = {
        "csrf_token": csrf(page),
        "expected_revision": _revision(page),
        "program_id": "",
        "member_status": "Visited Booth",
    }
    return await browser.post(
        f"/admin/events/{event_id}/marketo", headers={"Origin": ORIGIN}, data=body | values
    )


async def _check(browser, event_id, page):
    return await browser.post(
        f"/admin/events/{event_id}/marketo/check",
        headers={"Origin": ORIGIN},
        data={"csrf_token": csrf(page), "expected_revision": _revision(page)},
    )


def _options(page) -> list[str]:
    select_ = re.search(r'<select id="program_choice".*?</select>', page.text, re.S).group(0)
    return re.findall(r"<option [^>]*>[^<]*</option>", select_)


def _typed(page) -> str:
    return re.search(r'<input id="program_id"[^>]* value="([^"]*)"', page.text).group(1)


# --- the search ----------------------------------------------------------------------------- #


async def test_the_list_is_newest_first_matches_name_or_id_and_filters_by_channel(marketo_on):
    actor = await _actor()
    event_id = await _event(actor.id, marketo_on, enabled=False)
    stub = StubMarketoClient()
    # A name that `evt_2026` matches only if `_` were a wildcard.
    stub.programs[29900] = dataclasses.replace(stub.programs[29000], id=29900, name="evtX2026")
    assert (await marketo_assets.refresh(stub)).outcome == "complete"

    everything = await _picker(event_id)
    ids = [p.program_id for p in everything.programs]
    assert len(ids) == marketo_assets.PICKER_LIMIT and everything.more
    assert ids == sorted(stub.programs, reverse=True)[: marketo_assets.PICKER_LIMIT]
    assert everything.channels == sorted({p.channel for p in stub.programs.values()})
    assert everything.cached == len(stub.programs) and everything.refreshed_at is not None

    found = await _picker(event_id, q="EXAMPLE_Summit")
    assert [(p.program_id, p.name, p.linked_to) for p in found.programs] == [
        (1001, SUMMIT, None)
    ]
    assert not found.more
    assert [p.program_id for p in (await _picker(event_id, q="1234")).programs] == [1234]
    meetups = await _picker(event_id, q="evt_2026")
    assert {p.name for p in meetups.programs} == {f"evt_2026_meetup_{i}" for i in range(1, 5)}
    for literal in ("%", "evt%", "\\"):
        assert (await _picker(event_id, q=literal)).programs == []
    assert (await _picker(event_id, q="99999999999")).programs == []  # past INTEGER: no error

    webinars = await _picker(event_id, channel="Webinar")
    assert webinars.programs and {p.channel for p in webinars.programs} == {"Webinar"}
    assert (await _picker(event_id, q="1001", channel="Webinar")).programs == []


async def test_only_the_current_connections_programs_are_listed(marketo_on):
    actor = await _actor()
    event_id = await _event(actor.id, marketo_on, enabled=False)
    assert await _picker(event_id) == marketo_assets.Picker([], False, [], 0, None)
    async with SessionLocal() as db, db.begin():
        other = MarketoConnection(connection_fp="another-instance")
        db.add(other)
        await db.flush()
        db.add(
            MarketoProgram(
                connection_id=other.id, program_id=55, name="evt_other_instance", type="Event",
                channel="Events", folder_id=1, fetched_at=func.now(),
            )
        )
    await marketo_assets.refresh(StubMarketoClient())
    assert (await _picker(event_id, q="other_instance")).programs == []
    assert (await _picker(event_id, q="1001")).programs  # the current connection's list


async def test_with_marketo_disabled_there_is_no_list(browser):
    await web_login(browser, "owner@example.com")
    event_id = await _event((await _web_owner()).id, "unused", enabled=False)
    assert await _picker(event_id) is None
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    assert page.status_code == 200
    assert 'id="program-search"' not in page.text and 'id="program_choice"' not in page.text
    assert "The Marketo program’s numeric id." in page.text
    r = await _save(browser, event_id, page, program_id="4821")
    assert r.status_code == 303, r.text
    assert (await _get(event_id)).marketo_program_id == 4821


# --- linked programs ------------------------------------------------------------------------ #


async def test_a_program_another_event_has_is_named_and_cannot_be_saved(browser, marketo_on):
    owner, event_id = await _signed_in(browser, marketo_on)
    actor = await _web_owner()
    other = await _named_event(owner, marketo_on, "Example Summit Booth")
    await _settings(actor, other, program_id=1001, member_status="Visited Booth")
    await marketo_assets.refresh(StubMarketoClient())

    [listed] = (await _picker(event_id, q=SUMMIT)).programs
    assert listed.linked_to == "Example Summit Booth"
    [own] = (await _picker(other, q=SUMMIT)).programs  # its own event may keep it
    assert own.linked_to is None

    page = await browser.get(f"/admin/events/{event_id}/marketo?q=summit")
    [option] = [o for o in _options(page) if 'value="1001"' in o]
    assert "disabled" in option and "linked to Example Summit Booth" in option
    refusal = (
        "Program 1001 is already linked to the event “Example Summit Booth”. One Marketo "
        "program belongs to one event."
    )
    for values in ({"program_choice": "1001"}, {"program_id": "1001"}):  # forged, or typed
        r = await _save(browser, event_id, page, **values)
        assert r.status_code == 422 and refusal in r.text
    assert (await _get(event_id)).marketo_program_id is None
    with pytest.raises(marketo_sync.MarketoSettingsInvalid, match="Example Summit Booth"):
        await _settings(actor, event_id, program_id=1001, member_status="Visited Booth")

    # The event that has it saves its other settings as before, and gives it up with a new id.
    await _settings(actor, other, dry_run=True)
    await _settings(actor, other, program_id=1234)
    await _settings(actor, event_id, program_id=1001, member_status="Visited Booth")
    assert (await _get(event_id)).marketo_program_id == 1001


async def test_two_saves_that_pick_one_program_take_turns(marketo_on):
    actor = await _actor()
    first = await _named_event(actor.id, marketo_on, "First Booth")
    second = await _named_event(actor.id, marketo_on, "Second Booth")

    async def save(event_id, db):
        return await marketo_sync.set_marketo_settings(
            db, actor=actor, request_id="t", event_id=event_id, program_id=1001,
            member_status="Visited Booth", hot_member_status=None, dry_run=False,
            enabled=False,
        )

    async def save_second():
        async with SessionLocal() as db, db.begin():
            await save(second, db)

    async with SessionLocal() as db, db.begin():
        await save(first, db)
        racer = asyncio.create_task(save_second())
        await asyncio.sleep(0.5)
        assert not racer.done()  # it waits for the first save's transaction
    with pytest.raises(marketo_sync.MarketoSettingsInvalid, match="First Booth"):
        await racer
    assert (await _get(second)).marketo_program_id is None


# --- the list, the typed id, and an empty list ---------------------------------------------- #


async def test_the_list_saves_a_program_and_a_new_typed_id_replaces_it(browser, marketo_on):
    _, event_id = await _signed_in(browser, marketo_on)
    await marketo_assets.refresh(StubMarketoClient())
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    assert 'id="program-search"' in page.text and "50 newest matches" in page.text

    page = await browser.get(f"/admin/events/{event_id}/marketo?q=workshop")
    assert [o for o in _options(page) if "selected" in o] == []
    r = await _save(browser, event_id, page, program_choice="1234")
    assert r.status_code == 303, r.text
    assert (await _get(event_id)).marketo_program_id == 1234
    page = await browser.get(f"/admin/events/{event_id}/marketo?q=workshop")
    [chosen] = [o for o in _options(page) if "selected" in o]
    assert 'value="1234"' in chosen and _typed(page) == ""

    r = await _save(browser, event_id, page, program_choice="1234", program_id=" 77 ")
    assert r.status_code == 303, r.text
    assert (await _get(event_id)).marketo_program_id == 77
    page = await browser.get(f"/admin/events/{event_id}/marketo")  # 77 is not among the newest
    assert _typed(page) == "77" and [o for o in _options(page) if "selected" in o] == []
    page = await browser.get(f"/admin/events/{event_id}/marketo?q=expo")
    assert _typed(page) == "" and 'value="77" selected' in page.text

    # Neither: the program is cleared, as an empty typed id always did.
    r = await _save(browser, event_id, page, program_choice="", program_id="")
    assert r.status_code == 303, r.text
    assert (await _get(event_id)).marketo_program_id is None


async def _saved_77(browser, marketo_on):
    """Program 77 saved, and the page opened on a search that does not list it, so the typed
    box holds 77 while the admin picks from the list."""
    _, event_id = await _signed_in(browser, marketo_on)
    await marketo_assets.refresh(StubMarketoClient())
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    assert (await _save(browser, event_id, page, program_id="77")).status_code == 303
    page = await browser.get(f"/admin/events/{event_id}/marketo?q=summit")
    assert _typed(page) == "77" and not [o for o in _options(page) if 'value="77"' in o]
    return event_id, page


async def test_a_list_pick_beside_the_saved_typed_id_is_the_change(browser, marketo_on):
    event_id, page = await _saved_77(browser, marketo_on)
    r = await _save(browser, event_id, page, program_id="77", program_choice="1001")
    assert r.status_code == 303, r.text
    assert (await _get(event_id)).marketo_program_id == 1001


async def test_a_typed_id_and_a_list_pick_that_both_change_the_program_are_refused(
    browser, marketo_on
):
    event_id, page = await _saved_77(browser, marketo_on)
    before = await _get(event_id)
    r = await _save(browser, event_id, page, program_id="5000", program_choice="1001")
    assert r.status_code == 422
    assert (
        "The typed program id 5000 and the program chosen in the list (1001) differ. Clear one "
        "of them, then save again."
    ) in r.text
    after = await _get(event_id)
    assert after.marketo_program_id == 77
    assert after.configuration_revision == before.configuration_revision


async def test_a_refused_save_shows_the_entry_where_it_was_made(browser, marketo_on):
    _, event_id = await _signed_in(browser, marketo_on)
    await marketo_assets.refresh(StubMarketoClient())
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    newest = max(StubMarketoClient().programs)
    r = await _save(browser, event_id, page, program_choice=str(newest), member_status="x" * 81)
    assert r.status_code == 422
    assert _typed(r) == "" and f'value="{newest}" selected' in r.text
    r = await _save(browser, event_id, page, program_id="abc")
    assert r.status_code == 422 and _typed(r) == "abc"


async def test_with_an_empty_list_the_typed_id_is_the_way_in(browser, marketo_on):
    _, event_id = await _signed_in(browser, marketo_on)
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    assert "The Marketo program list is empty until its first refresh" in page.text
    assert 'id="program_choice"' not in page.text
    r = await _save(browser, event_id, page, program_id="1001")
    assert r.status_code == 303, r.text
    assert (await _get(event_id)).marketo_program_id == 1001


# --- Check: an unknown id, and the program as Check saw it ---------------------------------- #


async def test_an_unknown_program_id_fails_check_with_a_message_that_names_it(
    browser, marketo_on, stub
):
    _, event_id = await _signed_in(browser, marketo_on)
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    await _save(browser, event_id, page, program_id="999999")
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    r = await _check(browser, event_id, page)
    assert r.headers["location"].endswith("check_failed=marketo-program_not_found#check")
    page = await browser.get(r.headers["location"])
    assert (
        "Check failed: Marketo has no program 999999, or these credentials cannot read it. "
        "Check the program id."
    ) in page.text
    event = await _get(event_id)
    assert event.marketo_checked_at is None and _snapshot(event) == (None,) * 6
    assert stub.calls == ["check"]
    with pytest.raises(MarketoError) as caught:
        await StubMarketoClient().check(999999, "Visited Booth")
    assert caught.value.code == "program_not_found"


async def test_a_passing_check_writes_what_it_saw_and_shows_it_on_three_pages(
    browser, marketo_on, stub
):
    _, event_id = await _signed_in(browser, marketo_on)
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    await _save(browser, event_id, page, program_id="1001")
    event = await _get(event_id)
    assert _snapshot(event) == (None,) * 6  # saved, not checked: nothing seen yet
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    assert "as the last passing Check read it" not in page.text
    r = await _check(browser, event_id, page)
    assert r.headers["location"].endswith("checked=1#check")
    seen = stub.programs[1001]
    assert _snapshot(await _get(event_id)) == (
        SUMMIT, "Event", "Events", seen.url, seen.sfdc_id, SUMMIT
    )
    label = f"Visited Booth in {SUMMIT} (1001)"
    page = await browser.get(r.headers["location"])
    assert label in page.text and f'href="{seen.url}"' in page.text
    assert f"{SUMMIT} ({seen.sfdc_id})" in page.text
    assert "None linked in Marketo yet" not in page.text
    overview = await browser.get(f"/admin/events/{event_id}")
    assert f'<a href="/admin/events/{event_id}/marketo">{label}</a>' in overview.text
    listed = await browser.get("/admin/events")
    assert f"Marketo: {label}" in listed.text

    # The nightly refresh dropping the program from the list keeps the event's name.
    gone = StubMarketoClient()
    del gone.programs[1001]
    gone.folders = [n for n in gone.folders if (n.type, n.id) != ("Program", 1001)]
    assert (await marketo_assets.refresh(gone)).outcome == "complete"
    async with SessionLocal() as db:
        assert (
            await db.execute(select(MarketoProgram).where(MarketoProgram.program_id == 1001))
        ).first() is None
    assert f"Marketo: {label}" in (await browser.get("/admin/events")).text


async def test_a_program_with_no_sfdc_campaign_says_so(browser, marketo_on, stub):
    _, event_id = await _signed_in(browser, marketo_on)
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    await _save(browser, event_id, page, program_id=str(STUB_PROGRAM_NO_SFDC),
                member_status="Attended")
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    await _check(browser, event_id, page)
    event = await _get(event_id)
    assert (event.marketo_sfdc_campaign_id, event.marketo_sfdc_campaign_name) == (None, None)
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    sfdc = re.search(r"<dt>SFDC campaign</dt><dd>(.*?)</dd>", page.text).group(1)
    assert sfdc == "None linked in Marketo yet"


async def test_the_snapshot_follows_the_program_id_a_to_b_to_a(marketo_on):
    actor = await _actor()
    event_id = await _event(actor.id, marketo_on, enabled=False)
    stub = StubMarketoClient()

    async def check():
        await marketo_sync.check_event(stub, actor=actor, request_id="t", event_id=event_id)
        return _snapshot(await _get(event_id))

    await _settings(actor, event_id, program_id=1001, member_status="Visited Booth")
    first = await check()
    assert first[0] == SUMMIT
    # A new status keeps the program's snapshot; it is still that program.
    await _settings(actor, event_id, member_status="Attended")
    assert _snapshot(await _get(event_id)) == first
    await _settings(actor, event_id, program_id=1234)
    assert _snapshot(await _get(event_id)) == (None,) * 6
    assert (await check())[0] == "evt_260922_example_workshop"
    await _settings(actor, event_id, program_id=1001)
    assert _snapshot(await _get(event_id)) == (None,) * 6
    assert await check() == first

    # A failed Check stores nothing, so the last snapshot stays.
    stub.fail_next("check", MarketoError("606"))
    with pytest.raises(MarketoError):
        await check()
    assert _snapshot(await _get(event_id)) == first

    # Marketo renamed the program: the next passing Check stores the new name.
    stub.programs[1001] = dataclasses.replace(stub.programs[1001], name="evt_renamed")
    assert (await check())[0] == "evt_renamed"


async def test_a_check_whose_program_answer_does_not_parse_stores_no_name(marketo_on):
    class Unparsed(StubMarketoClient):
        async def check(self, program_id, status_name):
            checked = await super().check(program_id, status_name)
            return dataclasses.replace(checked, program=None)

    actor = await _actor()
    event_id = await _event(actor.id, marketo_on, enabled=False)
    await _settings(actor, event_id, program_id=1001, member_status="Visited Booth")
    await marketo_sync.check_event(
        StubMarketoClient(), actor=actor, request_id="t", event_id=event_id
    )
    await marketo_sync.check_event(Unparsed(), actor=actor, request_id="t", event_id=event_id)
    event = await _get(event_id)
    assert event.marketo_checked_at is not None and _snapshot(event) == (None,) * 6


@pytest.mark.parametrize("sfdc", [True, False], ids=["linked", "no-sfdc"])
async def test_the_live_check_writes_the_snapshot(marketo_on, sfdc):
    ledger = Ledger()
    ledger.expect(TOKEN, token())
    override = {} if sfdc else {"sfdcId": None, "sfdcName": None}
    entry = program_entry(1001, name="evt_261118_example_latam_summit", **override)
    ledger.expect(PROGRAM, ok([entry]), program_id=1001)
    ledger.expect(CHANNEL, ok([channel_entry("Events")]))
    ledger.expect(DESCRIBE, passing_describe())
    live, _ = build(ledger)
    actor = await _actor()
    event_id = await _event(actor.id, marketo_on, enabled=False)
    await _settings(actor, event_id, program_id=1001, member_status="Visited Booth")
    await marketo_sync.check_event(live, actor=actor, request_id="t", event_id=event_id)
    await live.aclose()
    ledger.verify()
    assert _snapshot(await _get(event_id)) == (
        "evt_261118_example_latam_summit",
        "Event",
        "Events",
        "https://app.marketo.example/#PG1001A1",
        "701000000000000AAA" if sfdc else None,
        "Example Campaign" if sfdc else None,
    )


async def test_names_are_escaped_and_only_a_web_address_is_linked(browser, marketo_on):
    owner, event_id = await _signed_in(browser, marketo_on)
    await _sql(
        "UPDATE event SET marketo_program_id = 5, marketo_member_status = 'Visited Booth', "
        "marketo_program_name = '<b>evt</b>', marketo_program_url = 'javascript:alert(1)' "
        "WHERE id = :id",
        id=event_id,
    )
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    assert "Visited Booth in &lt;b&gt;evt&lt;/b&gt; (5)" in page.text
    assert "<b>evt</b>" not in page.text and "javascript:" not in page.text
    assert "Open in Marketo" not in page.text
    for path in (f"/admin/events/{event_id}", "/admin/events"):
        shown = await browser.get(path)
        assert "&lt;b&gt;evt&lt;/b&gt;" in shown.text and "<b>evt</b>" not in shown.text


async def test_an_event_with_no_snapshot_shows_no_marketo_line(browser, marketo_on):
    owner, event_id = await _signed_in(browser, marketo_on)
    await _sql(
        "UPDATE event SET marketo_program_id = 1001, marketo_member_status = 'Visited Booth' "
        "WHERE id = :id",
        id=event_id,
    )
    assert "Marketo: " not in (await browser.get(f"/admin/events/{event_id}")).text
    assert "Marketo: " not in (await browser.get("/admin/events")).text


async def test_with_the_live_provider_the_page_lists_that_connections_programs(
    browser, monkeypatch
):
    monkeypatch.setattr(settings, "marketo_provider", "live")
    monkeypatch.setattr(settings, "marketo_base_url", "https://123-ABC-456.mktorest.com")
    monkeypatch.setattr(settings, "marketo_client_id", "scanme-picker-live")
    monkeypatch.setattr(settings, "marketo_client_secret", "sentinel-secret")
    fp = connection_fingerprint(settings)
    _, event_id = await _signed_in(browser, fp)
    async with SessionLocal() as db, db.begin():
        connection = await marketo_sync.register_connection(db)
        db.add(
            MarketoProgram(
                connection_id=connection.id, program_id=4821, name="evt_261118_live_listed",
                type="Event", channel="Events", folder_id=9, fetched_at=func.now(),
            )
        )
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    assert "evt_261118_live_listed (4821) · Events" in page.text
