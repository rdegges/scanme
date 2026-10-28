"""Edges of the event Marketo page's program picker and the Check snapshot (AI-4169, P11),
beyond tests/test_marketo_picker.py.

No test reaches Marketo: the list is filled from a `StubMarketoClient`, and Check calls the
stub. What a pass proves: the search treats unicode, look-alike digits, leading zeros, and
over-long or hostile input as text and never errors; the "linked to" name is the oldest other
event's, deterministic, and escaped wherever an event or program name is shown; the save path
refuses a forged or malformed list choice without writing, lets a whitespace-only typed id fall
back to the list, and never refuses keeping or clearing a program; and the picker's cost is a
fixed number of SQL statements whatever the size of the list or the number of events.

The tests named `PROPOSED CONTRACT` are expected to fail (xfail, not strict): they describe what
the tester proposes for a change of Marketo connection and are not part of the agreed spec.
"""

import dataclasses
import re
import time
from datetime import UTC, date, datetime

import pytest
from sqlalchemy import event as sa_event
from sqlalchemy import func, insert, select

from app.config import settings
from app.core import marketo, marketo_assets, marketo_sync
from app.core.marketo import StubMarketoClient, connection_fingerprint
from app.database import SessionLocal, engine
from app.models import Event, MarketoConnection, MarketoProgram
from tests.test_marketo_controls import _actor, _settings
from tests.test_marketo_picker import (
    SNAPSHOT,
    SUMMIT,
    SharedStub,
    _check,
    _get,
    _named_event,
    _options,
    _picker,
    _save,
    _signed_in,
    _snapshot,
    _web_owner,
)
from tests.test_marketo_sync import _event, _sql
from tests.test_web_auth import browser as browser  # noqa: PLC0414 — reused fixture


@pytest.fixture(autouse=True)
def unpaced(monkeypatch):
    monkeypatch.setattr(marketo_assets, "CALL_SPACING_SECONDS", 0)


@pytest.fixture
def marketo_on(monkeypatch):
    monkeypatch.setattr(settings, "marketo_provider", "stub")
    monkeypatch.setattr(settings, "marketo_base_url", "https://mkto.example")
    monkeypatch.setattr(settings, "marketo_client_id", "scanme-picker-edges")
    monkeypatch.setattr(settings, "marketo_program_folder_ids", "")
    return connection_fingerprint(settings)


@pytest.fixture
def stub(monkeypatch):
    client = SharedStub()
    monkeypatch.setattr(marketo, "get_marketo_client", lambda: client)
    return client


async def _refresh_with(**renames) -> StubMarketoClient:
    """Refresh the cache from a stub whose programs `renames` ({id: name}) renamed."""
    client = StubMarketoClient()
    for program_id, name in renames.items():
        client.programs[int(program_id)] = dataclasses.replace(
            client.programs[int(program_id)], name=name
        )
    assert (await marketo_assets.refresh(client)).outcome == "complete"
    return client


# --- the search: unicode, digits, hostile text ---------------------------------------------- #


async def test_search_matches_unicode_names_in_any_case(marketo_on):
    actor = await _actor()
    event_id = await _event(actor.id, marketo_on, enabled=False)
    await _refresh_with(**{"12": "evt_260610_Événement_Zürich_東京"})
    for q in ("Événement", "événement", "ÉVÉNEMENT", "zürich", "ZÜRICH", "東京"):
        found = await _picker(event_id, q=q)
        assert [p.program_id for p in found.programs] == [12], q


@pytest.mark.parametrize(
    "q",
    ["١٠٠١", "１００１", "1001 ", "+1001", "-1001", "1e3", "0x3e9", "2147483648", "9" * 100],
    ids=["arabic-indic", "fullwidth", "trailing-space", "plus", "minus", "exp", "hex",
         "int-max-plus-one", "hundred-nines"],
)
async def test_text_that_only_looks_like_an_id_matches_no_id_and_never_errors(marketo_on, q):
    actor = await _actor()
    event_id = await _event(actor.id, marketo_on, enabled=False)
    await _refresh_with()
    found = await _picker(event_id, q=q)
    assert 1001 not in {p.program_id for p in found.programs}


