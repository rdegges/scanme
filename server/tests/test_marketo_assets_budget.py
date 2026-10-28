"""The P9 asset reads under the P4 call budgets: every read, on the stub and on the live
client, asks the `before_call` hook before it is recorded or sent, and a refusal stops it.

P4 made StubMarketoClient._call async (it awaits the hook); P9's stub reads first called it
without `await`, so the hook never ran, nothing was recorded, and a refused budget let the
read through. These tests pin that seam. No test reaches Marketo: the live client answers
from httpx.MockTransport. A pass proves scanme's own accounting of asset reads, not that the
instance has quota left.
"""

import httpx
import pytest

from app.config import settings
from app.core.marketo import (
    MAX_ASSET_PAGE,
    LiveMarketoClient,
    MarketoError,
    StubMarketoClient,
    get_marketo_client,
)
from app.core.marketo_budget import WINDOW_SECONDS, CallBudget, budget_day
from app.core.security import now
from tests.marketo_contract import FOLDERS, TOKEN
from tests.test_marketo_budget import _usage
from tests.test_marketo_client import LIVE, Ledger, build, failed, ok, token
from tests.test_marketo_client_assets import READS, folder_entry
from tests.test_marketo_stub import ASSET_READS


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


# --- the stub -------------------------------------------------------------------------------- #


@pytest.mark.parametrize("operation", sorted(ASSET_READS))
async def test_each_stub_asset_read_asks_the_hook_once_before_it_is_recorded(stub, operation):
    """Regression for e03b453: the hook runs, once per read, before the call is recorded."""
    seen = []

    async def hook():
        seen.append(list(stub.calls))

    stub.before_call = hook
    await ASSET_READS[operation](stub)
    await ASSET_READS[operation](stub)
    assert seen == [[], [operation]]
    assert stub.calls == [operation, operation]


@pytest.mark.parametrize("operation", sorted(ASSET_READS))
async def test_a_spent_window_refuses_each_stub_asset_read_and_records_nothing(stub, operation):
    clock = _Clock()
    stub.before_call = CallBudget(1, None, clock=clock)
    first = await ASSET_READS[operation](stub)
    with pytest.raises(MarketoError) as raised:
        await ASSET_READS[operation](stub)
    error = raised.value
    assert (error.code, error.kind, error.retryable) == ("call_budget", "rate_limit", True)
    assert stub.calls == [operation]  # the refused read was never made
    clock.t += WINDOW_SECONDS
    assert await ASSET_READS[operation](stub) == first  # the next window lets it through
    assert stub.calls == [operation, operation]


@pytest.mark.parametrize("operation", sorted(ASSET_READS))
async def test_a_refused_stub_asset_read_leaves_its_scripted_fault_queued(stub, operation):
    """A refusal happens before the call, so it does not drain the fault meant for the call."""
    stub.fail_next(operation, MarketoError("603"))
    stub.before_call = CallBudget(80, 0)
    with pytest.raises(MarketoError) as refused:
        await ASSET_READS[operation](stub)
    assert refused.value.code == "daily_budget"
    stub.before_call = None
    with pytest.raises(MarketoError) as faulted:
        await ASSET_READS[operation](stub)
    assert faulted.value.code == "603"
    assert stub.calls == [operation]


@pytest.mark.parametrize("operation", sorted(ASSET_READS))
async def test_each_stub_asset_read_reserves_one_daily_unit(stub, operation):
    stub.before_call = CallBudget(80, 2)
    await ASSET_READS[operation](stub)
    await ASSET_READS[operation](stub)
    with pytest.raises(MarketoError) as raised:
        await ASSET_READS[operation](stub)
    assert raised.value.code == "daily_budget"
    assert stub.calls == [operation] * 2
    assert await _usage() == {budget_day(now()): 2}


BAD_STUB_READS = [
    ("get_program-zero", lambda c: c.get_program(0), ValueError),
    ("browse-negative-offset", lambda c: c.browse_programs(offset=-1), ValueError),
    ("browse-oversized", lambda c: c.browse_programs(max_return=MAX_ASSET_PAGE + 1), ValueError),
    ("folders-bad-root", lambda c: c.list_folders(0, 1), ValueError),
    ("channel-blank", lambda c: c.get_channel(" "), ValueError),
    ("channel-unsafe", lambda c: c.get_channel("ada@one.example"), MarketoError),
]


@pytest.mark.parametrize(
    ("call", "error"), [r[1:] for r in BAD_STUB_READS], ids=[r[0] for r in BAD_STUB_READS]
)
async def test_a_stub_read_refused_for_its_arguments_spends_no_budget(stub, call, error):
    asked = []

    async def hook():
        asked.append(1)

    stub.before_call = hook
    with pytest.raises(error):
        await call(stub)
    assert (asked, stub.calls) == ([], [])


