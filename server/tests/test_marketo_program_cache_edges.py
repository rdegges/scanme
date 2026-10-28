"""Edges of the Marketo program cache refresh (T-ASSET, P10) that test_marketo_assets.py does not
reach: two runs started at the same moment, a Check that lands while a run is under way, an
error that is not a Marketo one, the page-cap boundary, channel names Marketo cannot be asked
for, and unicode names.

No test reaches Marketo: every run reads a `StubMarketoClient`. What a pass proves: the lease
keeps truly concurrent runs apart, a crash never leaves the lease held or the place lost, the
page cap is exact at 10,000 programs, and odd names neither stop a run nor get mangled.
"""

import asyncio
import dataclasses

import pytest

from app.core import marketo_assets, marketo_sync
from app.core.marketo import (
    MAX_ASSET_PAGE,
    STUB_EVENTS_FOLDER,
    ChannelInfo,
    StubMarketoClient,
)
from app.database import SessionLocal
from app.models import MarketoProgram
from tests.test_marketo_assets import (
    _channels,
    _count,
    _event_programs,
    _programs,
    _state,
    folders,
    worker_resume,
)
from tests.test_marketo_assets import marketo_on as marketo_on  # noqa: PLC0414 — reused fixture
from tests.test_marketo_assets import unpaced as unpaced  # noqa: PLC0414 — reused fixture
from tests.test_marketo_controls import _actor, _settings
from tests.test_marketo_sync import _event


def _only(stub: StubMarketoClient, count: int) -> None:
    """Replace the stub's programs with `count` copies of one Events program, ids 1..count."""
    template = stub.programs[1001]
    stub.programs = {
        i: dataclasses.replace(template, id=i, name=f"p{i}") for i in range(1, count + 1)
    }


# --- two runs at once ----------------------------------------------------------------------- #


async def test_two_runs_started_together_share_nothing(marketo_on):
    """Not nested like test_two_runs_never_share_the_cache: two tasks claim at the same moment,
    on their own sessions, and each Browse yields to the other."""

    class Slow(StubMarketoClient):
        async def browse_programs(self, offset=0, max_return=MAX_ASSET_PAGE, *, folder_id=None):
            await asyncio.sleep(0.05)
            return await super().browse_programs(offset, max_return, folder_id=folder_id)

    a, b = Slow(), Slow()
    results = await asyncio.gather(marketo_assets.refresh(a), marketo_assets.refresh(b))
    assert sorted(r.outcome for r in results) == ["busy", "complete"]
    loser = a if results[0].outcome == "busy" else b
    assert loser.calls == []  # the run that lost the claim sent nothing to Marketo
    assert await _count(MarketoProgram) == len(a.programs)
    assert (await _state()).lease_token is None


# --- a Check while a run is under way -------------------------------------------------------- #


async def test_a_check_during_a_folder_run_leaves_no_outside_program_in_the_complete_list(
    marketo_on, monkeypatch
):
    """The Company page says programs in other folders "are counted as outside and are not in
    the list". A Check that lands mid-run stores its program with a `fetched_at` after the run
    started, so the run's final delete (`fetched_at < started_at`) spares it even when Browse
    counted it as outside. Invariant: once a run is complete, no program it counted outside is
    in the list."""
    folders(monkeypatch, str(STUB_EVENTS_FOLDER))
    stub = StubMarketoClient()
    inside = _event_programs(stub)
    outside_id, outside = next(
        (i, p) for i, p in sorted(stub.programs.items())
        if i not in inside and len(stub.channels.get(p.channel, ChannelInfo("", ())).statuses) > 1
    )
    status = stub.channels[outside.channel].statuses[1].name
    actor = await _actor()
    event_id = await _event(actor.id, marketo_on, enabled=False)
    await _settings(actor, event_id, program_id=outside_id, member_status=status)

    class CheckedMidRun(StubMarketoClient):
        checked = False

        async def browse_programs(self, offset=0, max_return=MAX_ASSET_PAGE, *, folder_id=None):
            if not self.checked:
                self.checked = True
                await marketo_sync.check_event(
                    StubMarketoClient(), actor=actor, request_id="t", event_id=event_id
                )
            return await super().browse_programs(offset, max_return, folder_id=folder_id)

    result = await marketo_assets.refresh(CheckedMidRun())
    assert result.outcome == "complete"
    rows = await _programs()
    assert outside_id not in rows, (
        f"program {outside_id} was counted outside the folders but is in the complete list"
    )
    async with SessionLocal() as db:
        shown = await marketo_assets.summary(db)
    assert shown.programs == result.kept