async def test_an_id_with_leading_zeros_or_at_the_integer_limit_is_an_id(marketo_on):
    actor = await _actor()
    event_id = await _event(actor.id, marketo_on, enabled=False)
    await _refresh_with()
    assert [p.program_id for p in (await _picker(event_id, q="0001001")).programs] == [1001]
    assert (await _picker(event_id, q="0000000")).programs == []  # id 0: none
    assert (await _picker(event_id, q=str(2**31 - 1))).programs == []


@pytest.mark.parametrize(
    "q", ["'; DROP TABLE event; --", "__", "%%", "\\%", "evt\\_2026", "\t"]
)
async def test_sql_and_like_metacharacters_are_plain_text(marketo_on, q):
    actor = await _actor()
    event_id = await _event(actor.id, marketo_on, enabled=False)
    await _refresh_with()
    found = await _picker(event_id, q=q)
    assert found.programs == []  # no stub name holds these literally
    async with SessionLocal() as db:
        assert (await db.execute(select(func.count()).select_from(Event))).scalar_one() == 1


async def test_a_channel_filter_that_names_no_channel_lists_nothing(marketo_on):
    actor = await _actor()
    event_id = await _event(actor.id, marketo_on, enabled=False)
    await _refresh_with()
    for channel in ("events", "Nope", "' OR 1=1 --", "Ü" * 200):
        found = await _picker(event_id, channel=channel)
        assert found.programs == [] and not found.more
        assert "Events" in found.channels  # the filter still offers the real channels


async def test_the_page_trims_and_caps_the_search_and_survives_hostile_values(
    browser, marketo_on
):
    _, event_id = await _signed_in(browser, marketo_on)
    await _refresh_with()
    page = await browser.get(f"/admin/events/{event_id}/marketo", params={"q": "  1001  "})
    assert page.status_code == 200
    assert [o for o in _options(page) if 'value="1001"' in o]
    assert 'value="1001"' in page.text and 'id="program_q"' in page.text
    assert re.search(r'id="program_q"[^>]* value="1001"', page.text)

    long_q = "x" * 500
    page = await browser.get(f"/admin/events/{event_id}/marketo", params={"q": long_q})
    assert page.status_code == 200
    assert re.search(r'id="program_q"[^>]* value="x{100}"', page.text)  # capped at 100

    hostile = '"><script>alert(1)</script>'
    for params in ({"q": hostile}, {"channel": hostile}, {"q": "%", "channel": "Ü" * 300}):
        page = await browser.get(f"/admin/events/{event_id}/marketo", params=params)
        assert page.status_code == 200
        assert "<script>alert(1)</script>" not in page.text


# --- linked programs ------------------------------------------------------------------------ #


async def test_linked_to_names_the_oldest_other_event_when_several_share_a_program(marketo_on):
    """Data from before the guard can hold one program on several events: the picker still
    answers one name, the oldest event's, every time."""
    actor = await _actor()
    me = await _named_event(actor.id, marketo_on, "Me")
    older = await _named_event(actor.id, marketo_on, "Older Booth")
    newer = await _named_event(actor.id, marketo_on, "Newer Booth")
    await _sql("UPDATE event SET created_at = now() - interval '2 days' WHERE id = :id", id=older)
    await _sql("UPDATE event SET created_at = now() - interval '1 day' WHERE id = :id", id=newer)
    await _sql(
        "UPDATE event SET marketo_program_id = 1001 WHERE id IN (:a, :b)", a=older, b=newer
    )
    await _refresh_with()
    for _ in range(3):
        [listed] = (await _picker(me, q=SUMMIT)).programs
        assert listed.linked_to == "Older Booth"
    [from_older] = (await _picker(older, q=SUMMIT)).programs
    assert from_older.linked_to == "Newer Booth"


async def test_an_event_that_already_shares_a_program_can_still_save_its_other_settings(
    marketo_on,
):
    actor = await _actor()
    first = await _named_event(actor.id, marketo_on, "First")
    second = await _named_event(actor.id, marketo_on, "Second")
    await _sql(
        "UPDATE event SET marketo_program_id = 1001, marketo_member_status = 'Visited Booth' "
        "WHERE id IN (:a, :b)",
        a=first, b=second,
    )
    await _settings(actor, second, member_status="Attended", dry_run=True)
    event = await _get(second)
    assert (event.marketo_program_id, event.marketo_member_status) == (1001, "Attended")
    await _settings(actor, second, program_id=None)  # giving it up is never refused
    assert (await _get(second)).marketo_program_id is None