async def test_the_app_built_stub_counts_asset_reads_in_the_window(marketo_on, monkeypatch):
    """get_marketo_client wires the budget in, and asset reads share the window with Checks."""
    monkeypatch.setattr(settings, "marketo_calls_per_20s", len(ASSET_READS))
    monkeypatch.setattr(settings, "marketo_daily_call_budget", None)
    reader, other = get_marketo_client(), get_marketo_client()
    for operation in sorted(ASSET_READS):
        await ASSET_READS[operation](reader)
    with pytest.raises(MarketoError) as raised:
        await other.describe_lead_fields()
    assert raised.value.code == "call_budget"
    assert (reader.calls, other.calls) == (sorted(ASSET_READS), [])


# --- the live client ------------------------------------------------------------------------- #


@pytest.fixture
def ledger():
    ledger = Ledger()
    yield ledger
    ledger.verify()


@pytest.fixture
async def live(ledger):
    client, _ = build(ledger)
    yield client
    await client.aclose()


@pytest.mark.parametrize(("route", "call"), READS, ids=[r.name for r, _ in READS])
async def test_each_live_asset_read_reserves_its_token_and_its_request(live, ledger, route, call):
    ledger.expect(TOKEN, token())
    ledger.expect(route, failed("603"), program_id=1001)
    live.before_call = CallBudget(80, 5)
    with pytest.raises(MarketoError):
        await call(live)
    assert await _usage() == {budget_day(now()): 2}


@pytest.mark.parametrize(("route", "call"), READS, ids=[r.name for r, _ in READS])
async def test_a_spent_daily_budget_stops_each_live_asset_read_before_it_is_sent(
    live, ledger, route, call
):
    ledger.expect(TOKEN, token())  # the one unit left goes to the token; the read is refused
    live.before_call = CallBudget(80, 1)
    with pytest.raises(MarketoError) as raised:
        await call(live)
    assert raised.value.code == "daily_budget"
    assert live.calls == ["token"]
    assert [r.url.path for r in ledger.requests] == ["/identity/oauth/token"]
    assert await _usage() == {budget_day(now()): 1}


@pytest.mark.parametrize(("route", "call"), READS, ids=[r.name for r, _ in READS])
async def test_a_702_asset_read_still_costs_its_unit(live, ledger, route, call):
    """'No data found' is an answer Marketo charged for: it reads as empty, but it was a call."""
    ledger.expect(TOKEN, token())
    ledger.expect(route, failed("702", "No data found"), program_id=1001)
    live.before_call = CallBudget(80, 5)
    try:
        await call(live)
    except MarketoError:
        pass  # get_program/get_channel turn an empty read into *_not_found; describe: malformed
    assert len(ledger.requests) == 2
    assert await _usage() == {budget_day(now()): 2}


async def test_the_window_stops_a_folder_tree_between_pages(live, ledger):
    """Each folder page is a request: a window of three (token + two pages) cuts the third."""
    full = [folder_entry(i, f"F{i}", 14) for i in range(1, MAX_ASSET_PAGE + 1)]
    ledger.expect(TOKEN, token())
    ledger.expect(FOLDERS, ok(full))
    ledger.expect(FOLDERS, ok(full))
    live.before_call = CallBudget(3, None, clock=lambda: 0.0)
    with pytest.raises(MarketoError) as raised:
        await live.list_folders(14, 2)
    assert raised.value.code == "call_budget"
    assert live.calls == ["token", "list_folders", "list_folders"]
    assert len(ledger.requests) == 3


async def test_a_token_refetch_on_an_asset_read_counts_every_request(live, ledger):
    """602 -> new token -> retried read: four requests, four units, nothing uncounted."""
    route, call = READS[0]
    ledger.expect(TOKEN, token("tok-1"))
    ledger.expect(route, failed("602", "Access token expired"), program_id=1001)
    ledger.expect(TOKEN, token("tok-2"))
    ledger.expect(route, failed("603"), program_id=1001)
    live.before_call = CallBudget(80, 10)
    with pytest.raises(MarketoError):
        await call(live)
    assert live.calls == ["token", "get_program", "token", "get_program"]
    assert await _usage() == {budget_day(now()): 4}


def test_the_live_and_stub_asset_tables_name_the_same_reads():
    """The parametrized tables above cover every asset read the protocol has."""
    live_ops = {r.name.removesuffix("_in_folder") for r, _ in READS}
    assert live_ops == set(ASSET_READS)


async def test_an_http_response_is_never_needed_for_a_refusal(marketo_on):
    """A live client whose transport fails every request still refuses on budget first."""

    def boom(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"sent {request.url.path}")

    client = LiveMarketoClient(LIVE, httpx.AsyncClient(transport=httpx.MockTransport(boom)))
    client.before_call = CallBudget(80, 0)
    try:
        for _, call in READS:
            with pytest.raises(MarketoError) as raised:
                await call(client)
            assert raised.value.code == "daily_budget"
    finally:
        await client.aclose()
    assert client.calls == []
