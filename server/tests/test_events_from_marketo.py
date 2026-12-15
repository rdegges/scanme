"""Create a scanme event from a Marketo program (AI-4177, P16), and one program per event.

No test reaches Marketo: the program list is filled from a `StubMarketoClient`, and nothing on
these pages builds a client. What a pass proves: New from Marketo lists only the programs a
refresh kept from the configured folders that no event has (archived events included). It lists
nothing while the folder setting differs from the list's, and nothing older than a refresh that
is under way or stopped. One click opens the New event form with the program's name and the
program, and blank dates. Saving creates the event and its Marketo settings in one transaction
and lands on the Marketo page to run Check. A program that another event has refuses the create
with a 409 that links that event, and the settings save with a 422 that names it. This holds
when two saves race as well (real concurrent sessions, so the unique index refuses the second).
With Marketo disabled none of this exists. It does not prove that a real Marketo instance sends
no dates for event programs.
"""

import asyncio
import re
import uuid

import httpx
import pytest
from sqlalchemy import func, select, text

from app.config import settings
from app.core import events, marketo, marketo_assets, marketo_sync
from app.core.marketo import (
    STUB_EVENTS_FOLDER,
    STUB_PROGRAM_NO_SFDC,
    MarketoError,
    StubMarketoClient,
)
from app.database import SessionLocal
from app.models import AdminActivity, Event, MarketoProgram, User
from tests.helpers import auth, otp_login
from tests.test_marketo_controls import _actor, _settings
from tests.test_marketo_picker import _get, _named_event, _web_owner, unpaced  # noqa: F401
from tests.test_marketo_picker import marketo_on as marketo_on  # noqa: PLC0414
from tests.test_marketo_sync import _sql
from tests.test_web_auth import ORIGIN, HiddenInputs, csrf, web_login
from tests.test_web_auth import browser as browser  # noqa: PLC0414 — reused fixture

MEETUP = "evt_261030_partner_meetup"  # STUB_PROGRAM_NO_SFDC, in the events folder
SUMMIT = "evt_261027_example_summit"  # 1001, in the events folder
DATES = {"starts_at": "2026-10-30", "ends_at": "", "timezone": "UTC"}


@pytest.fixture
def no_client(monkeypatch):
    """Nothing here may call Marketo: building a client fails the test."""

    def refuse():
        raise AssertionError("New from Marketo built a Marketo client")

    monkeypatch.setattr(marketo, "get_marketo_client", refuse)


@pytest.fixture
async def listed(marketo_on, monkeypatch, no_client):
    """A program list refreshed from the stub's events folder only."""
    monkeypatch.setattr(settings, "marketo_program_folder_ids", str(STUB_EVENTS_FOLDER))
    assert (await marketo_assets.refresh(StubMarketoClient())).outcome == "complete"
    return marketo_on


def _create_links(page) -> list[int]:
    return [int(n) for n in re.findall(r'href="/admin/events/new\?program=(\d+)"', page.text)]


async def _form(browser, program_id) -> httpx.Response:
    return await browser.get("/admin/events/new", params={"program": str(program_id)})


async def _create(browser, form: httpx.Response, **values) -> httpx.Response:
    hidden = HiddenInputs(form.text).values
    body = hidden | {"name": re.search(r'id="name" name="name"[^>]*value="([^"]*)"', form.text)[1]}
    return await browser.post(
        "/admin/events/new", headers={"Origin": ORIGIN}, data=body | DATES | values
    )


async def _events_with(program_id) -> list[uuid.UUID]:
    async with SessionLocal() as db:
        return list(
            (await db.execute(select(Event.id).where(Event.marketo_program_id == program_id)))
            .scalars()
        )


async def _event_count() -> int:
    async with SessionLocal() as db:
        return (await db.execute(select(func.count()).select_from(Event))).scalar_one()


# --- the list ------------------------------------------------------------------------------- #