async def test_a_check_after_a_run_is_dropped_by_the_next_complete_run(marketo_on, monkeypatch):
    """Self-healing: a Check outside the folders after a complete run is gone after the next."""
    folders(monkeypatch, str(STUB_EVENTS_FOLDER))
    stub = StubMarketoClient()
    await marketo_assets.refresh(stub)
    outside_id = next(i for i in sorted(stub.programs) if i not in _event_programs(stub))
    outside = stub.programs[outside_id]
    status = stub.channels[outside.channel].statuses[-1].name
    actor = await _actor()
    event_id = await _event(actor.id, marketo_on, enabled=False)
    await _settings(actor, event_id, program_id=outside_id, member_status=status)
    await marketo_sync.check_event(stub, actor=actor, request_id="t", event_id=event_id)
    assert outside_id in await _programs()
    assert (await marketo_assets.refresh(stub)).outcome == "complete"
    assert set(await _programs()) == _event_programs(stub)


# --- an error that is not Marketo's ---------------------------------------------------------- #


async def test_an_unexpected_error_frees_the_lease_and_keeps_the_place(marketo_on):
    """A bug or a dropped database connection is not a MarketoError. The job fails loudly
    (arq logs it), but the lease must not stay held for 35 minutes and the run must resume
    where it was."""

    class Breaks(StubMarketoClient):
        broke = False

        async def browse_programs(self, offset=0, max_return=MAX_ASSET_PAGE, *, folder_id=None):
            if offset == MAX_ASSET_PAGE and not self.broke:
                self.broke = True
                raise RuntimeError("boom")
            return await super().browse_programs(offset, max_return, folder_id=folder_id)

    stub = Breaks()
    with pytest.raises(RuntimeError, match="boom"):
        await marketo_assets.refresh(stub)
    state = await _state()
    assert (state.lease_token, state.lease_until) == (None, None)
    assert state.run_started_at is not None and state.next_offset == MAX_ASSET_PAGE
    assert await _count(MarketoProgram) == MAX_ASSET_PAGE
    assert stub.before_call is None  # the pacer is taken off the client again
    resumed = await worker_resume(stub)
    assert resumed.outcome == "complete"
    assert set(await _programs()) == set(stub.programs)


# --- the page cap boundary ------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("count", "first", "pages"),
    [
        (marketo_assets.PAGES_PER_RUN * MAX_ASSET_PAGE - 1, "complete", 50),
        # Exactly full pages: the 50th page is full, so the run cannot know it was the last.
        (marketo_assets.PAGES_PER_RUN * MAX_ASSET_PAGE, "stopped", 50),
    ],
    ids=["9999", "10000"],
)
async def test_the_page_cap_at_10000_programs(marketo_on, count, first, pages):
    stub = StubMarketoClient()
    _only(stub, count)
    result = await marketo_assets.refresh(stub)
    assert result.outcome == first and result.kept == count
    assert stub.calls.count("browse_programs") == pages
    if first == "stopped":
        assert result.stop == "page_cap" and (await _state()).failures == 0
        stub.calls.clear()
        resumed = await worker_resume(stub)
        # One empty page ends the list; nothing is read twice.
        assert (resumed.outcome, resumed.kept) == ("complete", 0)
        assert stub.calls.count("browse_programs") == 1
    assert await _count(MarketoProgram) == count


