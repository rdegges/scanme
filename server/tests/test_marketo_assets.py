"""The Marketo program and channel cache and its refresh job (T-ASSET, P10).

No test reaches Marketo: the refresh reads a `StubMarketoClient`, or the live client over
httpx.MockTransport where the live client's own behaviour (Get Folders' 5000-node cap, Check's
parse) is the point. What a pass proves: a full run stores the programs in the configured
folder trees and nothing else, counts the rest, removes what Marketo no longer has, stops at its
page cap or on a Marketo error and resumes there, never holds a transaction while Marketo
answers, and does nothing at all with Marketo disabled. It does not prove that a real instance
pages Browse in a stable order; `make marketo-live-probe` reads a real instance.
"""

import dataclasses
import uuid

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import func, select, text

from app import worker
from app.config import Settings, settings
from app.core import marketo, marketo_assets, marketo_sync
from app.core.marketo import (
    MAX_ASSET_PAGE,
    STUB_EVENTS_CHANNEL,
    STUB_EVENTS_FOLDER,
    STUB_PROGRAM_NO_SFDC,
    FolderInfo,
    MarketoError,
    StubMarketoClient,
    connection_fingerprint,
)
from app.database import SessionLocal
from app.models import MarketoChannel, MarketoProgram, MarketoProgramRefresh
from app.web.app import _human_time
from tests.marketo_contract import BROWSE_PROGRAMS, CHANNEL, FOLDERS, GET_CHANNEL, PROGRAM, TOKEN
from tests.test_marketo_client import Ledger, build, ok, token
from tests.test_marketo_client_assets import channel_entry, folder_entry, program_entry
from tests.test_marketo_controls import _actor, _open_transactions, _settings
from tests.test_marketo_sync import _event
from tests.test_web_auth import ORIGIN, csrf, web_login
from tests.test_web_auth import browser as browser  # noqa: PLC0414 — reused fixture

# The stub's trees: 2026 - Events (EVT) and its month and meetup folders.
EVENT_FOLDERS = {STUB_EVENTS_FOLDER, *range(9110, 9123)}


@pytest.fixture(autouse=True)
def unpaced(monkeypatch):
    """The refresh's spacing between requests is tested on its own, with a fake clock."""
    monkeypatch.setattr(marketo_assets, "CALL_SPACING_SECONDS", 0)


@pytest.fixture
def marketo_on(monkeypatch):
    monkeypatch.setattr(settings, "marketo_provider", "stub")
    monkeypatch.setattr(settings, "marketo_base_url", "https://mkto.example")
    monkeypatch.setattr(settings, "marketo_client_id", "scanme-asset-tests")
    monkeypatch.setattr(settings, "marketo_program_folder_ids", "")
    return connection_fingerprint(settings)


def folders(monkeypatch, value: str) -> None:
    monkeypatch.setattr(settings, "marketo_program_folder_ids", value)


class Spy(StubMarketoClient):
    """Records each Browse offset, the folder filter it was asked for, and how many test
    database sessions sat inside a transaction while each call was answered."""

    def __init__(self) -> None:
        super().__init__()
        self.offsets: list[int] = []
        self.filters: list[int | None] = []
        self.open: list[int] = []
        self.fail_at: dict[int, MarketoError] = {}

    async def browse_programs(self, offset=0, max_return=MAX_ASSET_PAGE, *, folder_id=None):
        self.offsets.append(offset)
        self.filters.append(folder_id)
        self.open.append(await _open_transactions())
        if offset in self.fail_at:
            self.calls.append("browse_programs")
            raise self.fail_at.pop(offset)
        return await super().browse_programs(offset, max_return, folder_id=folder_id)

    async def list_folders(self, root_id, max_depth):
        self.open.append(await _open_transactions())
        return await super().list_folders(root_id, max_depth)

    async def get_channel(self, name):
        self.open.append(await _open_transactions())
        return await super().get_channel(name)


async def _programs() -> dict[int, MarketoProgram]:
    async with SessionLocal() as db:
        return {p.program_id: p for p in (await db.execute(select(MarketoProgram))).scalars()}


async def _channels() -> dict[str, MarketoChannel]:
    async with SessionLocal() as db:
        return {c.name: c for c in (await db.execute(select(MarketoChannel))).scalars()}


async def _state() -> MarketoProgramRefresh:
    async with SessionLocal() as db:
        return (await db.execute(select(MarketoProgramRefresh))).scalar_one()


async def _count(model) -> int:
    async with SessionLocal() as db:
        return (await db.execute(select(func.count()).select_from(model))).scalar_one()


def _event_programs(stub: StubMarketoClient) -> set[int]:
    return {p.id for p in stub.programs.values() if p.folder_id in EVENT_FOLDERS}


def _drop(stub: StubMarketoClient, program_id: int) -> None:
    del stub.programs[program_id]
    stub.folders = [n for n in stub.folders if (n.type, n.id) != ("Program", program_id)]


# --- the setting ---------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("value", "parsed"),
    [("", ()), (" ", ()), ("38636", (38636,)), (" 38636, 39382 ,38636,", (38636, 39382))],
)
def test_folder_ids_are_a_comma_list_and_empty_means_every_program(value, parsed):
    assert Settings(_env_file=None, marketo_program_folder_ids=value).marketo_program_folders == (
        parsed
    )


@pytest.mark.parametrize("value", ["abc", "0", "-5", "12;13", "12 13", "1.5", "١٢"])
def test_a_folder_id_that_is_not_a_positive_number_stops_the_settings(value):
    with pytest.raises(ValidationError, match="MARKETO_PROGRAM_FOLDER_IDS"):
        Settings(_env_file=None, marketo_program_folder_ids=value)


def test_the_folder_depth_is_a_code_constant_not_a_setting():
    assert marketo_assets.FOLDER_DEPTH == 10
    assert not [name for name in Settings.model_fields if "depth" in name]


# --- disabled ------------------------------------------------------------------------------- #


