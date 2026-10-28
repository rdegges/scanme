"""Edges of the Marketo call budgets (app.core.marketo_budget) that test_marketo_budget does
not reach: a window slot is never leaked by a failed or cancelled reservation, concurrent
requests never overshoot the window, the live client counts every request of an operation (a
token refetch after 601, every lookup page), a run cut by the window mid-event still syncs
the row later at no attempt, the settings parse from the environment, and the portal's Check
shows both refusals.

No test reaches Marketo: runs use StubMarketoClient, and the live client answers from
httpx.MockTransport. A pass proves scanme's own accounting; it says nothing about the
instance's real quota.
"""

import asyncio

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import select

from app.config import Settings, settings
from app.core import marketo, marketo_budget
from app.core.marketo import LiveMarketoClient, MarketoError, StubMarketoClient
from app.core.marketo_budget import WINDOW_SECONDS, CallBudget, budget_day, reserve
from app.core.security import now
from app.database import SessionLocal
from app.models import MarketoCallUsage
from tests.test_marketo_sync import PROGRAM, STATUS, _owner, _row, _sql
from tests.test_marketo_worker import _assert_synced, _queued, _run
from tests.test_web_auth import browser as browser  # noqa: PLC0414 — reused fixture
from tests.test_web_marketo import SharedStub, _check, _signed_in
from tests.test_web_marketo import marketo_on as marketo_on  # noqa: PLC0414 — reused fixture


class _Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


async def _usage() -> dict:
    async with SessionLocal() as db:
        return dict((await db.execute(select(MarketoCallUsage.day, MarketoCallUsage.used))).all())


class _FailingSessions:
    """A session factory whose execute raises `exc` (a database outage), or waits forever."""

    def __init__(self, exc: BaseException | None = None):
        self.exc = exc
        self.entered = asyncio.Event()

    def __call__(self):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def begin(self):
        return self

    async def execute(self, *args, **kwargs):
        self.entered.set()
        if self.exc is not None:
            raise self.exc
        await asyncio.Event().wait()


def _live(answer) -> LiveMarketoClient:
    s = Settings(
        _env_file=None,
        marketo_provider="live",
        marketo_base_url="https://123-ABC-456.mktorest.com",
        marketo_client_id="client-id",
        marketo_client_secret="client-secret",
    )
    return LiveMarketoClient(s, httpx.AsyncClient(transport=httpx.MockTransport(answer)))


# --- the window never leaks a slot ---------------------------------------------------------- #


async def test_a_reservation_that_raises_gives_its_slot_back_and_records_no_send():
    window = marketo_budget.Window()
    budget = CallBudget(1, 5, window=window, sessions=_FailingSessions(RuntimeError("db down")))
    for _ in range(3):  # a leaked slot would make the 2nd try a call_budget refusal
        with pytest.raises(RuntimeError, match="db down"):
            await budget()
    assert (window.pending, list(window.sent)) == (0, [])


async def test_a_cancelled_reservation_gives_its_slot_back_and_records_no_send():
    """The sync run's per-call timeout (asyncio.timeout) also covers the reservation."""
    window = marketo_budget.Window()
    sessions = _FailingSessions()  # waits forever
    budget = CallBudget(1, 5, window=window, sessions=sessions)
    task = asyncio.create_task(budget())
    await asyncio.wait_for(sessions.entered.wait(), timeout=5)
    assert window.pending == 1
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (window.pending, list(window.sent)) == (0, [])
    await CallBudget(1, None, window=window)()  # the one slot is free again


async def test_concurrent_requests_with_a_daily_budget_never_overshoot_the_window():
    """Ten requests start at once against a window of four with real reservations: exactly
    four pass, the rest are refused by the window, and only the four reserve a unit."""
    window = marketo_budget.Window()
    budgets = [CallBudget(4, 100, window=window, clock=lambda: 0.0) for _ in range(10)]
    results = await asyncio.gather(*(b() for b in budgets), return_exceptions=True)
    assert results.count(None) == 4
    refused = [r for r in results if r is not None]
    assert all(isinstance(r, MarketoError) and r.code == "call_budget" for r in refused)
    assert (len(window.sent), window.pending) == (4, 0)
    assert await _usage() == {budget_day(now()): 4}


