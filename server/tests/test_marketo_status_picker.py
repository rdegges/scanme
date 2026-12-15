"""Picking the member status and the hot-lead status from the program's channel (AI-4171, P13,
BDFL M12 as re-ruled on 2026-10-28).

No test reaches Marketo: Check calls `StubMarketoClient.check()`, or the live client over
httpx.MockTransport. What a pass proves: a Check fails, and stores nothing, unless the member
status and the hot status are in the channel it read, neither is marked hidden, both have a
step, and the hot status's step is the member status's or later (equal steps pass, as for the
stub's Visited Booth and Visited Booth - Hot Lead at step 30); statuses kept by rows need only
their name; a save refuses a hot status equal to the member status; setting, changing, or
clearing the hot status is a retarget; the Marketo page lists the cached channel's visible
statuses with their step; and a lead row names the status it was sent. It does not prove that
Marketo moves a person between two statuses at one step.
"""

import re
from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from app.config import settings
from app.core import marketo, marketo_sync
from app.core.marketo import (
    STUB_EVENTS_CHANNEL,
    STUB_HIDDEN_STATUS,
    ChannelInfo,
    ChannelStatus,
    CheckedProgram,
    MarketoError,
    StubMarketoClient,
)
from app.database import SessionLocal
from app.deps import CurrentUser
from app.models import AdminActivity, Event, MarketoChannel
from app.web.app import _HOLD_HELP
from app.worker import sweep_marketo_eligibility
from tests.marketo_contract import CHANNEL, DESCRIBE, TOKEN
from tests.marketo_contract import PROGRAM as PROGRAM_ROUTE
from tests.test_marketo_client import Ledger, build, ok, token
from tests.test_marketo_client_assets import channel_entry, passing_describe, program_entry
from tests.test_marketo_hot_status import HOT, _marketo_status, _synced_lead, _tick
from tests.test_marketo_hot_status import stub as stub  # noqa: PLC0414 — reused fixture
from tests.test_marketo_picker import _web_owner
from tests.test_marketo_sync import PROGRAM, STATUS, _event, _lead, _owner, _row, _sql
from tests.test_web_auth import ORIGIN, csrf, web_login
from tests.test_web_auth import browser as browser  # noqa: PLC0414 — reused fixture

LATER = "Booked Demo"  # step 60 in the stub's Events channel
EARLIER = "Registered"  # step 20
STEPLESS = "Stepless Status"
UNMARKED = "Unmarked Status"  # `hidden` absent: visible
SELECT_HELP = "Hidden statuses are not listed."


def _actor(owner) -> CurrentUser:
    return CurrentUser(id=owner, role="owner")


def _with(stub, *statuses: ChannelStatus) -> None:
    """Add statuses to the stub's Events channel."""
    channel = stub.channels[STUB_EVENTS_CHANNEL]
    stub.channels[STUB_EVENTS_CHANNEL] = ChannelInfo(channel.name, (*channel.statuses, *statuses))


async def _get(event_id) -> Event:
    async with SessionLocal() as db:
        return await db.get(Event, event_id)


async def _unchecked(owner, fp, member=STATUS, hot=None):
    """An event set to the program and statuses, with no Check stored."""
    event_id = await _event(owner, fp)
    await _sql(
        "UPDATE event SET marketo_member_status = :m, marketo_hot_member_status = :h, "
        "marketo_checked_at = NULL, marketo_check_digest = NULL, marketo_enabled = false "
        "WHERE id = :id",
        id=event_id, m=member, h=hot,
    )
    return event_id


async def _check(client, owner, event_id):
    return await marketo_sync.check_event(
        client, actor=_actor(owner), request_id="t", event_id=event_id
    )


async def _refused(client, owner, event_id) -> str:
    """The code a Check fails with, after making sure that it stored nothing."""
    before = await _get(event_id)
    with pytest.raises(MarketoError) as raised:
        await _check(client, owner, event_id)
    after = await _get(event_id)
    assert (after.marketo_checked_at, after.marketo_check_digest) == (None, None)
    assert after.marketo_config_failed_at == before.marketo_config_failed_at
    assert (raised.value.kind, raised.value.retryable) == ("config", False)
    return raised.value.code


# --- the Check matrix, on the stub's Events channel ---------------------------------------- #