async def test_disabled_means_no_client_no_session_no_rows(monkeypatch):
    assert settings.marketo_provider == "disabled"

    async def no_registry(db):
        raise AssertionError("a disabled refresh opened a session")

    monkeypatch.setattr(marketo_sync, "register_connection", no_registry)
    for run in (worker.refresh_marketo_programs, worker.resume_marketo_programs):
        assert await run({}) == 0
    assert (await marketo_assets.run_refresh(start=True)).outcome == "off"

    async def no_redis():
        raise AssertionError("a disabled refresh request reached Redis")

    monkeypatch.setattr(marketo_assets, "_redis", no_redis)
    assert await marketo_assets.request_refresh() == "off"
    async with SessionLocal() as db:
        assert await marketo_assets.summary(db) is None
    for model in (MarketoProgram, MarketoChannel, MarketoProgramRefresh):
        assert await _count(model) == 0


async def test_the_worker_jobs_use_a_client_of_their_own_and_close_it(marketo_on, monkeypatch):
    clients = []

    def fresh():
        clients.append(StubMarketoClient())
        return clients[-1]

    monkeypatch.setattr(marketo, "get_marketo_client", fresh)
    assert await worker.refresh_marketo_programs({"marketo": None}) == 274
    assert await worker.resume_marketo_programs({}) == 0  # nothing to resume: no call
    assert [c._closed for c in clients] == [True, True]
    assert clients[1].calls == []


# --- a full run ----------------------------------------------------------------------------- #


async def test_with_no_folders_a_full_run_stores_every_program_and_its_channels(marketo_on):
    stub = Spy()
    result = await marketo_assets.refresh(stub)
    assert (result.outcome, result.kept, result.outside) == ("complete", 274, 0)
    rows = await _programs()
    assert set(rows) == set(stub.programs)
    assert stub.filters and set(stub.filters) == {None}  # Browse's folder filter is never used
    assert "list_folders" not in stub.calls
    one = rows[1001]
    expected = stub.programs[1001]
    assert (one.name, one.type, one.channel, one.folder_id, one.url, one.updated_at) == (
        expected.name, expected.type, expected.channel, expected.folder_id, expected.url,
        expected.updated_at,
    )
    assert one.folder_path is None
    # Browse sends no sfdc fields, and nothing invents them.
    assert {(r.sfdc_id, r.sfdc_name) for r in rows.values()} == {(None, None)}
    channels = await _channels()
    assert set(channels) == {p.channel for p in stub.programs.values()}
    events = channels[STUB_EVENTS_CHANNEL].statuses
    assert events[0] == {"name": "Not in Program", "step": 0, "success": False, "hidden": False}
    assert [s["name"] for s in events] == [
        s.name for s in stub.channels[STUB_EVENTS_CHANNEL].statuses
    ]
    state = await _state()
    assert state.run_started_at is None and state.refreshed_at is not None
    assert (state.outside, state.stop, state.failures, state.lease_token) == (0, None, 0, None)
    # One page per 200 programs, then one Get Channel per channel.
    assert stub.calls == ["browse_programs"] * 2 + ["get_channel"] * len(channels)


async def test_the_folder_filter_keeps_only_the_subtree_and_counts_the_rest(
    marketo_on, monkeypatch
):
    folders(monkeypatch, str(STUB_EVENTS_FOLDER))
    stub = Spy()
    result = await marketo_assets.refresh(stub)
    kept = _event_programs(stub)
    assert (result.outcome, result.kept, result.outside) == (
        "complete", len(kept), len(stub.programs) - len(kept)
    )
    rows = await _programs()
    assert set(rows) == kept and 77 not in rows and 7 not in rows  # 2025 events, a webinar
    assert rows[1001].folder_path == (
        "/Marketing Activities/Default/MAIN/Active Marketing Programs/"
        "2026 Active Marketing Programs/2026 - Events (EVT)/2026 - EVT - 10 - October"
    )
    assert set(await _channels()) == {STUB_EVENTS_CHANNEL}
    assert (await _state()).outside == len(stub.programs) - len(kept)
    assert set(stub.filters) == {None}
    assert stub.calls[0] == "list_folders"


async def test_several_folders_keep_each_subtree(marketo_on, monkeypatch):
    folders(monkeypatch, f"{STUB_EVENTS_FOLDER},9105")
    stub = StubMarketoClient()
    await marketo_assets.refresh(stub)
    webinars = {p.id for p in stub.programs.values() if p.folder_id == 9105}
    assert set(await _programs()) == _event_programs(stub) | webinars


async def test_a_program_deeper_than_the_fetched_depth_is_counted_not_kept(
    marketo_on, monkeypatch
):
    folders(monkeypatch, str(STUB_EVENTS_FOLDER))
    stub = StubMarketoClient()
    parent, path = STUB_EVENTS_FOLDER, ""
    for level in range(1, 12):  # folders 1 to 11 levels below the configured one
        path += f"/L{level}"
        stub.folders.append(FolderInfo(80000 + level, f"L{level}", "Folder", path, parent))
        parent = 80000 + level
    template = stub.programs[1001]
    for program_id, folder_id in ((81010, 80010), (81011, 80011)):
        stub.programs[program_id] = dataclasses.replace(
            template, id=program_id, name=f"deep_{program_id}", folder_id=folder_id
        )
    result = await marketo_assets.refresh(stub)
    rows = await _programs()
    # In a folder 10 levels down: kept. In one 11 levels down, past the fetch: counted.
    assert 81010 in rows and rows[81010].folder_path.endswith("/L10")
    assert 81011 not in rows
    assert result.outside == len(stub.programs) - len(_event_programs(stub)) - 1


async def test_a_full_run_removes_deleted_programs_and_their_unused_channels(marketo_on):
    stub = StubMarketoClient()
    await marketo_assets.refresh(stub)
    nurtures = [p.id for p in stub.programs.values() if p.channel == "Nurture"]
    for program_id in [1234, *nurtures]:
        _drop(stub, program_id)
    stub.programs[1001] = dataclasses.replace(stub.programs[1001], name="evt_renamed")
    result = await marketo_assets.refresh(stub)
    rows = await _programs()
    assert result.outcome == "complete"
    assert set(rows) == set(stub.programs) and 1234 not in rows
    assert rows[1001].name == "evt_renamed"
    assert "Nurture" not in await _channels()


async def test_a_channel_marketo_no_longer_has_is_removed(marketo_on):
    stub = StubMarketoClient()
    await marketo_assets.refresh(stub)
    del stub.channels["Content"]
    await marketo_assets.refresh(stub)
    channels = await _channels()
    assert "Content" not in channels and STUB_EVENTS_CHANNEL in channels
    assert any(p.channel == "Content" for p in (await _programs()).values())