# --- odd names ------------------------------------------------------------------------------- #


async def test_a_channel_name_that_cannot_be_asked_for_is_skipped_not_fatal(marketo_on):
    """`get_channel` refuses a name that would put a credential marker in the URL
    (`unsupported_channel_name`). The run completes, keeps the program, stores no channel."""
    stub = StubMarketoClient()
    stub.programs[1001] = dataclasses.replace(stub.programs[1001], channel="Partner@Events")
    result = await marketo_assets.refresh(stub)
    assert result.outcome == "complete"
    assert (await _programs())[1001].channel == "Partner@Events"
    assert "Partner@Events" not in await _channels()
    assert (await _state()).stop is None


async def test_unicode_program_and_channel_names_round_trip(marketo_on):
    stub = StubMarketoClient()
    name, channel = "Café Zürich — 東京 🎉 \u202eevil", "Événements · 活动"
    statuses = stub.channels["Events"].statuses
    stub.channels[channel] = ChannelInfo(channel, statuses)
    stub.programs[1001] = dataclasses.replace(stub.programs[1001], name=name, channel=channel)
    assert (await marketo_assets.refresh(stub)).outcome == "complete"
    row = (await _programs())[1001]
    assert (row.name, row.channel) == (name, channel)
    stored = (await _channels())[channel].statuses
    assert [s["name"] for s in stored] == [s.name for s in statuses]


# --- idempotency --------------------------------------------------------------------------- #


async def test_a_second_complete_run_changes_nothing_but_the_stamps(marketo_on, monkeypatch):
    """Idempotency: a run over an unchanged instance rewrites the same rows."""
    folders(monkeypatch, str(STUB_EVENTS_FOLDER))
    stub = StubMarketoClient()
    await marketo_assets.refresh(stub)

    def strip(rows):
        return {
            k: {
                c: v
                for c, v in vars(r).items()
                if c not in ("fetched_at", "listed_at", "_sa_instance_state")
            }
            for k, r in rows.items()
        }

    programs, channels = strip(await _programs()), strip(await _channels())
    outside = (await _state()).outside
    await marketo_assets.refresh(stub)
    assert strip(await _programs()) == programs and strip(await _channels()) == channels
    assert (await _state()).outside == outside


# --- the worker's log line ------------------------------------------------------------------- #


async def test_the_worker_logs_an_error_stop_as_a_warning_and_a_pause_as_info(
    marketo_on, monkeypatch, caplog
):
    """docs/operations.md tells operators to look for `marketo programs: refresh stopped`."""
    import logging

    from app.core import marketo

    # Alembic's fileConfig in the session setup disables loggers that existed before it ran.
    monkeypatch.setattr(logging.getLogger("app.core.marketo_assets"), "disabled", False)
    from app.core.marketo import MarketoError

    stub = StubMarketoClient()
    stub.fail_next("browse_programs", MarketoError("607"))
    monkeypatch.setattr(marketo, "get_marketo_client", lambda: stub)
    with caplog.at_level("INFO", logger="app.core.marketo_assets"):
        assert (await marketo_assets.run_refresh(start=True)).stop == "marketo-607"
    [record] = [r for r in caplog.records if "refresh stopped" in r.getMessage()]
    assert record.levelname == "WARNING" and "(marketo-607)" in record.getMessage()

    caplog.clear()
    monkeypatch.setattr(marketo_assets, "PAGES_PER_RUN", 1)
    stub = StubMarketoClient()
    with caplog.at_level("INFO", logger="app.core.marketo_assets"):
        assert (await marketo_assets.run_refresh(start=False)).stop == "page_cap"
    [record] = [r for r in caplog.records if "refresh stopped" in r.getMessage()]
    assert record.levelname == "INFO" and "(page_cap)" in record.getMessage()