async def test_an_archived_event_still_holds_its_program(marketo_on):
    """Pins today's rule: an archived event keeps its program, so no other event can take it
    until the archived event's program id is cleared."""
    actor = await _actor()
    archived = await _named_event(actor.id, marketo_on, "Archived Booth")
    await _settings(actor, archived, program_id=1001, member_status="Visited Booth")
    await _sql("UPDATE event SET status = 'archived' WHERE id = :id", id=archived)
    other = await _named_event(actor.id, marketo_on, "New Booth")
    with pytest.raises(marketo_sync.MarketoSettingsInvalid, match="Archived Booth"):
        await _settings(actor, other, program_id=1001, member_status="Visited Booth")


async def test_event_and_program_names_are_escaped_in_the_list_and_the_refusal(
    browser, marketo_on
):
    owner, event_id = await _signed_in(browser, marketo_on)
    actor = await _web_owner()
    other = await _named_event(owner, marketo_on, '<img src=x onerror="alert(1)">')
    await _settings(actor, other, program_id=1234, member_status="Visited Booth")
    await _refresh_with(**{"1001": "<b>evt_bold</b>&amp;"})
    page = await browser.get(f"/admin/events/{event_id}/marketo", params={"q": "bold"})
    assert "<b>evt_bold</b>" not in page.text
    assert "&lt;b&gt;evt_bold&lt;/b&gt;&amp;amp; (1001)" in page.text
    page = await browser.get(f"/admin/events/{event_id}/marketo", params={"q": "workshop"})
    [linked] = [o for o in _options(page) if 'value="1234"' in o]
    assert "disabled" in linked and "linked to &lt;img src=x" in linked
    assert "<img src=x" not in page.text
    r = await _save(browser, event_id, page, program_choice="1234")
    assert r.status_code == 422
    assert "<img src=x" not in r.text and "&lt;img src=x" in r.text


# --- the save path -------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "choice", ["abc", "-1", "0", "1.5", "99999999999", "１００１", "1001; DROP TABLE event"]
)
async def test_a_forged_list_choice_that_is_no_program_id_is_refused_and_writes_nothing(
    browser, marketo_on, choice
):
    _, event_id = await _signed_in(browser, marketo_on)
    await _refresh_with()
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    before = await _get(event_id)
    r = await _save(browser, event_id, page, program_choice=choice)
    assert r.status_code == 422, (choice, r.status_code)
    after = await _get(event_id)
    assert after.marketo_program_id is None
    assert after.configuration_revision == before.configuration_revision


async def test_a_whitespace_only_typed_id_falls_back_to_the_list(browser, marketo_on):
    _, event_id = await _signed_in(browser, marketo_on)
    await _refresh_with()
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    r = await _save(browser, event_id, page, program_choice="1234", program_id=" \t ")
    assert r.status_code == 303, r.text
    assert (await _get(event_id)).marketo_program_id == 1234


async def test_saving_the_same_program_again_keeps_the_snapshot(browser, marketo_on, stub):
    """The typed id and the list naming the event's current program are no change: the Check
    and what it saw stay."""
    _, event_id = await _signed_in(browser, marketo_on)
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    await _save(browser, event_id, page, program_id="1001")
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    await _check(browser, event_id, page)
    seen = _snapshot(await _get(event_id))
    assert seen[0] == SUMMIT
    await _refresh_with()
    for values in ({"program_id": "01001"}, {"program_choice": "1001"}):
        page = await browser.get(f"/admin/events/{event_id}/marketo")
        r = await _save(browser, event_id, page, **values)
        assert r.status_code == 303, r.text
        event = await _get(event_id)
        assert _snapshot(event) == seen and event.marketo_checked_at is not None