async def test_a_window_refusal_reserves_no_daily_unit():
    window = marketo_budget.Window()
    budget = CallBudget(1, 100, window=window, clock=lambda: 0.0)
    await budget()
    with pytest.raises(MarketoError) as raised:
        await budget()
    assert raised.value.code == "call_budget"
    assert await _usage() == {budget_day(now()): 1}


async def test_a_budget_lowered_below_the_days_usage_refuses_and_writes_nothing():
    async with SessionLocal() as db, db.begin():
        db.add(MarketoCallUsage(day=budget_day(now()), used=10))
    async with SessionLocal() as db, db.begin():
        assert await reserve(db, 5, now()) is False
    assert await _usage() == {budget_day(now()): 10}


# --- the live client counts requests, not operations ---------------------------------------- #


async def test_a_token_refetch_after_601_counts_both_tokens_and_both_sends():
    sent = []
    program_calls = [0]

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.path)
        if request.url.path == "/identity/oauth/token":
            return httpx.Response(200, json={"access_token": "t", "expires_in": 3600})
        if request.url.path.startswith("/rest/asset/v1/program/"):
            program_calls[0] += 1
            if program_calls[0] == 1:
                return httpx.Response(
                    200, json={"success": False, "errors": [{"code": "601", "message": "x"}]}
                )
        return httpx.Response(200, json={"success": True, "result": [{"channel": "Events"}]})

    client = _live(answer)
    client.before_call = CallBudget(80, 3)  # token, program (601), token again; not the retry
    try:
        with pytest.raises(MarketoError) as raised:
            await client.check(PROGRAM, STATUS)
    finally:
        await client.aclose()
    assert raised.value.code == "daily_budget"
    assert client.calls == ["token", "check", "token"]
    assert len(sent) == 3  # the refused retry never left the process
    assert await _usage() == {budget_day(now()): 3}


async def test_every_lookup_page_is_a_request_and_the_window_can_stop_a_lookup_between_pages():
    sent = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.path)
        if request.url.path == "/identity/oauth/token":
            return httpx.Response(200, json={"access_token": "t", "expires_in": 3600})
        page = {"success": True, "result": [], "nextPageToken": f"p{len(sent)}"}
        return httpx.Response(200, json=page)

    client = _live(answer)
    client.before_call = CallBudget(3, None, clock=lambda: 0.0)  # token + two pages
    try:
        with pytest.raises(MarketoError) as raised:
            await client.lookup(["a@example.com"])
    finally:
        await client.aclose()
    assert raised.value.code == "call_budget"
    assert client.calls == ["token", "lookup", "lookup"]
    assert len(sent) == 3


async def test_a_daily_budget_of_zero_stops_the_live_client_before_the_token_request():
    sent = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.path)
        return httpx.Response(500)

    client = _live(answer)
    client.before_call = CallBudget(80, 0)
    try:
        with pytest.raises(MarketoError) as raised:
            await client.check(PROGRAM, STATUS)
    finally:
        await client.aclose()
    assert raised.value.code == "daily_budget"
    assert (sent, client.calls) == ([], [])
    assert await _usage() == {}


# --- the sync run cut mid-event ------------------------------------------------------------- #


@pytest.fixture
def stub(monkeypatch):
    monkeypatch.setattr(settings, "marketo_provider", "stub")
    monkeypatch.setattr(settings, "marketo_base_url", "https://mkto.example")
    monkeypatch.setattr(settings, "marketo_client_id", "scanme-tests")
    return StubMarketoClient()