@pytest.mark.parametrize(
    ("member", "hot"),
    [
        (STATUS, HOT),  # both step 30: equal steps pass
        (STATUS, LATER),
        (STATUS, None),
        (STATUS, UNMARKED),
        (UNMARKED, None),
        (UNMARKED, LATER),
    ],
)
async def test_check_passes(stub, member, hot):
    _with(stub, ChannelStatus(UNMARKED, 30, False, None))
    owner = await _owner()
    event_id = await _unchecked(owner, stub.fingerprint, member, hot)
    await _check(stub, owner, event_id)
    event = await _get(event_id)
    assert event.marketo_check_digest == marketo_sync.check_digest(
        stub.fingerprint, PROGRAM, member, hot
    )
    assert stub.calls == ["check", "describe_lead_fields"]


@pytest.mark.parametrize(
    ("member", "hot", "code"),
    [
        (STATUS, EARLIER, "status_order"),
        (LATER, HOT, "status_order"),
        (STATUS, STUB_HIDDEN_STATUS, "status_hidden"),
        (STUB_HIDDEN_STATUS, None, "status_hidden"),
        (STUB_HIDDEN_STATUS, LATER, "status_hidden"),
        (STATUS, STEPLESS, "channel_unreadable"),
        (STEPLESS, None, "channel_unreadable"),
        (STATUS, "Visited the Booth", "status_not_found"),
        ("Visited the Booth", None, "status_not_found"),
        ("Visited the Booth", STUB_HIDDEN_STATUS, "status_not_found"),
    ],
)
async def test_check_fails(stub, member, hot, code):
    _with(stub, ChannelStatus(STEPLESS, None, False, False))
    owner = await _owner()
    event_id = await _unchecked(owner, stub.fingerprint, member, hot)
    assert await _refused(stub, owner, event_id) == code
    assert stub.calls == ["check"]


async def test_a_channel_that_does_not_parse_fails_with_no_hot_status(stub):
    owner = await _owner()
    event_id = await _unchecked(owner, stub.fingerprint)
    real = stub.check

    async def unparsed(program_id, status_name):
        return CheckedProgram((await real(program_id, status_name)).program, None)

    stub.check = unparsed
    assert await _refused(stub, owner, event_id) == "channel_unreadable"


async def test_an_empty_channel_answer_is_channel_not_found(stub):
    owner = await _owner()
    event_id = await _unchecked(owner, stub.fingerprint, hot=HOT)
    del stub.channels[STUB_EVENTS_CHANNEL]
    assert await _refused(stub, owner, event_id) == "channel_not_found"


async def test_a_stored_check_from_before_stays_valid_and_a_new_one_passes(stub):
    """An event checked with no hot status, under the digest from before P13: still live, and a
    new Check of its visible, stepped status passes with the same digest."""
    owner = await _owner()
    event_id = await _event(owner, stub.fingerprint)
    old = await _get(event_id)
    assert marketo_sync.event_live(old, stub.fingerprint) and marketo_sync.check_current(old)
    await _check(stub, owner, event_id)
    assert (await _get(event_id)).marketo_check_digest == old.marketo_check_digest


# --- statuses kept by rows: by name only (M11) --------------------------------------------- #


@pytest.mark.parametrize("kept", [STUB_HIDDEN_STATUS, STEPLESS])
async def test_a_kept_status_that_is_hidden_or_has_no_step_passes(stub, kept):
    _with(stub, ChannelStatus(STEPLESS, None, False, False))
    owner = await _owner()
    event_id = await _event(owner, stub.fingerprint)
    lead_id = await _lead(event_id, owner)
    await sweep_marketo_eligibility({})
    await _sql(
        "UPDATE marketo_sync SET kept_member_status = :k, sent_program_id = :p "
        "WHERE lead_id = :id",
        id=lead_id, k=kept, p=PROGRAM,
    )
    await _sql("UPDATE event SET marketo_hot_member_status = :h WHERE id = :id",
               id=event_id, h=HOT)
    await _check(stub, owner, event_id)
    assert marketo_sync.check_current(await _get(event_id))


async def test_a_kept_status_missing_from_the_channel_still_fails(stub):
    owner = await _owner()
    event_id = await _event(owner, stub.fingerprint)
    lead_id = await _lead(event_id, owner)
    await sweep_marketo_eligibility({})
    await _sql(
        "UPDATE marketo_sync SET kept_member_status = 'Retired Status', sent_program_id = :p "
        "WHERE lead_id = :id",
        id=lead_id, p=PROGRAM,
    )
    await _sql("UPDATE event SET marketo_checked_at = NULL, marketo_check_digest = NULL, "
               "marketo_enabled = false WHERE id = :id", id=event_id)
    assert await _refused(stub, owner, event_id) == "status_not_found"