async def test_only_an_https_program_url_is_linked(browser, marketo_on):
    _, event_id = await _signed_in(browser, marketo_on)
    for url, linked in (
        ("http://app.marketo.example/#PG5A1", False),
        ("//evil.example/x", False),
        ("data:text/html,hi", False),
        ("https://app.marketo.example/#PG5A1", True),
    ):
        await _sql(
            "UPDATE event SET marketo_program_id = 5, marketo_member_status = 'Visited Booth', "
            "marketo_program_name = 'evt_x', marketo_program_url = :u WHERE id = :id",
            u=url, id=event_id,
        )
        page = await browser.get(f"/admin/events/{event_id}/marketo")
        assert ("Open in Marketo" in page.text) is linked, url
        assert (f'href="{url}"' in page.text) is linked, url


async def test_a_snapshot_with_only_an_sfdc_name_or_only_an_id_shows_what_is_there(
    browser, marketo_on
):
    _, event_id = await _signed_in(browser, marketo_on)
    base = (
        "UPDATE event SET marketo_program_id = 5, marketo_member_status = 'Visited Booth', "
        "marketo_program_name = 'evt_x', marketo_sfdc_campaign_id = :i, "
        "marketo_sfdc_campaign_name = :n WHERE id = :id"
    )
    for sfdc_id, sfdc_name, shown in (
        ("701A", None, "Unnamed (701A)"),
        (None, "Campaign only", "Campaign only"),
        ("701B", "Ünïcödé 名前", "Ünïcödé 名前 (701B)"),
    ):
        await _sql(base, i=sfdc_id, n=sfdc_name, id=event_id)
        page = await browser.get(f"/admin/events/{event_id}/marketo")
        sfdc = re.search(r"<dt>SFDC campaign</dt><dd>(.*?)</dd>", page.text).group(1)
        assert sfdc == shown


async def test_the_marketo_line_needs_both_a_program_id_and_a_name(browser, marketo_on):
    owner, event_id = await _signed_in(browser, marketo_on)
    await _sql(
        "UPDATE event SET marketo_program_id = NULL, marketo_program_name = 'evt_orphan' "
        "WHERE id = :id",
        id=event_id,
    )
    assert "evt_orphan" not in (await browser.get(f"/admin/events/{event_id}")).text
    assert "evt_orphan" not in (await browser.get("/admin/events")).text
    await _sql(
        "UPDATE event SET marketo_program_id = 5, marketo_member_status = NULL, "
        "marketo_program_name = 'evt_no_status' WHERE id = :id",
        id=event_id,
    )
    overview = await browser.get(f"/admin/events/{event_id}")
    assert ">evt_no_status (5)</a>" in overview.text  # no "None in"


# --- scale ------------------------------------------------------------------------------------ #


async def _fill(connection_id, owner, programs: range, events: range) -> None:
    """Cached programs 100000+i for i in `programs`, and events that each hold program
    119999-7i for i in `events` (so some of the newest are linked)."""
    fetched = datetime.now(UTC)
    async with SessionLocal() as db, db.begin():
        await db.execute(
            insert(MarketoProgram),
            [
                {
                    "connection_id": connection_id, "program_id": 100000 + i,
                    "name": f"evt_scale_{i}", "type": "Event",
                    "channel": ("Events", "Webinar", "Content")[i % 3], "folder_id": 1,
                    "fetched_at": fetched,
                }
                for i in programs
            ],
        )
        await db.execute(
            insert(Event),
            [
                {
                    "name": f"Scale Booth {i}", "timezone": "UTC",
                    "starts_at": date(2026, 5, 4), "created_by": owner,
                    "marketo_program_id": 119999 - i * 7,
                }
                for i in events
            ],
        )


