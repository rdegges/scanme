"""The Marketo call budgets (app.core.marketo_budget): the rolling 20-second window and the
optional daily budget in `marketo_call_usage`, through the client's `before_call` hook.

No test reaches Marketo: runs use StubMarketoClient, and the live client's test answers from
httpx.MockTransport. What a pass proves: scanme refuses a request before it is recorded or
sent once its own budget is spent, every request a client sends (the token request included)
counts, and two processes never both take the last daily unit. It does not prove that the
instance has quota left; Marketo's 606 and 607 stay the real signals.
"""

import asyncio
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import func, select

from app import worker
from app.config import Settings, settings
from app.core import marketo_budget, marketo_sync
from app.core.marketo import (
    LiveMarketoClient,
    MarketoError,
    StubMarketoClient,
    get_marketo_client,
)
from app.core.marketo_budget import WINDOW_SECONDS, CallBudget, budget_day, next_reset, reserve
from app.core.security import now
from app.database import SessionLocal
from app.deps import CurrentUser
from app.models import MarketoCallUsage
from tests.test_marketo_sync import PROGRAM, STATUS, _event, _owner, _row, _sql
from tests.test_marketo_worker import _assert_synced, _queued, _run


@pytest.fixture
def marketo_on(monkeypatch):
    monkeypatch.setattr(settings, "marketo_provider", "stub")
    monkeypatch.setattr(settings, "marketo_base_url", "https://mkto.example")
    monkeypatch.setattr(settings, "marketo_client_id", "scanme-tests")


@pytest.fixture
def stub(marketo_on):
    return StubMarketoClient()


class _Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


async def _usage() -> dict:
    async with SessionLocal() as db:
        return dict((await db.execute(select(MarketoCallUsage.day, MarketoCallUsage.used))).all())


async def _spend(budget: int) -> None:
    """Today's budget day is already at `budget`."""
    async with SessionLocal() as db, db.begin():
        db.add(MarketoCallUsage(day=budget_day(now()), used=budget))


# --- the budget day ------------------------------------------------------------------------- #


def test_the_budget_day_starts_at_midnight_utc_minus_six():
    before = datetime(2026, 11, 3, 5, 59, 59, tzinfo=UTC)
    at = datetime(2026, 11, 3, 6, 0, tzinfo=UTC)
    assert budget_day(before).isoformat() == "2026-11-02"
    assert budget_day(at).isoformat() == "2026-11-03"
    assert next_reset(before) == at
    assert next_reset(at) == at + timedelta(days=1)
    # Fixed: no daylight-saving shift in summer.
    summer = datetime(2026, 7, 1, 5, 30, tzinfo=UTC)
    assert next_reset(summer) == datetime(2026, 7, 1, 6, 0, tzinfo=UTC)


# --- the settings --------------------------------------------------------------------------- #


def test_the_window_is_80_by_default_and_must_stay_within_marketos_100():
    assert Settings(_env_file=None).marketo_calls_per_20s == 80
    for ok in (10, 100):
        assert Settings(_env_file=None, marketo_calls_per_20s=ok).marketo_calls_per_20s == ok
    for bad in (0, 9, 101):  # under 10, an event's push cannot fit in one window
        with pytest.raises(ValidationError, match="MARKETO_CALLS_PER_20S"):
            Settings(_env_file=None, marketo_calls_per_20s=bad)


def test_the_daily_budget_is_unset_by_default_and_blank_is_unset():
    assert Settings(_env_file=None).marketo_daily_call_budget is None
    assert Settings(_env_file=None, marketo_daily_call_budget=" ").marketo_daily_call_budget is None
    assert Settings(_env_file=None, marketo_daily_call_budget="0").marketo_daily_call_budget == 0
    with pytest.raises(ValidationError, match="MARKETO_DAILY_CALL_BUDGET"):
        Settings(_env_file=None, marketo_daily_call_budget=-1)