# --- stops and resumes ---------------------------------------------------------------------- #


async def test_the_page_cap_stops_the_run_and_the_next_run_resumes(marketo_on, monkeypatch):
    stub = Spy()
    await marketo_assets.refresh(stub)  # a complete list to start from
    _drop(stub, 1234)
    monkeypatch.setattr(marketo_assets, "PAGES_PER_RUN", 1)
    stub.offsets.clear()
    first = await marketo_assets.refresh(stub)
    assert (first.outcome, first.stop, first.kept) == ("stopped", "page_cap", 200)
    state = await _state()
    assert (state.next_offset, state.stop, state.failures) == (200, "page_cap", 0)
    assert state.run_started_at is not None and state.lease_token is None
    assert 1234 in await _programs()  # nothing is deleted before every page is read
    assert stub.calls[-1] == "browse_programs"

    resumed = await worker_resume(stub)
    assert resumed.outcome == "complete"
    assert stub.offsets == [0, 200]  # the second run started where the first one stopped
    assert 1234 not in await _programs()
    state = await _state()
    assert (state.run_started_at, state.stop, state.next_offset) == (None, None, 0)


async def worker_resume(stub) -> marketo_assets.Refresh:
    """What the hourly job does: resume only."""
    return await marketo_assets.refresh(stub, start=False)


@pytest.mark.parametrize("code", ["606", "607", "615", "http_5xx"])
async def test_a_spent_budget_or_marketo_error_stops_the_run_and_the_next_resumes(
    marketo_on, code
):
    stub = Spy()
    stub.fail_at[200] = MarketoError(code)
    first = await marketo_assets.refresh(stub)
    assert (first.outcome, first.stop) == ("stopped", f"marketo-{code}")
    state = await _state()
    assert (state.next_offset, state.stop, state.failures) == (200, f"marketo-{code}", 1)
    assert state.refreshed_at is None and await _count(MarketoChannel) == 0
    assert len(await _programs()) == 200

    resumed = await worker_resume(stub)
    assert resumed.outcome == "complete"
    assert stub.offsets == [0, 200, 200]
    state = await _state()
    assert (state.stop, state.failures, state.run_started_at) == (None, 0, None)
    assert set(await _programs()) == set(stub.programs)


async def test_a_run_stopped_while_reading_channels_reads_only_the_rest(marketo_on):
    stub = StubMarketoClient()
    stub.fail_next("get_channel", MarketoError("607"))
    first = await marketo_assets.refresh(stub)
    assert first.stop == "marketo-607"
    stub.calls.clear()
    assert (await worker_resume(stub)).outcome == "complete"
    # One empty page ends the program pages again, then the channels the first run did not
    # reach: here, all of them, as its first channel read failed.
    assert stub.calls.count("get_channel") == len(await _channels()) == 5


async def test_changing_the_folders_restarts_a_stopped_run(marketo_on, monkeypatch):
    stub = Spy()
    stub.fail_at[200] = MarketoError("607")
    await marketo_assets.refresh(stub)
    folders(monkeypatch, str(STUB_EVENTS_FOLDER))
    # The run that stopped belonged to other folders: the hourly job starts again from page 0.
    assert (await worker_resume(stub)).outcome == "complete"
    assert stub.offsets == [0, 200, 0, 200]
    assert set(await _programs()) == _event_programs(stub)


async def test_after_a_folder_change_the_hourly_run_rebuilds_a_complete_list(
    marketo_on, monkeypatch
):
    stub = StubMarketoClient()
    assert (await marketo_assets.refresh(stub)).outcome == "complete"
    assert set(await _programs()) == set(stub.programs)
    folders(monkeypatch, str(STUB_EVENTS_FOLDER))
    async with SessionLocal() as db:
        assert (await marketo_assets.summary(db)).folders_changed is True
    stub.calls.clear()
    resumed = await worker_resume(stub)  # start=False, and no run was in progress
    assert resumed.outcome == "complete" and stub.calls[0] == "list_folders"
    assert set(await _programs()) == _event_programs(stub)
    async with SessionLocal() as db:
        shown = await marketo_assets.summary(db)
    assert shown.folders_changed is False and shown.outside == resumed.outside > 0


@pytest.mark.parametrize("folder_ids", ["999999", "14"], ids=["not-found", "tree-too-big"])
async def test_the_hourly_run_does_not_retry_a_stop_on_the_folder_setting(
    marketo_on, monkeypatch, folder_ids, caplog
):
    folders(monkeypatch, folder_ids)
    stub = StubMarketoClient()
    if folder_ids == "14":
        stub.fail_next("list_folders", MarketoError("malformed"))  # what live sends past 5000
    first = await marketo_assets.refresh(stub)
    assert first.stop == ("folder_not_found" if folder_ids == "999999" else "folder_tree")
    assert (await _state()).failures == 1
    stub.calls.clear()
    assert (await worker_resume(stub)).outcome == "idle"
    assert stub.calls == []
    assert (await _state()).failures == 1
    # The nightly run and Refresh list (start=True) still try again.
    again = await marketo_assets.refresh(stub)
    assert again.outcome == "stopped" and stub.calls == ["list_folders"]
    assert (await _state()).failures == 2

    # The worker job says the hourly run will not retry it.
    import logging

    monkeypatch.setattr(logging.getLogger("app.core.marketo_assets"), "disabled", False)

    class Kept(StubMarketoClient):
        async def aclose(self):
            pass

    if folder_ids == "14":
        folders(monkeypatch, "999999")  # the stub has no folder 14 either: not found
    monkeypatch.setattr(marketo, "get_marketo_client", lambda: Kept())
    with caplog.at_level("INFO", logger="app.core.marketo_assets"):
        result = await marketo_assets.run_refresh(start=True)
    [record] = [r for r in caplog.records if "refresh stopped" in r.getMessage()]
    assert record.levelname == "WARNING"
    assert record.getMessage() == (
        f"marketo programs: refresh stopped ({result.stop}); the hourly run does not retry it"
    )


