"""The live Marketo client under pressure (spec MKT-1, PR 1 part 2).

`test_marketo_client.py` pins the client against Adobe's contract. This file covers the edges:
the real `get_marketo_client` wiring, concurrent token refreshes, the Check deadline over a
token request, page-count boundaries, hostile response bodies, and base URLs that the boot
check accepts.

Every request goes to an `httpx.MockTransport`; hosts are under `.invalid` or the contract's
test host, and nothing here reaches the network.
"""

import asyncio

import httpx
import pytest

from app.config import Settings, settings
from app.core import marketo
from app.core.guardrails import live_marketo_problems
from app.core.marketo import (
    CALL_TIMEOUT,
    LiveMarketoClient,
    MarketoError,
    UnsafeRequestError,
    get_marketo_client,
    redact,
)
from tests.marketo_contract import CHANNEL, LOOKUP, PROGRAM, TOKEN
from tests.test_marketo_client import (
    LIVE,
    SECRET,
    Ledger,
    build,
    channel,
    failed,
    mismatches,
    ok,
    person,
    program,
    token,
)

OFFLINE = "https://mkto.invalid"  # RFC 2606: never resolves


@pytest.fixture
def ledger():
    ledger = Ledger()
    yield ledger
    ledger.verify()


# --- get_marketo_client's real wiring -------------------------------------------------------- #