def test_every_client_the_app_builds_carries_the_configured_budgets(marketo_on, monkeypatch):
    monkeypatch.setattr(settings, "marketo_calls_per_20s", 7)
    monkeypatch.setattr(settings, "marketo_daily_call_budget", 9)
    client = get_marketo_client()
    assert isinstance(client.before_call, CallBudget)
    assert (client.before_call.per_20s, client.before_call.daily) == (7, 9)
    monkeypatch.setattr(settings, "marketo_provider", "disabled")
    assert get_marketo_client() is None


async def test_the_clients_of_one_process_share_one_window(marketo_on, monkeypatch):
    """Each portal Check builds and closes its own client: they still count together."""
    monkeypatch.setattr(marketo_budget, "PROCESS_WINDOW", marketo_budget.Window())
    monkeypatch.setattr(settings, "marketo_calls_per_20s", 10)
    clients = [get_marketo_client() for _ in range(11)]
    for client in clients[:10]:
        await client.check(PROGRAM, STATUS)
    with pytest.raises(MarketoError) as raised:
        await clients[10].check(PROGRAM, STATUS)
    assert raised.value.code == "call_budget"
    assert clients[10].calls == []


# --- the daily reservation ------------------------------------------------------------------ #


async def test_two_sessions_racing_for_the_last_unit_take_it_once():
    await _spend(4)
    first, second = SessionLocal(), SessionLocal()
    try:
        await first.begin()
        assert await reserve(first, 5, now())  # holds the row lock until it commits
        await second.begin()
        racing = asyncio.create_task(reserve(second, 5, now()))
        await asyncio.sleep(0.3)
        assert not racing.done()  # it waits on the first session's row lock
        await first.commit()
        assert await asyncio.wait_for(racing, timeout=20) is False
        await second.commit()
    finally:
        await first.close()
        await second.close()
    assert await _usage() == {budget_day(now()): 5}


async def test_two_processes_inserting_the_first_unit_take_it_once():
    # No row for the day yet: the second insert waits on the first one's key.
    results = await asyncio.gather(
        *(CallBudget(80, 1)() for _ in range(2)), return_exceptions=True
    )
    assert results.count(None) == 1
    [refused] = [r for r in results if r is not None]
    assert isinstance(refused, MarketoError) and refused.code == "daily_budget"
    assert await _usage() == {budget_day(now()): 1}


async def test_a_budget_of_zero_refuses_every_request_and_writes_nothing():
    with pytest.raises(MarketoError) as raised:
        await CallBudget(80, 0)()
    assert raised.value.code == "daily_budget"
    assert await _usage() == {}


# --- the window ----------------------------------------------------------------------------- #


async def test_the_window_refuses_the_request_past_the_limit_until_20_seconds_pass():
    clock = _Clock()
    budget = CallBudget(2, None, clock=clock)
    await budget()
    clock.t = 5.0
    await budget()
    with pytest.raises(MarketoError) as raised:
        await budget()
    assert raised.value.code == "call_budget"
    clock.t = WINDOW_SECONDS  # the first request left the window
    await budget()
    with pytest.raises(MarketoError):
        await budget()


async def test_a_request_waiting_on_its_reservation_holds_a_slot_and_is_timed_when_sent():
    """A slow reservation must not make the window forget a request: the slot is held while it
    waits, and the request counts for 20 seconds from when it is sent, not from the wait."""
    clock = _Clock()
    window = marketo_budget.Window()
    entered, release = asyncio.Event(), asyncio.Event()

    class SlowSessions:
        def __call__(self):
            return self

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def begin(self):
            return self

        async def execute(self, *args, **kwargs):
            entered.set()
            await release.wait()

            class Reserved:
                def first(self):
                    return (1,)

            return Reserved()

    slow = CallBudget(2, 5, window=window, sessions=SlowSessions(), clock=clock)
    other = CallBudget(2, None, window=window, clock=clock)
    waiting = asyncio.create_task(slow())
    await asyncio.wait_for(entered.wait(), timeout=5)
    await other()  # one slot left, held by the waiting request
    with pytest.raises(MarketoError) as raised:
        await other()
    assert raised.value.code == "call_budget"
    clock.t = 19.0
    release.set()
    await waiting  # sent at 19 s
    clock.t = 20.0  # the request sent at 0 s left the window; the one sent at 19 s did not
    await other()
    with pytest.raises(MarketoError):
        await other()