@pytest.mark.parametrize(
    "limit, sent",
    [(1, ["lookup"]), (2, ["lookup", "upsert_by_email"])],
    ids=["before-upsert", "before-membership"],
)
async def test_a_window_cut_mid_event_costs_no_attempt_and_the_next_window_finishes_it(
    stub, limit, sent
):
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint)
    clock = _Clock()
    stub.before_call = CallBudget(limit, None, clock=clock)
    run = await _run(stub)
    assert (run.synced, stub.calls) == (0, sent)
    row = await _row(lead_id)
    assert (row.state, row.attempts, row.claim_token, row.last_error) == ("queued", 0, None, None)
    clock.t += WINDOW_SECONDS
    stub.before_call = CallBudget(3, None, clock=clock)
    await _run(stub)
    _assert_synced(await _row(lead_id))
    assert len(stub.people) == 1  # resumed onto the same person, never a duplicate


async def test_a_database_fault_in_the_reservation_spends_the_attempt_and_frees_the_claim(stub):
    """Pins today's behavior: a reservation that raises is a fault of the run, not a throttle.
    The row backs off with its attempt spent (so a lasting fault ends in `failed`), and the
    claim is released rather than left to go stale."""
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint)
    stub.before_call = CallBudget(80, 5, sessions=_FailingSessions(RuntimeError("db down")))
    with pytest.raises(RuntimeError, match="db down"):
        await _run(stub)
    assert stub.calls == []
    row = await _row(lead_id)
    assert (row.state, row.attempts, row.claim_token) == ("queued", 1, None)
    assert row.next_attempt_at > now()


# --- the settings from the environment ------------------------------------------------------ #


def test_the_budgets_parse_from_the_environment(monkeypatch):
    monkeypatch.setenv("MARKETO_CALLS_PER_20S", "25")
    monkeypatch.setenv("MARKETO_DAILY_CALL_BUDGET", "")  # compose's ${VAR:-}
    s = Settings(_env_file=None)
    assert (s.marketo_calls_per_20s, s.marketo_daily_call_budget) == (25, None)
    monkeypatch.setenv("MARKETO_DAILY_CALL_BUDGET", "5000")
    assert Settings(_env_file=None).marketo_daily_call_budget == 5000
    for bad in ("abc", "-1", "1.5"):
        monkeypatch.setenv("MARKETO_DAILY_CALL_BUDGET", bad)
        with pytest.raises(ValidationError):
            Settings(_env_file=None)
    monkeypatch.setenv("MARKETO_DAILY_CALL_BUDGET", "")
    monkeypatch.setenv("MARKETO_CALLS_PER_20S", "")
    with pytest.raises(ValidationError):  # blank is not a default for the window
        Settings(_env_file=None)


# --- the portal's Check --------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "per_20s, daily, code, message",
    [
        (80, 0, "daily_budget", "Marketo daily_budget: scanme's daily call budget is spent."),
        (
            1,
            None,
            "call_budget",
            "Marketo call_budget: scanme's call budget for 20 seconds is spent.",
        ),
    ],
)
async def test_the_portal_check_shows_a_budget_refusal_and_sends_nothing(
    browser, marketo_on, monkeypatch, per_20s, daily, code, message
):
    client = SharedStub()
    window = marketo_budget.Window()
    client.before_call = CallBudget(per_20s, daily, window=window, clock=lambda: 0.0)
    if code == "call_budget":
        await client.before_call()  # another Check spent the window
    monkeypatch.setattr(marketo, "get_marketo_client", lambda: client)
    _, event_id = await _signed_in(browser, marketo_on, enabled=False)
    await _sql(
        "UPDATE event SET marketo_program_id = :p, marketo_member_status = :s WHERE id = :id",
        p=PROGRAM, s=STATUS, id=event_id,
    )
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    landed = await _check(browser, event_id, page, f"marketo-{code}")
    assert f"Check failed: {message}" in landed.text.replace("&#39;", "'")
    assert client.calls == [] and client.closes == 1