@pytest.fixture
def offline_httpx(monkeypatch):
    """Every httpx.AsyncClient the module builds gets a MockTransport; the kwargs are kept."""
    built: list[dict] = []
    real = httpx.AsyncClient

    def handler(request):
        if request.url.path == TOKEN.path:
            return token("tok-wired")
        return ok([])

    def factory(**kwargs):
        built.append(kwargs)
        return real(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(marketo.httpx, "AsyncClient", factory)
    return built


def _live_settings(monkeypatch, base=OFFLINE):
    monkeypatch.setattr(settings, "marketo_provider", "live")
    monkeypatch.setattr(settings, "marketo_base_url", base)
    monkeypatch.setattr(settings, "marketo_client_id", "client-id")
    monkeypatch.setattr(settings, "marketo_client_secret", SECRET)


async def test_the_configured_client_has_the_deadline_backstop_and_the_url_guard(
    monkeypatch, offline_httpx
):
    _live_settings(monkeypatch)
    live = get_marketo_client()
    try:
        (kwargs,) = offline_httpx
        assert kwargs["timeout"] == CALL_TIMEOUT
        http = live._http
        assert http.follow_redirects is False  # a redirect is http_status, never followed
        assert http.event_hooks["request"][-1] is marketo._refuse_unsafe_url
        with pytest.raises(UnsafeRequestError):
            await http.get(f"{OFFLINE}/x?access_token=abc")
        assert await live.lookup(["a@one.example"]) == []
        assert live.calls == ["token", "lookup"]
    finally:
        await live.aclose()
    assert live._http.is_closed


@pytest.mark.parametrize("missing", ["marketo_base_url", "marketo_client_secret"])
def test_incomplete_settings_raise_before_an_http_client_exists(
    monkeypatch, offline_httpx, missing
):
    """get_marketo_client checks first, so a refused start leaves no client to close."""
    _live_settings(monkeypatch)
    monkeypatch.setattr(settings, missing, "")
    with pytest.raises(ValueError, match=missing.upper()):
        get_marketo_client()
    assert offline_httpx == []


# --- token concurrency and deadlines --------------------------------------------------------- #


def _route_for(request: httpx.Request):
    if request.url.path == TOKEN.path:
        return TOKEN
    if request.url.path == LOOKUP.path and request.url.params.get("_method") == "GET":
        return LOOKUP
    raise AssertionError(f"unexpected request {request.method} {request.url.path}")


async def test_concurrent_token_errors_refetch_the_token_once():
    """Two calls that both get 601 on the same token: the first refetches, the second sees the
    new token and does not fetch a third (`_forget` compares the token it used)."""
    issued: list[str] = []
    problems: list[str] = []

    async def handle(request):
        route = _route_for(request)
        problems.extend(mismatches(route, request, None))
        if route is TOKEN:
            issued.append(f"tok-{len(issued) + 1}")
            await asyncio.sleep(0)
            return token(issued[-1])
        await asyncio.sleep(0)  # let the other call reach Marketo on the same token
        if request.headers["authorization"] == "Bearer tok-1":
            return failed("601")
        return ok([])

    http = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    live = LiveMarketoClient(LIVE, http)
    try:
        await asyncio.gather(live.lookup(["a@one.example"]), live.lookup(["b@one.example"]))
    finally:
        await live.aclose()
    assert problems == []
    assert issued == ["tok-1", "tok-2"]
    assert live.calls.count("token") == 2 and live.calls.count("lookup") == 4


async def test_check_deadline_covers_a_slow_token_request_and_frees_the_token_lock(ledger):
    """CHECK_TIMEOUT bounds the whole Check, a token request included. The cancelled token
    request releases the lock, so the next call fetches a token instead of hanging."""
    live, _ = build(ledger)
    live.check_timeout = 0.05

    async def slow_token(request):
        await asyncio.sleep(5)
        return token()

    ledger.expect(TOKEN, slow_token)
    with pytest.raises(MarketoError) as raised:
        await live.check(1001, "Attended")
    assert raised.value.code == "timeout"
    assert raised.value.__cause__ is None and raised.value.__context__ is None

    ledger.expect(TOKEN, token("tok-after"))
    ledger.expect(PROGRAM, program(), program_id=1001)
    ledger.expect(CHANNEL, channel("Attended"))
    await asyncio.wait_for(live.check(1001, "Attended"), timeout=2)
    assert live.calls == ["token", "token", "check", "check"]
    await live.aclose()


async def test_a_failed_token_refetch_is_raised_with_its_own_code(ledger):
    live, _ = build(ledger)
    ledger.expect(TOKEN, token("tok-1"))
    ledger.expect(LOOKUP, failed("601"))
    ledger.expect(TOKEN, httpx.Response(503))
    with pytest.raises(MarketoError) as raised:
        await live.lookup(["a@one.example"])
    assert (raised.value.code, raised.value.retryable) == ("http_5xx", True)
    assert live.calls == ["token", "lookup", "token"]
    await live.aclose()


async def test_a_retried_call_that_fails_otherwise_reports_that_failure(ledger):
    live, _ = build(ledger)
    ledger.expect(TOKEN, token("tok-1"))
    ledger.expect(LOOKUP, failed("602"))
    ledger.expect(TOKEN, token("tok-2"))
    ledger.expect(LOOKUP, failed("606"))
    with pytest.raises(MarketoError) as raised:
        await live.lookup(["a@one.example"])
    assert raised.value.code == "606"
    await live.aclose()


# --- lookup page boundaries ------------------------------------------------------------------ #


async def test_lookup_accepts_exactly_five_pages(ledger):
    """The fifth page is allowed when it ends the answer (four full pages plus an empty one)."""
    live, _ = build(ledger)
    ledger.expect(TOKEN, token())
    for n in range(4):
        ledger.expect(LOOKUP, ok([person(n + 1, "p@one.example")], nextPageToken=f"P{n}"))
    ledger.expect(LOOKUP, ok([]))
    assert [p.id for p in await live.lookup(["p@one.example"])] == [1, 2, 3, 4]
    await live.aclose()


@pytest.mark.parametrize("page", ["", 7, ["P"]])
async def test_lookup_refuses_a_page_token_that_is_not_a_string(ledger, page):
    live, _ = build(ledger)
    ledger.expect(TOKEN, token())
    ledger.expect(LOOKUP, ok([], nextPageToken=page))
    with pytest.raises(MarketoError, match="malformed"):
        await live.lookup(["a@one.example"])
    await live.aclose()


# --- hostile bodies: every failure is a MarketoError ----------------------------------------- #

# The module states its parsing rule: "an unexpected body is `malformed`, never a crash", and
# MarketoClient.check says it raises MarketoError. The worker and the portal's Check catch
# MarketoError; anything else is an unhandled exception (a 500, or a failed arq job).


async def test_check_with_an_unhashable_status_name_is_a_marketo_error(ledger):
    """DEFECT: `_check` builds a set of `progressionStatuses[].name`; a list or object in that
    slot raises TypeError instead of `malformed`."""
    live, _ = build(ledger)
    ledger.expect(TOKEN, token())
    ledger.expect(PROGRAM, program(), program_id=1001)
    ledger.expect(CHANNEL, ok([{"name": "Tradeshow", "progressionStatuses": [{"name": ["x"]}]}]))
    try:
        with pytest.raises(MarketoError):
            await live.check(1001, "Attended")
    finally:
        await live.aclose()


async def test_a_deeply_nested_body_is_a_marketo_error(ledger):
    """DEFECT: json raises RecursionError on deep nesting, and `_PARSE_ERRORS` does not hold
    it, so the error escapes `_send` as a crash."""
    live, _ = build(ledger)
    ledger.expect(TOKEN, token())
    ledger.expect(
        LOOKUP,
        httpx.Response(
            200,
            content=b"[" * 100_000 + b"]" * 100_000,
            headers={"content-type": "application/json"},
        ),
    )
    try:
        with pytest.raises(MarketoError):
            await live.lookup(["a@one.example"])
    finally:
        await live.aclose()


@pytest.mark.parametrize("name", ["Events @ HQ", "access_token webinars"])
async def test_check_of_a_channel_whose_name_trips_the_url_guard_is_a_marketo_error(ledger, name):
    """DEFECT: the channel name comes from Marketo and goes in the query (`Name=`). A name with
    an `@` (or the words the guard looks for) raises UnsafeRequestError, a RuntimeError the
    client documents as a programming error, out of check()."""
    live, _ = build(ledger)
    ledger.expect(TOKEN, token())
    ledger.expect(PROGRAM, program(channel=name), program_id=1001)
    ledger.pending.append((CHANNEL, channel("Attended"), None))  # sent only if the guard allows
    try:
        try:
            await live.check(1001, "Attended")
        except MarketoError:
            pass  # failing closed with a code is acceptable; a crash is not
    finally:
        ledger.pending.clear()
        await live.aclose()


@pytest.mark.parametrize(
    "responses",
    [
        [ok({"id": 1001, "channel": "Tradeshow"})],  # the program result is an object
        [ok(["not an object"])],
        [program(), ok({"name": "Tradeshow"})],  # the channel result is an object
        [program(), ok(["not an object"])],
        [program(), ok([{"name": "Tradeshow", "progressionStatuses": "Attended"}])],
    ],
)
async def test_check_results_of_the_wrong_shape_are_malformed(ledger, responses):
    live, _ = build(ledger)
    ledger.expect(TOKEN, token())
    for response, route in zip(responses, (PROGRAM, CHANNEL), strict=False):
        ledger.expect(route, response, program_id=1001)
    with pytest.raises(MarketoError, match="malformed"):
        await live.check(1001, "Attended")
    await live.aclose()


@pytest.mark.parametrize("program_id", [0, -1, True, "1001", 1001.0])
async def test_check_refuses_a_program_id_that_is_not_a_positive_int(ledger, program_id):
    live, _ = build(ledger)
    with pytest.raises(ValueError, match="program_id"):
        await live.check(program_id, "Attended")
    assert live.calls == []
    await live.aclose()


# --- base URLs the boot check accepts -------------------------------------------------------- #


def _settings(base: str) -> Settings:
    return LIVE.model_copy(update={"marketo_base_url": base})


@pytest.mark.parametrize(
    "base",
    [
        OFFLINE,
        OFFLINE + "/",
        "HTTPS://MKTO.INVALID",
        "https://",  # no host
        "https://user:pw@mkto.invalid",  # userinfo: every request trips the URL guard
        "https://mkto.invalid?x=1",
        "https://mkto.invalid#frag",
    ],
)
async def test_a_base_url_the_boot_check_accepts_gives_a_working_or_failing_closed_client(base):
    """DEFECT for `https://` and userinfo: live_marketo_problems only checks the prefix, so the
    API and worker boot, and every call then raises ValueError or UnsafeRequestError instead of
    a MarketoError. The boot check claims "an HTTPS base URL"; parse it (scheme https, a host,
    no userinfo, query, or fragment) so these never reach a running process."""
    if live_marketo_problems(_settings(base)):
        return  # refused at boot: the fix this test asks for

    def handle(request):
        # A real server answers an unknown path with 404; the token path answers a token.
        if request.url.path == TOKEN.path:
            return token()
        if request.url.path == LOOKUP.path:
            return ok([])
        return httpx.Response(404)

    http = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    live = LiveMarketoClient(_settings(base), http)
    try:
        try:
            await live.lookup(["a@one.example"])
        except MarketoError:
            pass
    finally:
        await live.aclose()


# --- redaction of setting names, encoded names, and escaped quotes ---------------------------- #


@pytest.mark.parametrize(
    "text",
    ["MARKETO_CLIENT_SECRET=abc123", "marketo_client_secret='abc123'"],
)
def test_proposed_contract_the_setting_name_is_redacted_too(text):
    assert "abc123" not in redact(text)


@pytest.mark.parametrize(
    "text",
    [
        "client%5Fsecret=abc123",
        "access%5Ftoken=abc123",
        "CLIENT%5fSECRET%3Dabc123",
        '{"client_secret": "ab\\"cd123"}',
    ],
)
def test_encoded_names_and_escaped_quotes_are_redacted(text):
    out = redact(text)
    assert "abc123" not in out and "cd123" not in out, out