async def test_a_spent_daily_budget_is_a_pause_logged_at_info(marketo_on, monkeypatch, caplog):
    import logging

    monkeypatch.setattr(logging.getLogger("app.core.marketo_assets"), "disabled", False)
    stub = Spy()
    stub.fail_at[200] = MarketoError("daily_budget")
    monkeypatch.setattr(marketo, "get_marketo_client", lambda: stub)
    with caplog.at_level("INFO", logger="app.core.marketo_assets"):
        result = await marketo_assets.run_refresh(start=True)
    assert result.stop == "marketo-daily_budget"
    assert (await _state()).failures == 0
    [record] = [r for r in caplog.records if "refresh stopped" in r.getMessage()]
    assert record.levelname == "INFO" and "(marketo-daily_budget)" in record.getMessage()


async def test_folders_set_then_cleared_then_set_again(marketo_on, monkeypatch):
    """A -> B -> A: the cache follows the setting each time and keeps no leftovers."""
    stub = StubMarketoClient()
    folders(monkeypatch, str(STUB_EVENTS_FOLDER))
    await marketo_assets.refresh(stub)
    assert set(await _programs()) == _event_programs(stub)
    folders(monkeypatch, "")
    await marketo_assets.refresh(stub)
    assert set(await _programs()) == set(stub.programs)
    assert (await _state()).outside == 0
    folders(monkeypatch, str(STUB_EVENTS_FOLDER))
    await marketo_assets.refresh(stub)
    assert set(await _programs()) == _event_programs(stub)
    assert set(await _channels()) == {STUB_EVENTS_CHANNEL}


async def test_a_folder_that_is_not_found_stops_the_run_and_deletes_nothing(
    marketo_on, monkeypatch
):
    stub = StubMarketoClient()
    await marketo_assets.refresh(stub)
    before = await _programs()
    folders(monkeypatch, "999999")
    result = await marketo_assets.refresh(stub)
    assert (result.outcome, result.stop) == ("stopped", "folder_not_found")
    assert set(await _programs()) == set(before)
    assert stub.calls[-1] == "list_folders"
    assert (await _state()).failures == 1


async def test_a_refused_folder_read_is_recorded_with_its_code(marketo_on, monkeypatch):
    folders(monkeypatch, str(STUB_EVENTS_FOLDER))
    stub = StubMarketoClient()
    stub.fail_next("list_folders", MarketoError("603"))
    result = await marketo_assets.refresh(stub)
    assert result.stop == "marketo-603"
    assert marketo_assets.stop_message(result.stop) == (
        "Marketo 603: access denied: check the API role's permissions"
    )


def _cap_tree() -> list[httpx.Response]:
    """Get Folders past its cap: 25 full pages under folder 14, then one more node."""
    pages = []
    for page in range(marketo._MAX_FOLDER_PAGES):
        first = 1 + page * MAX_ASSET_PAGE
        nodes = [folder_entry(i, f"F{i}", 14) for i in range(first, first + MAX_ASSET_PAGE)]
        if page == 0:
            nodes[0] = folder_entry(14, "Root", None)
        pages.append(ok(nodes))
    return [*pages, ok([folder_entry(5001, "F5001", 14)])]


async def test_a_folder_tree_past_5000_nodes_is_a_counted_failure_not_a_partial_cache(
    marketo_on, monkeypatch
):
    """The live client refuses a tree past Get Folders' 5000 nodes as `malformed`. The run
    stops before it browses, says why, counts the failure, and leaves the cache as it was."""
    stub = StubMarketoClient()
    await marketo_assets.refresh(stub)
    before = await _programs()
    folders(monkeypatch, "14")
    for attempt in (1, 2):
        ledger = Ledger()
        ledger.expect(TOKEN, token())
        for page in _cap_tree():
            ledger.expect(FOLDERS, page)
        live, _ = build(ledger)
        result = await marketo_assets.refresh(live)
        await live.aclose()
        ledger.verify()
        assert (result.outcome, result.stop) == ("stopped", "folder_tree")
        assert "browse_programs" not in live.calls
        state = await _state()
        assert (state.stop, state.failures) == ("folder_tree", attempt)
    after = await _programs()
    assert {k: v.fetched_at for k, v in after.items()} == {
        k: v.fetched_at for k, v in before.items()
    }
    assert "more than 5,000 folders and programs within 10 levels" in (
        marketo_assets.stop_message("folder_tree")
    )


async def test_the_live_client_refresh_reads_folders_then_pages_then_channels(
    marketo_on, monkeypatch
):
    folders(monkeypatch, "14")
    ledger = Ledger()
    ledger.expect(TOKEN, token())
    ledger.expect(
        FOLDERS,
        ok(
            [
                folder_entry(14, "Events", None, path="/Events"),
                folder_entry(15, "October", 14, path="/Events/October"),
            ]
        ),
    )
    inside = program_entry(1001, folder={"type": "Folder", "value": 15})
    outside = program_entry(1002, folder={"type": "Folder", "value": 99})
    ledger.expect(BROWSE_PROGRAMS, ok([inside, outside]))
    ledger.expect(GET_CHANNEL, ok([channel_entry("Events")]))
    live, _ = build(ledger)
    result = await marketo_assets.refresh(live)
    await live.aclose()
    ledger.verify()
    assert (result.outcome, result.kept, result.outside) == ("complete", 1, 1)
    [row] = (await _programs()).values()
    assert (row.program_id, row.folder_path) == (1001, "/Events/October")
    assert set(await _channels()) == {"Events"}
    assert "filterType" not in str(ledger.requests[2].url)


async def test_a_program_browse_lists_twice_in_one_page_is_stored_once(marketo_on, monkeypatch):
    folders(monkeypatch, str(STUB_EVENTS_FOLDER))

    class Repeating(StubMarketoClient):
        async def browse_programs(self, offset=0, max_return=MAX_ASSET_PAGE, *, folder_id=None):
            page = await super().browse_programs(offset, max_return, folder_id=folder_id)
            return [page[0], *page[:-1]] if len(page) == max_return else [page[0], *page]

    stub = Repeating()
    result = await marketo_assets.refresh(stub)
    assert result.outcome == "complete"
    assert result.kept + result.outside == len(stub.programs) - 1  # page 1's last one is lost
    assert set(await _programs()) <= _event_programs(stub)