async def test_a_refused_daily_reservation_gives_its_window_slot_back():
    await _spend(1)
    clock = _Clock()
    budget = CallBudget(1, 1, clock=clock)
    for _ in range(3):
        with pytest.raises(MarketoError) as raised:
            await budget()
        assert raised.value.code == "daily_budget"  # never call_budget: no slot was kept


# --- the sync run --------------------------------------------------------------------------- #


async def test_with_the_daily_budget_spent_a_run_makes_no_call_and_waits_for_the_next_day(stub):
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint)
    await _spend(10)
    stub.before_call = CallBudget(80, 10)
    run = await _run(stub)
    assert (run.claimed, run.synced, stub.calls) == (1, 0, [])
    row = await _row(lead_id)
    assert (row.state, row.claim_token, row.attempts) == ("queued", None, 0)
    assert row.last_error == "Marketo daily_budget: scanme's daily call budget is spent"
    assert next_reset(now()) <= row.next_attempt_at <= next_reset(now()) + timedelta(minutes=10)
    assert await _usage() == {budget_day(now()): 10}  # a refusal writes nothing


async def test_every_request_of_a_run_reserves_one_unit(stub):
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint)
    stub.before_call = CallBudget(80, 100)
    run = await _run(stub)
    assert stub.calls == ["lookup", "upsert_by_email", "set_program_status"]
    assert run.calls == 3
    assert await _usage() == {budget_day(now()): 3}
    _assert_synced(await _row(lead_id))


async def test_the_budget_running_out_mid_run_stops_it_like_a_607(stub):
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint)
    stub.before_call = CallBudget(80, 1)  # the lookup only
    await _run(stub)
    assert stub.calls == ["lookup"]
    row = await _row(lead_id)
    assert (row.state, row.attempts) == ("queued", 0)  # a throttle costs no attempt
    assert row.next_attempt_at >= next_reset(now())


async def test_the_window_stops_a_run_at_the_limit_and_the_next_tick_resumes(stub):
    owner = await _owner()
    _, first = await _queued(owner, stub.fingerprint, "first.event@example.com")
    _, second = await _queued(owner, stub.fingerprint, "second.event@example.com")
    clock = _Clock()
    stub.before_call = CallBudget(3, None, clock=clock)  # one event: lookup, upsert, membership
    run = await _run(stub)
    assert (run.claimed, run.synced, run.calls) == (2, 1, 3)
    rows = [await _row(first), await _row(second)]
    [waiting] = [r for r in rows if r.state != "synced"]
    # Given back as the old per-run ceiling did: no attempt spent, no error, due at once.
    assert (waiting.state, waiting.attempts, waiting.last_error) == ("queued", 0, None)
    assert (await _run(stub)).calls == 0  # the same window: nothing is sent
    clock.t += WINDOW_SECONDS
    assert (await _run(stub)).synced == 1
    _assert_synced(await _row(waiting.lead_id))


async def test_an_unset_daily_budget_writes_no_reservation(stub):
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint)
    stub.before_call = CallBudget(80, None)
    await _run(stub)
    _assert_synced(await _row(lead_id))
    assert await _usage() == {}


async def test_with_marketo_disabled_a_daily_budget_writes_nothing(monkeypatch):
    monkeypatch.setattr(settings, "marketo_daily_call_budget", 5)
    ctx = {}
    await worker.marketo_startup(ctx)
    assert ctx["marketo"] is None
    assert await worker.sync_marketo_leads(ctx) == 0
    assert await _usage() == {}