async def test_the_list_holds_only_listed_programs_from_the_folders_that_no_event_has(
    browser, listed, monkeypatch
):
    await web_login(browser, "owner@example.com")
    actor = await _web_owner()
    await _settings(actor, await _named_event(actor.id, listed, "Summit Booth"), program_id=1001)
    archived = await _named_event(actor.id, listed, "Old Workshop")
    await _settings(actor, archived, program_id=1234)
    await _sql("UPDATE event SET status = 'archived' WHERE id = :id", id=archived)
    # A program only a Check stored can be outside the folders: it is not offered.
    async with SessionLocal() as db, db.begin():
        connection = (await db.execute(select(MarketoProgram.connection_id))).scalars().first()
        db.add(
            MarketoProgram(
                connection_id=connection, program_id=7, name="web_260312_example_webinar",
                type="EventWithWebinar", channel="Webinar", folder_id=9105,
                fetched_at=func.now(),
            )
        )

    events = await browser.get("/admin/events")
    assert 'href="/admin/events/new/marketo">New from Marketo</a>' in events.text
    page = await browser.get("/admin/events/new/marketo")
    assert page.status_code == 200
    links = _create_links(page)
    assert len(links) == marketo_assets.PICKER_LIMIT and "The 50 newest matches." in page.text
    assert links == sorted(links, reverse=True)  # newest first
    # Linked (an archived event too), never listed, or outside the folders: not offered.
    page = await browser.get("/admin/events/new/marketo", params={"q": "example"})
    assert _create_links(page) == [14, 13, 12]
    async with SessionLocal() as db:
        found = await marketo_assets.new_event_programs(db, q="example_summit")
    assert found.programs == [] and found.cached > 0
    page = await browser.get("/admin/events/new/marketo", params={"q": "partner"})
    assert _create_links(page) == [STUB_PROGRAM_NO_SFDC]
    assert MEETUP in page.text
    page = await browser.get("/admin/events/new/marketo", params={"q": "summit"})
    assert _create_links(page) == [] and "No program without an event matches." in page.text

    # A list read from other folders than the setting's offers nothing, and cannot prefill.
    monkeypatch.setattr(settings, "marketo_program_folder_ids", "9105")
    page = await browser.get("/admin/events/new/marketo")
    assert _create_links(page) == [] and "The next hourly run rebuilds it" in page.text
    assert (await _form(browser, STUB_PROGRAM_NO_SFDC)).status_code == 404


async def test_after_a_folder_change_only_what_the_new_run_listed_is_offered(
    browser, listed, monkeypatch
):
    """A run on new folders deletes the old rows only at its end. Until then, and when it
    stops (a spent budget, or a folder that is not found), the old rows are not offered."""
    await web_login(browser, "owner@example.com")
    monkeypatch.setattr(settings, "marketo_program_folder_ids", "9105")  # the webinars folder
    stub = StubMarketoClient()
    stub.fail_next("browse_programs", MarketoError("607"))
    assert (await marketo_assets.refresh(stub)).stop == "marketo-607"
    page = await browser.get("/admin/events/new/marketo")
    assert _create_links(page) == [] and "A refresh of the program list is under way" in page.text
    assert (await _form(browser, STUB_PROGRAM_NO_SFDC)).status_code == 404
    assert (await marketo_assets.refresh(stub, start=False)).outcome == "complete"
    page = await browser.get("/admin/events/new/marketo")
    assert 7 in _create_links(page) and STUB_PROGRAM_NO_SFDC not in _create_links(page)
    assert (await _form(browser, 7)).status_code == 200

    monkeypatch.setattr(settings, "marketo_program_folder_ids", "999999")  # not in Marketo
    assert (await marketo_assets.refresh(StubMarketoClient())).stop == "folder_not_found"
    page = await browser.get("/admin/events/new/marketo")
    assert _create_links(page) == []
    assert (await _form(browser, 7)).status_code == 404


async def test_an_empty_list_says_how_it_fills(browser, marketo_on, no_client):
    await web_login(browser, "owner@example.com")
    page = await browser.get("/admin/events/new/marketo")
    assert page.status_code == 200 and _create_links(page) == []
    assert "The program list is empty until its first refresh" in page.text


# --- prefill and create --------------------------------------------------------------------- #


async def test_one_click_prefills_the_name_and_program_and_leaves_the_dates_blank(
    browser, listed
):
    await web_login(browser, "owner@example.com")
    form = await _form(browser, STUB_PROGRAM_NO_SFDC)
    assert form.status_code == 200
    assert f'id="name" name="name" type="text" maxlength="200" required value="{MEETUP}"' in (
        form.text
    )
    assert HiddenInputs(form.text).values["marketo_program_id"] == str(STUB_PROGRAM_NO_SFDC)
    assert f"{MEETUP} ({STUB_PROGRAM_NO_SFDC}) · Events" in form.text
    assert 'name="starts_at" type="date" required value=""' in form.text
    assert 'name="ends_at" type="date" value=""' in form.text


@pytest.mark.parametrize("raw", ["999999", "abc", "7", "0", "-1", "99999999999999999999"])
async def test_a_program_the_list_does_not_hold_prefills_nothing(browser, listed, raw):
    await web_login(browser, "owner@example.com")
    form = await _form(browser, raw)
    assert form.status_code == 404
    assert "That program is not in the Marketo program list." in form.text
    assert "marketo_program_id" not in HiddenInputs(form.text).values