# --- the live client, over MockTransport --------------------------------------------------- #


def _live_channel(*statuses) -> dict:
    return channel_entry("Events", list(statuses))


async def _live_check(owner, fp, channel_answer, member=STATUS, hot=None, passes=False):
    event_id = await _unchecked(owner, fp, member, hot)
    # One program per event: a test's second event has its own program id.
    program = (await _get(event_id)).marketo_program_id
    ledger = Ledger()
    ledger.expect(TOKEN, token())
    ledger.expect(PROGRAM_ROUTE, ok([program_entry(program)]), program_id=program)
    ledger.expect(CHANNEL, channel_answer)
    if passes:  # the statuses pass, so the Check goes on to the lead fields
        ledger.expect(DESCRIBE, passing_describe())
    live, _ = build(ledger)
    try:
        await _check(live, owner, event_id)
        return None, event_id
    except MarketoError as exc:
        event = await _get(event_id)
        assert (event.marketo_checked_at, event.marketo_check_digest) == (None, None)
        return exc.code, event_id
    finally:
        await live.aclose()
        ledger.verify()


@pytest.mark.parametrize("hidden", ["absent", False], ids=["hidden-absent", "hidden-false"])
async def test_live_statuses_are_visible_unless_marked_hidden_true(stub, hidden):
    def status(name, step):
        entry = {"name": name, "step": step, "success": False}
        return entry if hidden == "absent" else entry | {"hidden": hidden}

    owner = await _owner()
    answer = ok([_live_channel(status(STATUS, 30), status(HOT, 30))])
    assert (await _live_check(owner, stub.fingerprint, answer, hot=HOT, passes=True))[0] is None
    answer = ok([_live_channel(status(STATUS, 30), {"name": HOT, "step": 30, "hidden": True})])
    assert (await _live_check(owner, stub.fingerprint, answer, hot=HOT))[0] == "status_hidden"


@pytest.mark.parametrize(
    ("answer", "code"),
    [
        (ok([]), "channel_not_found"),
        # A status entry that is not an object: the channel does not parse in full.
        (ok([_live_channel({"name": STATUS, "step": 30}, "not a status")]), "channel_unreadable"),
        # A step that is not an integer is no step.
        (ok([_live_channel({"name": STATUS, "step": "30"})]), "channel_unreadable"),
        (ok([_live_channel({"name": STATUS})]), "channel_unreadable"),
        (ok([_live_channel({"name": "Attended", "step": 30})]), "status_not_found"),
    ],
    ids=["empty", "unparsed", "string-step", "no-step", "absent"],
)
async def test_live_check_failures(stub, answer, code):
    owner = await _owner()
    assert (await _live_check(owner, stub.fingerprint, answer))[0] == code


async def test_the_new_codes_are_config_errors_with_fixed_messages():
    for code, message in (
        ("channel_unreadable", "the program's channel could not be read in full"),
        ("status_hidden", "the status is hidden in the program's channel"),
        ("status_order", "the hot-lead status is at an earlier step than the member status"),
    ):
        error = MarketoError(code)
        assert (error.kind, error.retryable, str(error)) == (
            "config", False, f"Marketo {code}: {message}"
        )


# --- the save ------------------------------------------------------------------------------ #

SAME = (
    "Pick a hot-lead status that differs from the member status, or pick No hot-lead status."
)


async def _save(owner, event_id, **values):
    current = await _get(event_id)
    body = {
        "program_id": current.marketo_program_id,
        "member_status": current.marketo_member_status,
        "hot_member_status": current.marketo_hot_member_status,
        "dry_run": current.marketo_dry_run,
        "enabled": current.marketo_enabled,
    } | values
    async with SessionLocal() as db, db.begin():
        return await marketo_sync.set_marketo_settings(
            db, actor=_actor(owner), request_id="t", event_id=event_id, **body
        )


async def test_save_refuses_a_hot_status_equal_to_the_member_status_from_either_field(stub):
    owner = await _owner()
    event_id = await _event(owner, stub.fingerprint)
    with pytest.raises(marketo_sync.MarketoSettingsInvalid, match=re.escape(SAME)):
        await _save(owner, event_id, hot_member_status=f"  {STATUS} ")
    await _save(owner, event_id, hot_member_status=HOT)
    with pytest.raises(marketo_sync.MarketoSettingsInvalid, match=re.escape(SAME)):
        await _save(owner, event_id, member_status=HOT)
    event = await _get(event_id)
    assert (event.marketo_member_status, event.marketo_hot_member_status) == (STATUS, HOT)