async def test_a_budget_set_then_unset_then_set_again_keeps_the_days_count(stub):
    """A to B to A: the counter outlives a restart without the budget."""
    owner = await _owner()
    _, one = await _queued(owner, stub.fingerprint, "one@example.com")
    stub.before_call = CallBudget(80, 3)
    await _run(stub)
    _assert_synced(await _row(one))
    assert await _usage() == {budget_day(now()): 3}

    _, two = await _queued(owner, stub.fingerprint, "two@example.com")
    stub.before_call = CallBudget(80, None)  # unset: calls go out, nothing is counted
    await _run(stub)
    _assert_synced(await _row(two))
    assert await _usage() == {budget_day(now()): 3}

    _, three = await _queued(owner, stub.fingerprint, "three@example.com")
    stub.before_call = CallBudget(80, 3)  # set again: the day is still spent
    stub.calls.clear()
    await _run(stub)
    assert stub.calls == []
    assert (await _row(three)).last_error.startswith("Marketo daily_budget")


# --- Check, and the live client ------------------------------------------------------------- #


async def test_with_the_daily_budget_spent_check_fails_without_a_call(stub):
    owner = await _owner()
    event_id = await _event(owner, "unused", enabled=False)
    await _sql(
        "UPDATE event SET marketo_program_id = :p, marketo_member_status = :s WHERE id = :id",
        p=PROGRAM, s=STATUS, id=event_id,
    )
    await _spend(2)
    stub.before_call = CallBudget(80, 2)
    with pytest.raises(MarketoError) as raised:
        await marketo_sync.check_event(
            stub, actor=CurrentUser(id=owner, role="owner"), request_id="t", event_id=event_id
        )
    assert raised.value.code == "daily_budget"
    assert stub.calls == []


async def test_the_live_client_counts_its_token_request_and_refuses_before_sending():
    sent = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.path)
        if request.url.path == "/identity/oauth/token":
            return httpx.Response(200, json={"access_token": "t", "expires_in": 3600})
        return httpx.Response(200, json={"success": True, "result": [{"channel": "Events"}]})

    live = Settings(
        _env_file=None,
        marketo_provider="live",
        marketo_base_url="https://123-ABC-456.mktorest.com",
        marketo_client_id="client-id",
        marketo_client_secret="client-secret",
    )
    client = LiveMarketoClient(live, httpx.AsyncClient(transport=httpx.MockTransport(answer)))
    client.before_call = CallBudget(80, 2)  # the token and the program; not the channel
    try:
        with pytest.raises(MarketoError) as raised:
            await client.check(PROGRAM, STATUS)
    finally:
        await client.aclose()
    assert raised.value.code == "daily_budget"
    assert sent == ["/identity/oauth/token", f"/rest/asset/v1/program/{PROGRAM}.json"]
    assert client.calls == ["token", "check"]
    assert await _usage() == {budget_day(now()): 2}


def test_the_daily_budget_backoff_ends_at_the_next_budget_day():
    wait = marketo_sync.backoff(MarketoError("daily_budget"), 3)
    until = now() + wait
    assert next_reset(now()) <= until <= next_reset(now()) + timedelta(minutes=10, seconds=1)


async def test_usage_rows_count_requests_by_budget_day(monkeypatch):
    late = datetime(2026, 11, 3, 5, 59, tzinfo=UTC)
    monkeypatch.setattr(marketo_budget, "now", lambda: late)
    await CallBudget(80, 10)()
    monkeypatch.setattr(marketo_budget, "now", lambda: late + timedelta(minutes=2))
    await CallBudget(80, 10)()
    async with SessionLocal() as db:
        total = (await db.execute(select(func.sum(MarketoCallUsage.used)))).scalar_one()
    assert total == 2
    assert set(await _usage()) == {budget_day(late), budget_day(late + timedelta(minutes=2))}