async def test_saving_creates_the_event_with_its_program_then_offers_check(browser, listed):
    await web_login(browser, "owner@example.com")
    form = await _form(browser, STUB_PROGRAM_NO_SFDC)
    before = await _event_count()
    created = await _create(browser, form)
    assert created.status_code == 303, created.text
    [event_id] = await _events_with(STUB_PROGRAM_NO_SFDC)
    assert created.headers["location"] == f"/admin/events/{event_id}/marketo?created=1"
    event = await _get(event_id)
    assert (event.name, event.starts_at.isoformat(), event.ends_at) == (MEETUP, "2026-10-30", None)
    assert (event.marketo_member_status, event.marketo_enabled, event.marketo_dry_run) == (
        None, False, False,
    )
    assert event.marketo_checked_at is None and event.marketo_config_generation == 1
    async with SessionLocal() as db:
        actions = (
            await db.execute(
                select(AdminActivity.action)
                .where(AdminActivity.target_id == event_id)
                .order_by(AdminActivity.occurred_at)
            )
        ).scalars().all()
    assert actions == ["event.created", "event.marketo_settings_changed"]

    page = await browser.get(created.headers["location"])
    assert "Event created with its Marketo program. Set the member status and save, then " \
        "run Check." in page.text
    assert "Run Check" in page.text and f'value="{STUB_PROGRAM_NO_SFDC}"' in page.text

    # A double submit of the same form lands on the same event.
    again = await _create(browser, form)
    assert again.status_code == 303 and again.headers["location"] == created.headers["location"]
    assert await _event_count() == before + 1


async def _envelope(client, event_id) -> dict:
    headers = auth((await otp_login(client, "owner@example.com"))["access_token"])
    r = await client.get(f"/v1/events/{event_id}/export?format=json", headers=headers)
    assert r.status_code == 200, r.text
    return {k: v for k, v in r.json().items() if k in (
        "campaign_name", "marketo_program_id", "marketo_program_name", "sfdc_campaign_id"
    )}


async def test_the_created_event_takes_its_campaign_from_the_program(
    browser, client, listed, monkeypatch
):
    """The program is the campaign (events.campaign_for): read-only on the prefilled form and
    stored with the event; a passing Check then makes it the program's name as Check read it,
    moves the revision, and makes the settings field read-only. With Marketo disabled the
    export reports no program and keeps the stored campaign."""
    await web_login(browser, "owner@example.com")
    form = await _form(browser, STUB_PROGRAM_NO_SFDC)
    assert (
        f'name="campaign_name" type="text" value="{MEETUP}" readonly' in form.text
    )
    created = await _create(browser, form, campaign_name=MEETUP)
    assert created.status_code == 303, created.text
    [event_id] = await _events_with(STUB_PROGRAM_NO_SFDC)
    event = await _get(event_id)
    assert (event.campaign_name, events.campaign_for(event)) == (MEETUP, MEETUP)
    settings_page = await browser.get(f"/admin/events/{event_id}/settings")
    assert f'maxlength="200" value="{MEETUP}"' in settings_page.text  # editable until a Check
    assert f'value="{MEETUP}" readonly' not in settings_page.text
    assert await _envelope(client, event_id) == {
        "campaign_name": MEETUP, "marketo_program_id": STUB_PROGRAM_NO_SFDC,
        "marketo_program_name": None, "sfdc_campaign_id": None,
    }

    actor = await _web_owner()
    await _settings(actor, event_id, member_status="Visited Booth")
    before = (await _get(event_id)).configuration_revision
    stub = StubMarketoClient()
    await marketo_sync.check_event(stub, actor=actor, request_id="t", event_id=event_id)
    assert (await _get(event_id)).configuration_revision == before + 1  # the snapshot changed
    await marketo_sync.check_event(stub, actor=actor, request_id="t", event_id=event_id)
    assert (await _get(event_id)).configuration_revision == before + 1  # the same read
    settings_page = await browser.get(f"/admin/events/{event_id}/settings")
    assert f'name="campaign_name" type="text" value="{MEETUP}" readonly' in settings_page.text
    assert "No SFDC campaign is linked to the program in Marketo yet." in settings_page.text
    assert await _envelope(client, event_id) == {
        "campaign_name": MEETUP, "marketo_program_id": STUB_PROGRAM_NO_SFDC,
        "marketo_program_name": MEETUP, "sfdc_campaign_id": None,
    }

    monkeypatch.setattr(settings, "marketo_provider", "disabled")
    assert await _envelope(client, event_id) == {
        "campaign_name": MEETUP, "marketo_program_id": None,
        "marketo_program_name": None, "sfdc_campaign_id": None,
    }