@pytest.mark.parametrize("blank", ["", "   ", None])
async def test_no_hot_lead_status_stores_null(stub, blank):
    owner = await _owner()
    event_id = await _event(owner, stub.fingerprint)
    await _save(owner, event_id, hot_member_status=HOT)
    await _save(owner, event_id, hot_member_status=blank)
    assert (await _get(event_id)).marketo_hot_member_status is None


async def test_a_hot_status_over_80_characters_is_refused(stub):
    owner = await _owner()
    event_id = await _event(owner, stub.fingerprint)
    with pytest.raises(marketo_sync.MarketoSettingsInvalid, match="80 characters"):
        await _save(owner, event_id, hot_member_status="x" * 81)


@pytest.mark.parametrize("step", ["set", "change", "clear"])
async def test_setting_changing_or_clearing_the_hot_status_is_a_retarget(stub, step):
    owner = await _owner()
    event_id = await _event(owner, stub.fingerprint)
    lead_id = await _lead(event_id, owner)
    if step != "set":
        await _save(owner, event_id, hot_member_status=HOT)
        await _check(stub, owner, event_id)
        await _save(owner, event_id, enabled=True)
    await sweep_marketo_eligibility({})
    before, row = await _get(event_id), await _row(lead_id)
    assert before.marketo_enabled and marketo_sync.check_current(before)
    assert row.reevaluate_at is None
    new = {"set": HOT, "change": LATER, "clear": None}[step]
    # The form asks to keep the push on; a retarget turns it off anyway.
    await _save(owner, event_id, hot_member_status=new, enabled=True)
    event = await _get(event_id)
    assert event.marketo_hot_member_status == new
    assert event.marketo_config_generation == before.marketo_config_generation + 1
    assert (event.marketo_enabled, event.marketo_checked_at, event.marketo_check_digest) == (
        False, None, None,
    )
    assert (await _row(lead_id)).reevaluate_at is not None  # marked for the sweep
    async with SessionLocal() as db:
        [*_, activity] = (
            await db.execute(
                select(AdminActivity)
                .where(AdminActivity.action == "event.marketo_settings_changed")
                .order_by(AdminActivity.occurred_at)
            )
        ).scalars()
    assert {"marketo_hot_member_status", "marketo_enabled", "marketo_checked_at"} <= set(
        activity.changed_fields
    )


async def test_a_row_with_no_status_on_record_gets_the_hot_upgrade_on_the_next_run(stub):
    """The deploy-window gap: a hot lead synced before per-lead statuses, so its row has NULL
    `sent_member_status` and the event's generation. Setting the hot status marks every row,
    so the next run sends the hot status."""
    owner = await _owner()
    event_id = await _event(owner, stub.fingerprint)
    lead_id = await _synced_lead(stub, event_id, owner, hot_flag=True)
    assert await _marketo_status(stub, lead_id) == STATUS
    await _sql(
        "UPDATE marketo_sync SET sent_member_status = NULL, sent_program_id = NULL "
        "WHERE lead_id = :id",
        id=lead_id,
    )
    await _tick(stub)
    assert await _marketo_status(stub, lead_id) == STATUS  # no generation change: no call yet

    await _save(owner, event_id, hot_member_status=HOT)
    await _check(stub, owner, event_id)
    await _save(owner, event_id, enabled=True)
    await _tick(stub)
    assert await _marketo_status(stub, lead_id) == HOT
    row = await _row(lead_id)
    assert (row.state, row.sent_member_status, row.membership_outcome) == (
        "synced", HOT, "applied",
    )


# --- the Marketo page ---------------------------------------------------------------------- #


class SharedStub(StubMarketoClient):
    async def aclose(self):
        pass


@pytest.fixture
def portal_stub(monkeypatch):
    monkeypatch.setattr(settings, "marketo_provider", "stub")
    monkeypatch.setattr(settings, "marketo_base_url", "https://mkto.example")
    monkeypatch.setattr(settings, "marketo_client_id", "scanme-status-tests")
    client = SharedStub()
    monkeypatch.setattr(marketo, "get_marketo_client", lambda: client)
    return client


async def _signed_in(browser, fp, **event):
    await web_login(browser, "owner@example.com")
    owner = (await _web_owner()).id
    return owner, await _event(owner, fp, **event)


def _revision(page) -> str:
    return re.search(r'name="expected_revision" value="(\d+)"', page.text).group(1)