async def test_the_picker_runs_a_fixed_number_of_statements_and_stays_fast_at_scale(marketo_on):
    actor = await _actor()
    event_id = await _event(actor.id, marketo_on, enabled=False)
    async with SessionLocal() as db, db.begin():
        connection = await marketo_sync.register_connection(db)

    statements: list[str] = []

    def count(conn, cursor, statement, *args):
        statements.append(statement)

    async def measure(**search):
        statements.clear()
        started = time.perf_counter()
        found = await _picker(event_id, **search)
        return found, len(statements), time.perf_counter() - started

    await _fill(connection.id, actor.id, range(50), range(10))
    sa_event.listen(engine.sync_engine, "before_cursor_execute", count)
    try:
        small, small_n, _ = await measure()
        sa_event.remove(engine.sync_engine, "before_cursor_execute", count)
        await _fill(connection.id, actor.id, range(50, 20000), range(10, 2000))
        sa_event.listen(engine.sync_engine, "before_cursor_execute", count)
        big, big_n, big_s = await measure()
        searched, searched_n, searched_s = await measure(q="scale_19", channel="Events")
    finally:
        if sa_event.contains(engine.sync_engine, "before_cursor_execute", count):
            sa_event.remove(engine.sync_engine, "before_cursor_execute", count)

    assert small.cached == 50 and big.cached == 20000
    assert len(big.programs) == marketo_assets.PICKER_LIMIT and big.more
    assert big.programs[0].program_id == 100000 + 20000 - 1  # newest first
    assert any(p.linked_to for p in big.programs)
    assert searched.programs and all("scale_19" in p.name for p in searched.programs)
    # Not one statement per listed program or per event.
    assert small_n == big_n == searched_n <= 6, (small_n, big_n, searched_n)
    # Generous: a lost index or a per-row scan of 2000 events × 20000 programs would be slower.
    assert big_s < 2.0 and searched_s < 2.0, (big_s, searched_s)


# --- a change of Marketo connection (proposals) --------------------------------------------- #


async def _checked_then_new_connection(monkeypatch, marketo_on, actor=None):
    actor = actor or await _actor()
    event_id = await _named_event(actor.id, marketo_on, "Old Instance Booth")
    await _settings(actor, event_id, program_id=1001, member_status="Visited Booth")
    await marketo_sync.check_event(
        StubMarketoClient(), actor=actor, request_id="t", event_id=event_id
    )
    assert _snapshot(await _get(event_id))[0] == SUMMIT
    monkeypatch.setattr(settings, "marketo_base_url", "https://another-instance.example")
    async with SessionLocal() as db, db.begin():
        await marketo_sync.register_connection(db)
    async with SessionLocal() as db:
        retired = (
            await db.execute(
                select(func.count()).where(MarketoConnection.retired_at.is_not(None))
            )
        ).scalar_one()
    assert retired == 1
    event = await _get(event_id)
    assert event.marketo_checked_at is None and not event.marketo_enabled
    return actor, event_id


async def test_after_a_connection_change_the_old_snapshot_is_still_shown_today(
    browser, monkeypatch, marketo_on
):
    """Pins today's behavior that the proposals below would change: the Check is cleared, but
    the program name, type, channel, URL, and SFDC campaign read from the old instance stay
    and are shown as the event's target."""
    await _signed_in(browser, marketo_on)
    _, event_id = await _checked_then_new_connection(
        monkeypatch, marketo_on, await _web_owner()
    )
    event = await _get(event_id)
    assert all(getattr(event, c) is not None for c in SNAPSHOT)
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    assert "Not checked yet." in page.text
    assert "as the last passing Check read it" in page.text


@pytest.mark.xfail(
    strict=False,
    raises=AssertionError,
    reason="PROPOSED CONTRACT: a change of connection clears (or marks as old) the snapshot",
)
async def test_proposed_contract_a_new_connection_does_not_show_the_old_instances_program(
    browser, monkeypatch, marketo_on
):
    await _signed_in(browser, marketo_on)
    _, event_id = await _checked_then_new_connection(
        monkeypatch, marketo_on, await _web_owner()
    )
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    # "Not checked yet." beside "as the last passing Check read it" with an Open in Marketo
    # link into the retired instance contradicts itself.
    assert not ("Not checked yet." in page.text and "Open in Marketo" in page.text)
    assert f"Marketo: Visited Booth in {SUMMIT}" not in (await browser.get("/admin/events")).text


@pytest.mark.xfail(
    strict=False,
    raises=marketo_sync.MarketoSettingsInvalid,
    reason="PROPOSED CONTRACT: one program per event is per connection (instance)",
)
async def test_proposed_contract_a_link_from_a_retired_connection_does_not_block_the_new_one(
    monkeypatch, marketo_on
):
    actor, _ = await _checked_then_new_connection(monkeypatch, marketo_on)
    fresh = await _named_event(actor.id, connection_fingerprint(settings), "New Instance Booth")
    # Program 1001 on the new instance is not the old instance's 1001.
    await _settings(actor, fresh, program_id=1001, member_status="Visited Booth")
    assert (await _get(fresh)).marketo_program_id == 1001