async def test_a_program_another_event_has_refuses_the_create_and_links_that_event(
    browser, listed
):
    await web_login(browser, "owner@example.com")
    form = await _form(browser, STUB_PROGRAM_NO_SFDC)
    actor = await _web_owner()
    other = await _named_event(actor.id, listed, "Partner <Meetup>")
    await _settings(actor, other, program_id=STUB_PROGRAM_NO_SFDC)
    await _sql("UPDATE event SET status = 'archived' WHERE id = :id", id=other)  # still counts
    before = await _event_count()

    refused = await _create(browser, form)
    assert refused.status_code == 409
    assert (
        f'already linked to the event “<a href="/admin/events/{other}">Partner &lt;Meetup&gt;</a>”'
        in refused.text
    )
    assert await _event_count() == before  # the event row rolled back with the refusal
    assert await _events_with(STUB_PROGRAM_NO_SFDC) == [other]
    linked = await _form(browser, STUB_PROGRAM_NO_SFDC)  # a stale prefill link says the same
    assert linked.status_code == 409 and f'href="/admin/events/{other}"' in linked.text

    # The refused form's token was not spent: once the program is free, the same form saves.
    await _settings(actor, other, program_id=None)
    created = await _create(browser, form)
    assert created.status_code == 303, created.text
    assert len(await _events_with(STUB_PROGRAM_NO_SFDC)) == 1


async def test_a_forged_program_id_is_refused_without_an_event(browser, listed):
    await web_login(browser, "owner@example.com")
    form = await _form(browser, STUB_PROGRAM_NO_SFDC)
    before = await _event_count()
    for forged in ("abc", "0", "4242.0"):
        r = await _create(browser, form, marketo_program_id=forged)
        assert r.status_code == 422
        assert "Enter the Marketo program id as a positive whole number." in r.text
    assert await _event_count() == before


# --- concurrency: the unique index refuses the second save --------------------------------- #


def _gate_prechecks(monkeypatch) -> None:
    """Hold each session's first program read until two sessions have made one: both pass
    the read before either writes, so the unique index alone decides."""
    real, seen, both = marketo_sync.linked_event, set(), asyncio.Barrier(2)

    async def gated(db, program_id, *, other_than=None):
        found = await real(db, program_id, other_than=other_than)
        if id(db) not in seen:
            seen.add(id(db))
            await asyncio.wait_for(both.wait(), timeout=20)
        return found

    monkeypatch.setattr(marketo_sync, "linked_event", gated)


@pytest.fixture
async def second_browser(monkeypatch, browser):
    """Another administrator's browser. Each portal request locks its user's row, so two
    requests race only when two people send them."""
    from app.main import app

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as c:
        yield c


async def _two_admins(browser, second_browser) -> None:
    await web_login(browser, "owner@example.com")
    async with SessionLocal() as db, db.begin():
        db.add(User(email="second.admin@example.com", role="admin"))
    await web_login(second_browser, "second.admin@example.com")


async def test_two_concurrent_creates_for_one_program_one_wins_one_gets_a_409_with_a_link(
    browser, second_browser, listed, monkeypatch
):
    await _two_admins(browser, second_browser)
    forms = [await _form(b, STUB_PROGRAM_NO_SFDC) for b in (browser, second_browser)]
    before = await _event_count()
    _gate_prechecks(monkeypatch)
    responses = await asyncio.wait_for(
        asyncio.gather(
            _create(browser, forms[0], name="First Booth"),
            _create(second_browser, forms[1], name="Second Booth"),
        ),
        timeout=60,
    )
    assert sorted(r.status_code for r in responses) == [303, 409], [r.text for r in responses]
    [winner] = await _events_with(STUB_PROGRAM_NO_SFDC)
    loser = next(r for r in responses if r.status_code == 409)
    name = (await _get(winner)).name
    assert f'the event “<a href="/admin/events/{winner}">{name}</a>”' in loser.text
    assert await _event_count() == before + 1