def _select(page, name) -> str | None:
    found = re.search(rf'<select id="{name}".*?</select>', page.text, re.S)
    return found and found.group(0)


def _options(page, name) -> list[tuple[str, str, bool]]:
    """(value, label, selected) of each option of the select."""
    return [
        (value, label, bool(selected))
        for value, selected, label in re.findall(
            r'<option value="([^"]*)"( selected)?>([^<]*)</option>', _select(page, name)
        )
    ]


async def _post(browser, event_id, page, **values):
    body = {
        "csrf_token": csrf(page),
        "expected_revision": _revision(page),
        "program_id": str(PROGRAM),
        "member_status": STATUS,
        "hot_member_status": "",
    }
    return await browser.post(
        f"/admin/events/{event_id}/marketo", headers={"Origin": ORIGIN}, data=body | values
    )


async def test_the_status_lists_follow_the_cached_channel(browser, portal_stub):
    _with(portal_stub, ChannelStatus(UNMARKED, 40, None, None))
    owner, event_id = await _signed_in(browser, portal_stub.fingerprint)
    await _check(portal_stub, owner, event_id)  # a passing Check caches the channel
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    member, hot = _options(page, "member_status"), _options(page, "hot_member_status")
    assert ("Visited Booth", "Visited Booth (step 30)", True) in member
    assert ("Visited Booth - Hot Lead", "Visited Booth - Hot Lead (step 30, success)", False) in (
        member
    )
    assert (UNMARKED, f"{UNMARKED} (step 40)", False) in member  # `hidden` null: listed
    assert STUB_HIDDEN_STATUS not in {value for value, _, _ in member + hot}
    assert hot[0] == ("", "No hot-lead status", True)
    assert [value for value, _, _ in member] == [value for value, _, _ in hot[1:]]
    assert 'id="member_status" name="member_status" type="text"' not in page.text
    assert SELECT_HELP in page.text

    # The JSON key left out entirely is visible too.
    await _sql(
        "UPDATE marketo_channel SET statuses = CAST(:s AS jsonb)",
        s='[{"name": "Visited Booth", "step": 30}, {"name": "Gone", "step": 40, "hidden": true}]',
    )
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    assert [v for v, _, _ in _options(page, "member_status")] == ["Visited Booth"]


async def test_a_program_not_in_the_cache_gets_text_fields(browser, portal_stub):
    _, event_id = await _signed_in(browser, portal_stub.fingerprint, enabled=False)
    await _sql("UPDATE event SET marketo_program_id = 4821 WHERE id = :id", id=event_id)
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    assert _select(page, "member_status") is None and _select(page, "hot_member_status") is None
    assert '<input id="member_status" name="member_status" type="text"' in page.text
    assert '<input id="hot_member_status" name="hot_member_status" type="text"' in page.text
    assert SELECT_HELP not in page.text


async def test_with_marketo_disabled_the_fields_are_text(browser):
    owner, event_id = await _signed_in(browser, "unused", enabled=False)
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    assert _select(page, "member_status") is None
    r = await _post(browser, event_id, page, hot_member_status=HOT)
    assert r.status_code == 303, r.text
    assert (await _get(event_id)).marketo_hot_member_status == HOT


async def test_a_saved_status_the_list_does_not_offer_stays_chosen(browser, portal_stub):
    owner, event_id = await _signed_in(browser, portal_stub.fingerprint)
    await _check(portal_stub, owner, event_id)
    await _sql("UPDATE event SET marketo_hot_member_status = :h WHERE id = :id",
               id=event_id, h=STUB_HIDDEN_STATUS)
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    [chosen] = [o for o in _options(page, "hot_member_status") if o[2]]
    assert chosen == (
        STUB_HIDDEN_STATUS, f"{STUB_HIDDEN_STATUS} (not in the channel’s list)", True
    )


async def test_a_stale_cache_is_refreshed_by_check(browser, portal_stub):
    owner, event_id = await _signed_in(browser, portal_stub.fingerprint)
    await _check(portal_stub, owner, event_id)
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    assert "Booked a Meeting" not in page.text
    _with(portal_stub, ChannelStatus("Booked a Meeting", 70, True, False))
    async with SessionLocal() as db:
        before = (await db.execute(select(MarketoChannel.fetched_at))).scalar_one()
    await _check(portal_stub, owner, event_id)
    async with SessionLocal() as db:
        after = (await db.execute(select(MarketoChannel.fetched_at))).scalar_one()
    assert after > before
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    assert ("Booked a Meeting", "Booked a Meeting (step 70, success)", False) in _options(
        page, "hot_member_status"
    )