# --- the shared call window, the deadline, and the stub's parity with live ------------------ #


class FakeClock:
    """Time moves only when the pacer sleeps, or when a test moves it."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


@pytest.fixture
def clock(monkeypatch):
    fake = FakeClock()
    monkeypatch.setattr(marketo_assets, "_clock", fake)
    monkeypatch.setattr(marketo_assets, "_sleep", fake.sleep)
    return fake


async def test_the_refresh_spaces_its_requests_and_still_asks_the_budgets(
    marketo_on, monkeypatch, clock
):
    monkeypatch.setattr(marketo_assets, "CALL_SPACING_SECONDS", 1.0)
    folders(monkeypatch, f"{STUB_EVENTS_FOLDER},9105")
    sent: list[float] = []

    async def budget():
        sent.append(clock.now)

    stub = StubMarketoClient()
    stub.before_call = budget
    assert (await marketo_assets.refresh(stub)).outcome == "complete"
    assert len(sent) == len(stub.calls) >= 5
    assert all(b - a >= 1.0 for a, b in zip(sent, sent[1:], strict=False))
    # So at most 21 of the refresh's requests fall in any 20 seconds of the shared window.
    assert max(sum(1 for t in sent if start <= t < start + 20) for start in sent) <= 21
    assert stub.before_call is budget  # the client's own hook is back after the run


async def test_a_refused_20_second_window_pauses_the_run_and_the_next_resumes(marketo_on):
    stub = Spy()
    refused = []

    async def window():
        if len(stub.calls) == 1 and not refused:  # the second request finds the window spent
            refused.append(True)
            raise MarketoError("call_budget")

    stub.before_call = window
    first = await marketo_assets.refresh(stub)
    assert (first.outcome, first.stop) == ("stopped", "marketo-call_budget")
    state = await _state()
    # A pause, as for a sync run: not counted as a failure, and resumed where it stopped.
    assert (state.next_offset, state.failures) == (200, 0)
    assert (await worker_resume(stub)).outcome == "complete"
    # The refused request was never sent; the next run asked for the same page again.
    assert stub.offsets == [0, 200, 200] and stub.calls.count("browse_programs") == 2


async def test_the_run_stops_at_the_sync_runs_deadline_and_the_next_resumes(
    marketo_on, monkeypatch, clock
):
    stub = StubMarketoClient()

    async def slow():
        clock.now += 19 * 60 + 45  # the first request seems to take almost 20 minutes

    stub.before_call = slow
    first = await marketo_assets.refresh(stub)
    # The second request could still be running at 20 minutes plus one call: it is not sent.
    assert (first.outcome, first.stop) == ("stopped", "deadline")
    assert stub.calls == ["browse_programs"]
    state = await _state()
    assert (state.stop, state.failures, state.next_offset) == ("deadline", 0, 200)
    assert marketo_assets.stop_message("deadline") == (
        "It ran for 20 minutes, the most for one run"
    )
    stub.before_call = None
    assert (await worker_resume(stub)).outcome == "complete"


@pytest.mark.parametrize(
    ("operation", "call", "expected"),
    [
        ("browse_programs", lambda c: c.browse_programs(0), []),
        ("list_folders", lambda c: c.list_folders(STUB_EVENTS_FOLDER, 10), []),
        ("get_program", lambda c: c.get_program(1001), "program_not_found"),
        ("get_channel", lambda c: c.get_channel(STUB_EVENTS_CHANNEL), "channel_not_found"),
    ],
)
async def test_a_queued_702_reads_as_no_data_on_the_stub_as_on_live(
    marketo_on, operation, call, expected
):
    stub = StubMarketoClient()
    stub.fail_next(operation, MarketoError("702"))
    if isinstance(expected, str):
        with pytest.raises(MarketoError) as raised:
            await call(stub)
        assert raised.value.code == expected
    else:
        assert await call(stub) == expected
    assert stub.calls == [operation]


async def test_a_702_on_the_first_browse_page_reads_as_an_instance_with_no_programs(marketo_on):
    stub = Spy()
    stub.fail_next("browse_programs", MarketoError("702"))
    result = await marketo_assets.refresh(stub)
    assert (result.outcome, result.kept) == ("complete", 0)  # Marketo found no programs
    assert stub.offsets == [0]


async def test_a_702_on_a_later_browse_page_ends_the_list(marketo_on):
    """The stub answers a queued 702 as the live client does: no data, so the list ends."""

    class LaterNoData(Spy):
        async def browse_programs(self, offset=0, max_return=MAX_ASSET_PAGE, *, folder_id=None):
            if offset == MAX_ASSET_PAGE:
                self.fail_next("browse_programs", MarketoError("702"))
            return await super().browse_programs(offset, max_return, folder_id=folder_id)

    stub = LaterNoData()
    result = await marketo_assets.refresh(stub)
    assert (result.outcome, result.kept) == ("complete", MAX_ASSET_PAGE)
    assert stub.offsets == [0, MAX_ASSET_PAGE]
    assert set(await _programs()) == set(sorted(stub.programs)[:MAX_ASSET_PAGE])


async def test_the_stub_pages_get_folders_as_live_does(marketo_on):
    stub = StubMarketoClient()
    events = await stub.list_folders(STUB_EVENTS_FOLDER, 10)
    assert len(events) < MAX_ASSET_PAGE and stub.calls == ["list_folders"]
    stub.calls.clear()
    everything = await stub.list_folders(9099, 10)
    assert len(everything) == len(stub.folders) > MAX_ASSET_PAGE
    assert stub.calls == ["list_folders"] * (len(everything) // MAX_ASSET_PAGE + 1)


@pytest.mark.parametrize(("extra", "pages", "refused"), [(4999, 26, False), (5000, 26, True)])
async def test_the_stub_refuses_a_tree_past_5000_nodes_like_live(marketo_on, extra, pages, refused):
    stub = StubMarketoClient()
    root = FolderInfo(70000, "Big", "Folder", "/Big", None)
    stub.folders = [root] + [
        FolderInfo(70001 + i, f"F{i}", "Folder", f"/Big/F{i}", 70000) for i in range(extra)
    ]
    if refused:
        with pytest.raises(MarketoError) as raised:
            await stub.list_folders(70000, 10)
        assert raised.value.code == "malformed"
    else:
        assert len(await stub.list_folders(70000, 10)) == 5000
    assert stub.calls == ["list_folders"] * pages


# --- two runs, transactions ----------------------------------------------------------------- #


async def test_two_runs_never_share_the_cache(marketo_on):
    other = StubMarketoClient()
    seen = []

    class Racing(StubMarketoClient):
        async def browse_programs(self, offset=0, max_return=MAX_ASSET_PAGE, *, folder_id=None):
            if not seen:
                seen.append(await marketo_assets.refresh(other))
                seen.append(await marketo_assets.refresh(other, start=False))
            return await super().browse_programs(offset, max_return, folder_id=folder_id)

    assert (await marketo_assets.refresh(Racing())).outcome == "complete"
    assert [r.outcome for r in seen] == ["busy", "busy"]
    assert other.calls == []


async def test_a_run_whose_lease_was_taken_writes_nothing_more(marketo_on):
    class Overtaken(StubMarketoClient):
        async def browse_programs(self, offset=0, max_return=MAX_ASSET_PAGE, *, folder_id=None):
            async with SessionLocal() as db, db.begin():
                await db.execute(text("UPDATE marketo_program_refresh SET lease_token = NULL"))
            return await super().browse_programs(offset, max_return, folder_id=folder_id)

    assert (await marketo_assets.refresh(Overtaken())).outcome == "lost"
    assert await _count(MarketoProgram) == 0


async def test_no_transaction_is_open_while_marketo_answers(marketo_on, monkeypatch):
    # Positive control: the probe sees a session waiting inside a transaction.
    async with SessionLocal() as db, db.begin():
        await db.execute(text("SELECT 1"))
        assert await _open_transactions() >= 1
    folders(monkeypatch, f"{STUB_EVENTS_FOLDER},9105")
    monkeypatch.setattr(marketo_assets, "PAGES_PER_RUN", 1)
    stub = Spy()
    stub.fail_at[0] = MarketoError("606")
    await marketo_assets.refresh(stub)  # stopped
    await marketo_assets.refresh(stub)  # the page cap
    while (await marketo_assets.refresh(stub)).outcome != "complete":
        pass
    assert len(stub.open) > 8 and set(stub.open) == {0}


# --- Check stores its own program ----------------------------------------------------------- #


async def test_a_passing_check_stores_its_program_with_sfdc_fields_and_its_channel(marketo_on):
    actor = await _actor()
    event_id = await _event(actor.id, marketo_on, enabled=False)
    await _settings(actor, event_id, program_id=1001, member_status="Visited Booth")
    stub = StubMarketoClient()
    await marketo_sync.check_event(stub, actor=actor, request_id="t", event_id=event_id)
    assert stub.calls == ["check", "describe_lead_fields"]  # nothing beyond the Check's own
    row = (await _programs())[1001]
    linked = stub.programs[1001]
    assert (row.sfdc_id, row.sfdc_name) == (linked.sfdc_id, "evt_261027_example_summit")
    assert set(await _channels()) == {STUB_EVENTS_CHANNEL}

    # A later refresh keeps the sfdc fields a Check stored (Browse has none to give).
    await marketo_assets.refresh(stub)
    row = (await _programs())[1001]
    assert row.sfdc_name == "evt_261027_example_summit" and row.folder_path is None

    # And a later Check keeps the refresh's folder path while the folder is the same.
    async with SessionLocal() as db, db.begin():
        await db.execute(text("UPDATE marketo_program SET folder_path = '/kept'"))
    await marketo_sync.check_event(stub, actor=actor, request_id="t", event_id=event_id)
    assert (await _programs())[1001].folder_path == "/kept"
    stub.programs[1001] = dataclasses.replace(stub.programs[1001], folder_id=9118, sfdc_id=None)
    await marketo_sync.check_event(stub, actor=actor, request_id="t", event_id=event_id)
    row = (await _programs())[1001]
    assert (row.folder_path, row.folder_id, row.sfdc_id) == (None, 9118, None)


async def test_a_check_on_a_program_with_no_sfdc_link_stores_none(marketo_on):
    actor = await _actor()
    event_id = await _event(actor.id, marketo_on, enabled=False)
    await _settings(actor, event_id, program_id=STUB_PROGRAM_NO_SFDC, member_status="Attended")
    await marketo_sync.check_event(
        StubMarketoClient(), actor=actor, request_id="t", event_id=event_id
    )
    row = (await _programs())[STUB_PROGRAM_NO_SFDC]
    assert (row.sfdc_id, row.sfdc_name) == (None, None)


async def test_a_check_that_reads_no_program_it_can_store_still_passes(marketo_on):
    """A client whose Check returns no program (an answer the strict parser refuses) stores no
    cache row and fails nothing. A channel that does not parse fails the Check
    (`channel_unreadable`, test_marketo_status_picker.py)."""

    class Silent(StubMarketoClient):
        async def check(self, program_id, status_name):
            checked = await super().check(program_id, status_name)
            return dataclasses.replace(checked, program=None)

    actor = await _actor()
    event_id = await _event(actor.id, marketo_on, enabled=False)
    await _settings(actor, event_id, program_id=1001, member_status="Visited Booth")
    result = await marketo_sync.check_event(
        Silent(), actor=actor, request_id="t", event_id=event_id
    )
    assert result.checked_at is not None and await _count(MarketoProgram) == 0


async def test_the_live_check_returns_what_it_read():
    ledger = Ledger()
    ledger.expect(TOKEN, token())
    ledger.expect(PROGRAM, ok([program_entry(1001)]), program_id=1001)
    ledger.expect(CHANNEL, ok([channel_entry("Events")]))
    live, _ = build(ledger)
    checked = await live.check(1001, "Visited Booth")
    await live.aclose()
    ledger.verify()
    assert checked.program.id == 1001 and checked.program.sfdc_name == "Example Campaign"
    assert [s.name for s in checked.channel.statuses][:2] == ["Not in Program", "Visited Booth"]


@pytest.mark.parametrize(
    "entry",
    [
        {"id": 1001, "name": "QA event", "channel": "Events"},  # no type or folder
        program_entry(1002, channel="Events"),  # an answer about another program
    ],
    ids=["partial", "other-program"],
)
async def test_a_live_check_answer_the_parser_refuses_still_passes_with_no_program(entry):
    ledger = Ledger()
    ledger.expect(TOKEN, token())
    ledger.expect(PROGRAM, ok([entry]), program_id=1001)
    ledger.expect(CHANNEL, ok([channel_entry("Events")]))
    live, _ = build(ledger)
    checked = await live.check(1001, "Visited Booth")
    await live.aclose()
    ledger.verify()
    assert checked.program is None and checked.channel is not None


async def test_the_company_page_says_a_run_is_under_way_or_the_folders_changed(
    browser, marketo_on, monkeypatch
):
    await web_login(browser, "owner@example.com")
    monkeypatch.setattr(marketo_assets, "PAGES_PER_RUN", 1)
    await marketo_assets.refresh(StubMarketoClient())  # stopped at the page cap: a pause
    async with SessionLocal() as db, db.begin():
        await db.execute(text("UPDATE marketo_program_refresh SET stop = NULL"))
    page = await _company(browser)
    assert "<dt>Refresh</dt><dd>Under way. Until it ends" in page.text
    assert "The folders changed" not in page.text
    folders(monkeypatch, str(STUB_EVENTS_FOLDER))
    page = await _company(browser)
    assert (
        "<p>The folders changed after the last complete list. The next hourly run rebuilds it.</p>"
        in page.text
    )


async def test_the_company_page_says_to_fix_a_folder_setting_stop(
    browser, marketo_on, monkeypatch
):
    await web_login(browser, "owner@example.com")
    folders(monkeypatch, "999999")
    stub = StubMarketoClient()
    for _ in range(2):
        assert (await marketo_assets.refresh(stub)).stop == "folder_not_found"
    state = await _state()
    assert state.run_started_at is not None  # a run in progress, stopped on the setting
    page = await _company(browser)
    assert (
        "<dt>Refresh</dt><dd>Stopped on the folder setting. The hourly run does not try again. "
        "Fix MARKETO_PROGRAM_FOLDER_IDS or the folder in Marketo, then use Refresh list. Until a "
        "run ends, the list can still show programs that were removed in Marketo.</dd>"
    ) in page.text
    assert (
        f"at {_human_time(state.stopped_at, 'UTC')}. Fix the folder setting, then use Refresh "
        "list; 2 runs in a row stopped on an error.</dd>"
    ) in page.text
    assert "minute 53" not in page.text and "continues from there" not in page.text


# --- Refresh list --------------------------------------------------------------------------- #


class FakeRedis:
    """The two Redis commands "Refresh list" sends, in memory."""

    def __init__(self, *, enqueue_fails: bool = False) -> None:
        self.keys: dict[str, tuple[str, int]] = {}
        self.jobs: list[tuple[str, dict]] = []
        self.enqueue_fails = enqueue_fails
        self.closed = 0

    async def set(self, key, value, *, nx=False, ex=None):
        if nx and key in self.keys:
            return None
        self.keys[key] = (value, ex)
        return True

    async def delete(self, key):
        self.keys.pop(key, None)

    async def enqueue_job(self, name, **options):
        if self.enqueue_fails:
            raise ConnectionError("redis went away")
        self.jobs.append((name, options))
        return object()

    async def aclose(self):
        self.closed += 1


@pytest.fixture
def redis(monkeypatch):
    fake = FakeRedis()

    async def connect():
        return fake

    monkeypatch.setattr(marketo_assets, "_redis", connect)
    return fake


async def test_refresh_list_queues_one_job_on_the_marketo_queue_then_cools_down(
    marketo_on, redis
):
    assert await marketo_assets.request_refresh() == "queued"
    assert redis.keys == {marketo_assets.COOLDOWN_KEY: ("1", 300)}
    [(name, options)] = redis.jobs
    assert name == "refresh_marketo_programs"
    assert options == {"_job_id": "marketo:program-refresh", "_queue_name": "arq:marketo"}
    assert await marketo_assets.request_refresh() == "cooldown"
    assert len(redis.jobs) == 1 and redis.closed == 2


async def test_the_queued_job_is_one_the_marketo_worker_runs():
    cls = worker.MarketoWorkerSettings
    assert cls.queue_name == marketo_assets.QUEUE
    [job] = cls.functions
    assert (job.name, job.max_tries) == (marketo_assets.REFRESH_JOB, 1)
    assert job.timeout_s == marketo_assets.RUN_TIMEOUT_SECONDS
    names = {c.name: c for c in cls.cron_jobs}
    nightly, hourly = names["cron:refresh_marketo_programs"], names["cron:resume_marketo_programs"]
    assert nightly.hour == {7} and nightly.minute == {23}
    assert hourly.hour is None and hourly.minute == {53}
    # A run's lease outlives the longest the job may run, so a cut-off run never shares.
    assert marketo_assets._LEASE.total_seconds() > max(nightly.timeout_s, hourly.timeout_s)
    assert "refresh_marketo_programs" not in {
        getattr(f, "__name__", "") for f in worker.WorkerSettings.functions
    }


async def test_a_failed_enqueue_frees_the_cooldown(marketo_on, monkeypatch):
    fake = FakeRedis(enqueue_fails=True)

    async def connect():
        return fake

    monkeypatch.setattr(marketo_assets, "_redis", connect)
    assert await marketo_assets.request_refresh() == "unavailable"
    assert fake.keys == {} and fake.closed == 1


async def test_redis_down_is_unavailable_not_an_error(marketo_on, monkeypatch):
    async def down():
        raise ConnectionError("no redis")

    monkeypatch.setattr(marketo_assets, "_redis", down)
    assert await marketo_assets.request_refresh() == "unavailable"


# --- the summary ---------------------------------------------------------------------------- #


async def test_the_summary_reads_the_current_connection_only(marketo_on, monkeypatch):
    async with SessionLocal() as db:
        empty = await marketo_assets.summary(db)
    assert (empty.programs, empty.refreshed_at, empty.running) == (0, None, False)
    await marketo_assets.refresh(StubMarketoClient())
    async with SessionLocal() as db:
        full = await marketo_assets.summary(db)
    assert full.programs == 274 and full.refreshed_at is not None and full.outside == 0
    # Another instance: its own list, empty until its first run.
    monkeypatch.setattr(settings, "marketo_client_id", "another-api-user")
    async with SessionLocal() as db, db.begin():
        await marketo_sync.register_connection(db)
    async with SessionLocal() as db:
        other = await marketo_assets.summary(db)
    assert (other.programs, other.refreshed_at) == (0, None)
    assert await _count(MarketoProgram) == 274


async def test_rows_go_with_their_connection():
    async with SessionLocal() as db, db.begin():
        connection_id = uuid.uuid4()
        await db.execute(
            text("INSERT INTO marketo_connection (id, connection_fp) VALUES (:id, 'x')"),
            {"id": connection_id},
        )
        await db.execute(
            text(
                "INSERT INTO marketo_program (connection_id, program_id, name, type, channel, "
                "folder_id, fetched_at) VALUES (:id, 1, 'n', 'Event', 'Events', 2, now())"
            ),
            {"id": connection_id},
        )
        await db.execute(
            text("DELETE FROM marketo_connection WHERE id = :id"), {"id": connection_id}
        )
    assert await _count(MarketoProgram) == 0


# --- the Company page ----------------------------------------------------------------------- #


async def _company(browser):
    page = await browser.get("/admin/company")
    assert page.status_code == 200
    return page


async def _refresh_list(browser, page):
    return await browser.post(
        "/admin/company/marketo-programs/refresh",
        headers={"Origin": ORIGIN},
        data={"csrf_token": csrf(page)},
    )


async def test_the_company_page_shows_the_list_as_of_and_refresh(browser, marketo_on):
    await web_login(browser, "owner@example.com")
    page = await _company(browser)
    assert "Marketo programs" in page.text
    assert "<dt>Programs in the list</dt><dd>0</dd>" in page.text
    assert "<dt>List as of</dt><dd>Not refreshed yet</dd>" in page.text
    assert "<dt>Folders</dt><dd>All programs</dd>" in page.text
    assert "Outside the fetched folders" not in page.text
    assert ">Refresh list</button>" in page.text
    await marketo_assets.refresh(StubMarketoClient())
    page = await _company(browser)
    state = await _state()
    assert "<dt>Programs in the list</dt><dd>274</dd>" in page.text
    assert f"<dt>List as of</dt><dd>{_human_time(state.refreshed_at, 'UTC')}</dd>" in page.text


async def test_the_company_page_shows_the_folders_the_outside_count_and_a_stop(
    browser, marketo_on, monkeypatch
):
    await web_login(browser, "owner@example.com")
    folders(monkeypatch, f"{STUB_EVENTS_FOLDER},9105")
    stub = StubMarketoClient()
    await marketo_assets.refresh(stub)
    outside = (await _state()).outside
    page = await _company(browser)
    assert f"<dt>Folders</dt><dd>{STUB_EVENTS_FOLDER}, 9105, to 10 levels below</dd>" in page.text
    assert f"<dt>Outside the fetched folders</dt><dd>{outside}</dd>" in page.text
    assert "deeper than 10 levels, are counted as outside" in page.text
    assert "Last refresh stopped" not in page.text

    # A run that stopped twice on a spent quota: shown, with when, and the runs in a row.
    for _ in range(2):
        stub.fail_next("browse_programs", MarketoError("607"))
        await marketo_assets.refresh(stub)
    page = await _company(browser)
    state = await _state()
    assert "<dt>Refresh</dt><dd>Paused. The run at minute 53 of each hour continues it." in (
        page.text
    )
    assert "Under way." not in page.text
    assert (
        '<span class="error-inline">Marketo 607: daily API quota reached</span> at '
        f"{_human_time(state.stopped_at, 'UTC')}. The next run continues from there; "
        "2 runs in a row stopped on an error."
    ) in page.text


async def test_refresh_list_queues_once_then_says_it_is_cooling_down(browser, marketo_on, redis):
    await web_login(browser, "owner@example.com")
    page = await _company(browser)
    r = await _refresh_list(browser, page)
    assert r.status_code == 303
    assert r.headers["location"] == "/admin/company?refresh=queued#programs-title"
    page = await browser.get(r.headers["location"])
    assert "Refresh requested. The list updates within a few minutes." in page.text
    r = await _refresh_list(browser, page)
    assert r.headers["location"] == "/admin/company?refresh=cooldown#programs-title"
    assert len(redis.jobs) == 1
    page = await browser.get("/admin/company?refresh=cooldown")
    assert "A refresh was requested less than 5 minutes ago." in page.text
    # An unknown outcome in the link shows nothing.
    page = await browser.get("/admin/company?refresh=%3Cscript%3E")
    assert 'role="status">Refresh' not in page.text and "&lt;script" not in page.text


async def test_refresh_list_needs_the_form_token_and_a_session(browser, marketo_on, redis):
    await web_login(browser, "owner@example.com")
    page = await _company(browser)
    forged = await browser.post(
        "/admin/company/marketo-programs/refresh",
        headers={"Origin": ORIGIN},
        data={"csrf_token": "forged"},
    )
    assert forged.status_code == 403
    cross = await browser.post(
        "/admin/company/marketo-programs/refresh",
        headers={"Origin": "https://evil.example"},
        data={"csrf_token": csrf(page)},
    )
    assert cross.status_code == 403
    assert redis.jobs == [] and redis.keys == {}


async def test_refresh_list_with_redis_down_says_so(browser, marketo_on, monkeypatch):
    async def down():
        raise ConnectionError("no redis")

    monkeypatch.setattr(marketo_assets, "_redis", down)
    await web_login(browser, "owner@example.com")
    r = await _refresh_list(browser, await _company(browser))
    assert r.headers["location"] == "/admin/company?refresh=unavailable#programs-title"
    page = await browser.get(r.headers["location"])
    assert "The refresh could not be requested. Try again later." in page.text


async def test_with_marketo_off_the_company_page_has_no_program_list(browser, monkeypatch):
    async def no_redis():
        raise AssertionError("Marketo is off: no Redis")

    monkeypatch.setattr(marketo_assets, "_redis", no_redis)
    await web_login(browser, "owner@example.com")
    page = await _company(browser)
    assert "Marketo programs" not in page.text and "Refresh list" not in page.text
    r = await _refresh_list(browser, page)
    assert r.headers["location"] == "/admin/company?refresh=off#programs-title"