async def test_two_concurrent_settings_saves_for_one_program_one_gets_a_clear_422(
    browser, second_browser, listed, monkeypatch
):
    await _two_admins(browser, second_browser)
    actor = await _web_owner()
    events = [await _named_event(actor.id, listed, name) for name in ("Booth One", "Booth Two")]
    pages = [
        await b.get(f"/admin/events/{e}/marketo") for b, e in zip(
            (browser, second_browser), events, strict=True
        )
    ]
    _gate_prechecks(monkeypatch)

    async def save(b, event_id, page):
        revision = re.search(r'name="expected_revision" value="(\d+)"', page.text)[1]
        return await b.post(
            f"/admin/events/{event_id}/marketo",
            headers={"Origin": ORIGIN},
            data={
                "csrf_token": csrf(page), "expected_revision": revision,
                "program_id": str(STUB_PROGRAM_NO_SFDC), "member_status": "Visited Booth",
            },
        )

    responses = await asyncio.wait_for(
        asyncio.gather(
            *(save(b, e, p) for b, e, p in zip((browser, second_browser), events, pages,
                                                strict=True))
        ),
        timeout=60,
    )
    assert sorted(r.status_code for r in responses) == [303, 422], [r.text for r in responses]
    [winner] = await _events_with(STUB_PROGRAM_NO_SFDC)
    loser = next(r for r in responses if r.status_code == 422)
    name = (await _get(winner)).name
    assert (
        f"Program {STUB_PROGRAM_NO_SFDC} is already linked to the event “{name}”. One Marketo "
        "program belongs to one event."
    ) in loser.text
    lost = next(e for e in events if e != winner)
    assert (await _get(lost)).marketo_program_id is None  # nothing of the refused save stayed


async def _lock_waiters() -> int:
    async with SessionLocal() as db:
        return (
            await db.execute(
                text(
                    "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                    "AND wait_event_type = 'Lock' AND state = 'active'"
                )
            )
        ).scalar_one()


async def test_the_second_of_two_open_saves_waits_on_the_index_then_names_the_first(listed):
    """Core, two real transactions: the first save is not committed when the second reads, so
    only the index stops the second; it waits for the first, then names it."""
    actor = await _actor()
    first, second = [await _named_event(actor.id, listed, n) for n in ("Alpha", "Beta")]
    db = SessionLocal()
    try:
        await db.begin()
        await marketo_sync.set_marketo_settings(
            db, actor=actor, request_id="t", event_id=first, program_id=1001,
            member_status=None, hot_member_status=None, dry_run=False, enabled=False,
        )
        blocked = asyncio.create_task(
            _settings(actor, second, program_id=1001, member_status="Visited Booth")
        )
        for _ in range(200):
            if await _lock_waiters() >= 1 or blocked.done():
                break
            await asyncio.sleep(0.05)
        assert not blocked.done(), "the second save did not wait on the index"
        await db.commit()
    finally:
        await db.close()
    with pytest.raises(marketo_sync.ProgramLinked, match="the event “Alpha”") as refused:
        await asyncio.wait_for(blocked, timeout=20)
    assert (refused.value.event_id, refused.value.program_id) == (first, 1001)
    assert await _events_with(1001) == [first]
    event = await _get(second)
    assert (event.marketo_program_id, event.marketo_member_status) == (None, None)
    assert event.configuration_revision == 1  # nothing of the refused save stayed


# --- Marketo disabled ------------------------------------------------------------------------ #


async def test_with_marketo_off_there_is_no_new_from_marketo(browser, listed, monkeypatch):
    """On (the list and the prefill work), then off (none of it exists, and a forged program
    is ignored), then on again."""
    await web_login(browser, "owner@example.com")
    assert _create_links(await browser.get("/admin/events/new/marketo"))
    monkeypatch.setattr(settings, "marketo_provider", "disabled")
    events = await browser.get("/admin/events")
    assert "New from Marketo" not in events.text and 'href="/admin/events/new"' in events.text
    assert (await browser.get("/admin/events/new/marketo")).status_code == 404
    form = await _form(browser, STUB_PROGRAM_NO_SFDC)
    assert form.status_code == 200 and "marketo_program_id" not in HiddenInputs(form.text).values
    assert 'required value=""' in form.text  # no name from the program
    r = await _create(
        browser, form, name="Plain Booth", marketo_program_id=str(STUB_PROGRAM_NO_SFDC)
    )
    assert r.status_code == 303 and r.headers["location"].endswith("?saved=1")
    assert await _events_with(STUB_PROGRAM_NO_SFDC) == []

    monkeypatch.setattr(settings, "marketo_provider", "stub")
    assert "New from Marketo" in (await browser.get("/admin/events")).text
    page = await browser.get("/admin/events/new/marketo", params={"q": "partner"})
    assert _create_links(page) == [STUB_PROGRAM_NO_SFDC]