async def test_the_form_saves_the_hot_status_and_refuses_the_member_status(browser, portal_stub):
    owner, event_id = await _signed_in(browser, portal_stub.fingerprint)
    await _check(portal_stub, owner, event_id)
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    r = await _post(browser, event_id, page, hot_member_status=STATUS)
    assert r.status_code == 422 and SAME in r.text
    assert (await _get(event_id)).marketo_hot_member_status is None

    generation = (await _get(event_id)).marketo_config_generation
    r = await _post(browser, event_id, page, hot_member_status=HOT, enabled="on")
    assert r.status_code == 303, r.text
    event = await _get(event_id)
    assert (event.marketo_hot_member_status, event.marketo_enabled) == (HOT, False)
    assert event.marketo_config_generation == generation + 1

    page = await browser.get(f"/admin/events/{event_id}/marketo")
    assert (HOT, f"{HOT} (step 30, success)", True) in _options(page, "hot_member_status")
    r = await _post(browser, event_id, page, hot_member_status="")
    assert r.status_code == 303, r.text
    assert (await _get(event_id)).marketo_hot_member_status is None


async def test_the_page_and_the_check_sentence_show_the_hot_status(browser, portal_stub):
    owner, event_id = await _signed_in(browser, portal_stub.fingerprint)
    await _sql("UPDATE event SET marketo_hot_member_status = :h WHERE id = :id",
               id=event_id, h=HOT)
    await _check(portal_stub, owner, event_id)
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    assert (
        "for this connection, program, and status, and for the hot-lead status "
        f"{HOT}." in page.text
    )
    assert f"<dt>Hot-lead status</dt><dd>{HOT}</dd>" in page.text
    await _sql("UPDATE event SET marketo_hot_member_status = NULL, marketo_check_digest = :d "
               "WHERE id = :id",
               id=event_id, d=marketo_sync.check_digest(portal_stub.fingerprint, PROGRAM, STATUS))
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    assert "for this connection, program, and status." in page.text
    assert "<dt>Hot-lead status</dt>" not in page.text


async def test_the_checked_program_shows_no_hot_status_once_the_form_changes_it(
    browser, portal_stub
):
    """The section says what the last passing Check read: a hot status saved after that Check
    is not shown there."""
    owner, event_id = await _signed_in(browser, portal_stub.fingerprint)
    await _sql("UPDATE event SET marketo_hot_member_status = :h WHERE id = :id",
               id=event_id, h=HOT)
    await _check(portal_stub, owner, event_id)

    def checked_section(page) -> str:
        found = re.search(
            r"Program, as the last passing Check read it</h3>.*?</dl>", page.text, re.S
        )
        return found.group(0)

    page = await browser.get(f"/admin/events/{event_id}/marketo")
    assert "<dt>Hot-lead status</dt>" in checked_section(page)
    r = await _post(browser, event_id, page, hot_member_status=LATER)
    assert r.status_code == 303, r.text
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    assert "<dt>Hot-lead status</dt>" not in checked_section(page)


async def test_lead_rows_name_the_status_sent(browser, portal_stub):
    owner, event_id = await _signed_in(browser, portal_stub.fingerprint)
    applied = await _lead(event_id, owner, email="applied@example.com")
    skipped = await _lead(event_id, owner, email="skipped@example.com")
    await sweep_marketo_eligibility({})
    for lead_id, outcome, sent in (
        (applied, "applied", HOT),
        (skipped, "already_at_or_past", STATUS),
    ):
        await _sql(
            "UPDATE marketo_sync SET state = 'synced', phase = 'complete', sent_mode = 'live', "
            "upsert_outcome = 'updated', membership_outcome = :m, sent_member_status = :s, "
            "sent_program_id = :p, last_attempt_at = :t WHERE lead_id = :id",
            id=lead_id, m=outcome, s=sent, p=PROGRAM, t=datetime.now(UTC),
        )
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    assert f"Updated in Marketo, added to the program as {HOT}" in page.text
    assert (
        f"Updated in Marketo, Marketo skipped {STATUS}: it says this person is already at that "
        "step or later" in page.text
    )


def test_the_config_hold_help_uses_the_pause_wording():
    text = _HOLD_HELP["marketo_config"]
    assert "did not find" not in text
    assert text.startswith("Marketo refused the member status for the program’s channel.")
