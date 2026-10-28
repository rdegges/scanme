"""The live Marketo client over httpx.MockTransport (spec MKT-1, PR 1 part 2).

No test here reaches the network. Every request goes to a strict ledger: each expected request
names its route in tests/marketo_contract.py, the ledger compares the method, path, query, auth
header, and body keys with that row, and the fixture asserts at teardown that nothing went
wrong and nothing expected was left unsent. The contract is the only source of expectations.
What a pass proves: the client speaks the documented contract as recorded there. It does not
prove that a real Marketo instance accepts these requests (the live smoke does that).
"""

import ast
import asyncio
import inspect
import json
import os
import re
import subprocess
import sys
import time
import traceback
from collections import deque
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest

from app.config import Settings, settings
from app.core.marketo import (
    CALL_TIMEOUT,
    CHECK_TIMEOUT,
    LiveMarketoClient,
    MarketoClient,
    MarketoError,
    MarketoPerson,
    MembershipResult,
    UnsafeRequestError,
    UpsertResult,
    chunk_records,
    connection_fingerprint,
    get_marketo_client,
    redact,
)
from tests import marketo_contract as contract
from tests.marketo_contract import (
    CHANNEL,
    LOOKUP,
    MEMBERSHIP,
    PROGRAM,
    TOKEN,
    UPDATE_BY_ID,
    UPSERT_BY_EMAIL,
    Route,
)

ROOT = Path(__file__).resolve().parents[1]
HOST = "123-ABC-456.mktorest.com"
BASE = f"https://{HOST}"
SECRET = "client-secret-sentinel-0"
LIVE = Settings(
    _env_file=None,
    marketo_provider="live",
    marketo_base_url=BASE,
    marketo_client_id="client-id",
    marketo_client_secret=SECRET,
)
# Spec MKT-1's classes: token, rate, concurrency, and quota errors are retryable; the rest are not.
SPEC_RETRYABLE = {"601", "602", "606", "607", "615"}


# --- the ledger ------------------------------------------------------------------------------ #


def form(request: httpx.Request) -> dict[str, str]:
    parsed = parse_qs(request.content.decode(), keep_blank_values=True, strict_parsing=True)
    return {k: v[0] for k, v in parsed.items()}


def body(request: httpx.Request) -> dict:
    return json.loads(request.content)


def mismatches(route: Route, request: httpx.Request, program_id: int | None) -> list[str]:
    """Every way this request differs from its contract row."""
    problems = []
    path = route.path.format(program_id=program_id) if "{program_id}" in route.path else route.path
    url = request.url
    expected = (route.method, "https", HOST.lower(), path)  # httpx lowercases the host
    if (request.method, url.scheme, url.host, url.path) != expected:
        problems.append(f"{route.name}: sent {request.method} {url.scheme}://{url.host}{url.path}")
    items = url.params.multi_items()
    fixed = dict(route.query)
    if sorted(k for k, _ in items) != sorted({*fixed, *route.query_keys}):
        problems.append(f"{route.name}: query keys {sorted(k for k, _ in items)}")
    problems += [
        f"{route.name}: {k}={url.params.get(k)!r}"
        for k, v in fixed.items()
        if url.params.get(k) != v
    ]
    auth = request.headers.get("authorization")
    if route.bearer and not (auth and re.fullmatch(r"Bearer \S+", auth)):
        problems.append(f"{route.name}: no bearer token")
    if not route.bearer and auth is not None:
        problems.append(f"{route.name}: unexpected Authorization header")
    content_type = request.headers.get("content-type", "")
    if route.body == "form":
        if not content_type.startswith("application/x-www-form-urlencoded"):
            problems.append(f"{route.name}: content type {content_type!r}")
        keys = set(form(request))
    elif route.body == "json":
        if not content_type.startswith("application/json"):
            problems.append(f"{route.name}: content type {content_type!r}")
        keys = set(body(request))
    else:
        keys = set()
        if request.content:
            problems.append(f"{route.name}: unexpected body")
    if not route.body_keys <= keys <= route.body_keys | route.optional_body_keys:
        problems.append(f"{route.name}: body keys {sorted(keys)}")
    return problems


class Ledger:
    """Strict MockTransport handler: requests must arrive in the expected order and match their
    contract rows. A mismatch raises inside the transport and is kept for the teardown check, so
    even a caller that swallowed the exception still fails the test."""

    def __init__(self) -> None:
        self.pending: deque[tuple[Route, object, int | None]] = deque()
        self.problems: list[str] = []
        self.requests: list[httpx.Request] = []

    def expect(self, route: Route, respond, *, program_id: int | None = None) -> None:
        self.pending.append((route, respond, program_id))

    def _fail(self, message: str):
        self.problems.append(message)
        raise AssertionError(message)

    async def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if not self.pending:
            self._fail(f"unexpected request: {request.method} {request.url.path}")
        route, respond, program_id = self.pending.popleft()
        if problems := mismatches(route, request, program_id):
            self._fail("; ".join(problems))
        response = respond(request) if callable(respond) else respond
        if inspect.isawaitable(response):
            response = await response
        return response

    def verify(self) -> None:
        assert self.problems == []
        assert not self.pending, f"{len(self.pending)} expected request(s) never sent"


def ok(result=None, **extra) -> httpx.Response:
    payload = {"requestId": "r#1", "success": True, **extra}
    if result is not None:
        payload["result"] = result
    return httpx.Response(200, json=payload)


def failed(code, message: str = "Marketo says no") -> httpx.Response:
    return httpx.Response(
        200,
        json={"requestId": "r#1", "success": False, "errors": [{"code": code, "message": message}]},
    )


def token(value: str = "tok-1", expires_in=contract.EXAMPLE_EXPIRES_IN) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "access_token": value,
            "token_type": "bearer",
            "expires_in": expires_in,
            "scope": "api-user@client.example",
        },
    )


def person(lead_id: int, email: str, unsubscribed=False, suspended=False) -> dict:
    return {
        "id": lead_id,
        "email": email,
        "unsubscribed": unsubscribed,
        "marketingSuspended": suspended,
    }


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def build(ledger: Ledger, clock=None, **http) -> tuple[LiveMarketoClient, httpx.AsyncClient]:
    transport = httpx.AsyncClient(transport=httpx.MockTransport(ledger.handle), **http)
    kwargs = {"clock": clock} if clock else {}
    return LiveMarketoClient(LIVE, transport, **kwargs), transport


@pytest.fixture
def ledger():
    ledger = Ledger()
    yield ledger
    ledger.verify()


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
async def client(ledger, clock):
    live, _ = build(ledger, clock)
    yield live
    await live.aclose()


# --- the contract and the ledger themselves -------------------------------------------------- #


def test_every_contract_row_cites_a_page_and_a_date():
    rows = [*contract.ROUTES.values(), *contract.CODES.values()]
    assert {r.checked for r in rows} == {"2026-10-14", "2026-10-27"}
    assert all(s.startswith("https://") for r in rows for s in r.sources)


@pytest.mark.parametrize(
    "change", [{"sources": ()}, {"checked": ""}, {"sources": ("http://example.com/page",)}]
)
def test_a_row_without_a_source_or_date_is_an_import_error(change):
    row = Route(**{**TOKEN.__dict__, **change})
    with pytest.raises(ImportError, match="source URL and a date"):
        contract.validate([row])


def test_observed_live_holds_only_what_the_read_only_check_saw():
    """Spec §13, PR 1 part 3: items seen on one instance moved out of `uncited`; the writes'
    items stay uncited until the write smoke runs."""
    assert contract.OBSERVED_LIVE == "2026-10-15"
    assert (TOKEN.uncited, len(TOKEN.observed_live)) == ((), 1)
    assert (LOOKUP.uncited, len(LOOKUP.observed_live)) == ((), 3)
    assert PROGRAM.uncited == () and len(PROGRAM.observed_live) == 2
    assert "channel" in PROGRAM.observed_live[0]
    assert "unknown program id" in PROGRAM.observed_live[1]
    assert CHANNEL.uncited == () and "progressionStatuses" in CHANNEL.observed_live[0]
    for row in (UPSERT_BY_EMAIL, UPDATE_BY_ID, MEMBERSHIP):
        assert row.observed_live == ()
    assert len(UPDATE_BY_ID.uncited) == 1 and len(MEMBERSHIP.uncited) == 1


@pytest.mark.parametrize("observed", ["", "2026-10", "yesterday"])
def test_an_observed_live_row_without_a_dated_observation_is_an_import_error(
    monkeypatch, observed
):
    monkeypatch.setattr(contract, "OBSERVED_LIVE", observed)
    with pytest.raises(ImportError, match="observed_live"):
        contract.validate([TOKEN])
    contract.validate([UPDATE_BY_ID])  # a row with nothing observed needs no observation date


def test_the_contract_imports_nothing_from_app():
    source = (ROOT / "tests" / "marketo_contract.py").read_text()
    assert not re.search(r"^\s*(from|import)\s+app\b", source, re.M)


def test_expectations_come_only_from_the_contract():
    """This file names no Marketo route, and the client never reads the contract: each side is
    written on its own, so one cannot copy a mistake from the other."""
    source = Path(__file__).read_text()
    for needle in ("/" + "rest/", "/" + "identity", "leads" + ".json", "byName" + ".json"):
        assert needle not in source
    for path in (ROOT / "app").rglob("*.py"):
        assert "marketo_contract" not in path.read_text(), path


async def test_the_ledger_fails_a_request_to_the_wrong_route():
    """Positive control: a client that sent updateOnly's request where createOrUpdate was due
    (or any other route mix-up) fails, and the teardown check fails with it."""
    ledger = Ledger()
    live, _ = build(ledger)
    ledger.expect(TOKEN, token())
    ledger.expect(UPDATE_BY_ID, ok([]))
    with pytest.raises(AssertionError, match="body keys"):
        await live.upsert_by_email([{"email": "a@one.example"}])
    with pytest.raises(AssertionError):
        ledger.verify()
    await live.aclose()


async def test_the_ledger_fails_a_wrong_path_and_an_unexpected_request():
    ledger = Ledger()
    ledger.expect(LOOKUP, ok([]))
    wrong = httpx.Request(
        "POST", BASE + LOOKUP.path.replace("leads", "lead"), params={"_method": "GET"}
    )
    with pytest.raises(AssertionError, match="sent POST"):
        await ledger.handle(wrong)
    with pytest.raises(AssertionError, match="unexpected request"):
        await ledger.handle(httpx.Request("GET", BASE))
    assert len(ledger.problems) == 2


def test_the_ledger_fails_when_an_expected_request_never_arrives():
    ledger = Ledger()
    ledger.expect(TOKEN, token())
    with pytest.raises(AssertionError, match="never sent"):
        ledger.verify()


# --- construction and selection -------------------------------------------------------------- #


async def test_the_live_client_is_a_marketo_client(client):
    assert isinstance(client, MarketoClient)
    assert client.name == "live"
    assert client.calls == []
    assert client.fingerprint == connection_fingerprint(LIVE)


async def test_live_settings_give_the_live_client_without_a_request(monkeypatch):
    for name in ("marketo_provider", "marketo_base_url", "marketo_client_id"):
        monkeypatch.setattr(settings, name, getattr(LIVE, name))
    monkeypatch.setattr(settings, "marketo_client_secret", SECRET)
    live = get_marketo_client()
    assert isinstance(live, LiveMarketoClient)
    assert live.calls == []
    await live.aclose()


@pytest.mark.parametrize(
    "change",
    [
        {"marketo_base_url": ""},
        {"marketo_client_id": " "},
        {"marketo_client_secret": ""},
        {"marketo_base_url": f"http://{HOST}"},
    ],
)
async def test_the_constructor_refuses_incomplete_settings(change):
    http = httpx.AsyncClient(transport=httpx.MockTransport(Ledger().handle))
    with pytest.raises(ValueError, match="MARKETO_"):
        LiveMarketoClient(LIVE.model_copy(update=change), http)
    await http.aclose()


async def test_aclose_closes_the_http_client(ledger):
    live, http = build(ledger)
    await live.aclose()
    assert http.is_closed
    with pytest.raises(RuntimeError, match="closed"):
        await live.lookup(["a@one.example"])


# --- the URL guard --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "url",
    [
        f"{BASE}/x?access_token=abc",
        f"{BASE}/x?ACCESS_TOKEN=abc",
        f"{BASE}{TOKEN.path}?client_secret=abc",
        f"{BASE}/x?client_secret=abc",
        f"{BASE}/x?filterValues=ada@one.example",
        f"{BASE}/x?filterValues=ada%40one.example",
        f"{BASE}/people/ada@one.example",
        f"https://user@{HOST}/x",
        f"{BASE}/x?q=access_token%3Dabc",
        f"{BASE}/x?q=client_secret%3Dabc",
        f"{BASE}/x?client%5Fsecret=abc",
        f"{BASE}/x?access%5Ftoken=abc",
    ],
)
async def test_the_guard_refuses_credentials_and_emails_in_any_url(ledger, url):
    """The hook sits on the injected client, so it covers every request it sends, not only the
    ones the client's methods build. Nothing reaches the transport."""
    live, http = build(ledger)
    with pytest.raises(UnsafeRequestError) as raised:
        await http.get(url)
    assert "abc" not in str(raised.value) and "ada" not in str(raised.value)
    assert ledger.requests == []
    await live.aclose()


async def test_the_guard_runs_after_the_callers_own_hooks(ledger):
    seen = []

    async def mine(request):
        seen.append(request.url)
        request.url = request.url.copy_add_param("access_token", "added-late")

    live, http = build(ledger, event_hooks={"request": [mine]})
    with pytest.raises(UnsafeRequestError):
        await http.get(f"{BASE}/x")
    assert len(seen) == 1 and ledger.requests == []
    await live.aclose()


# --- token ----------------------------------------------------------------------------------- #


async def test_the_token_request_sends_the_credentials_in_a_form_body(client, ledger):
    def respond(request):
        assert form(request) == {
            "grant_type": "client_credentials",
            "client_id": "client-id",
            "client_secret": SECRET,
        }
        assert request.url.query == b""
        return token()

    def lookup(request):
        assert request.headers["authorization"] == "Bearer tok-1"
        return ok([])

    ledger.expect(TOKEN, respond)
    ledger.expect(LOOKUP, lookup)
    assert await client.lookup(["a@one.example"]) == []
    assert client.calls == ["token", "lookup"]
    for request in ledger.requests:
        assert SECRET not in str(request.url) and "tok-1" not in str(request.url)


async def test_the_token_is_cached_until_60_seconds_before_it_expires(client, ledger, clock):
    ledger.expect(TOKEN, token("tok-1"))
    ledger.expect(LOOKUP, ok([]))
    ledger.expect(LOOKUP, ok([]))
    await client.lookup(["a@one.example"])
    clock.now += contract.EXAMPLE_EXPIRES_IN - 61
    await client.lookup(["a@one.example"])
    clock.now += 1  # now inside the 60-second skew

    def lookup(request):
        assert request.headers["authorization"] == "Bearer tok-2"
        return ok([])

    ledger.expect(TOKEN, token("tok-2"))
    ledger.expect(LOOKUP, lookup)
    await client.lookup(["a@one.example"])
    assert client.calls == ["token", "lookup", "lookup", "token", "lookup"]


@pytest.mark.parametrize("code", ["601", "602"])
async def test_a_token_error_refetches_the_token_and_retries_once(client, ledger, code):
    def retried(request):
        assert request.headers["authorization"] == "Bearer tok-2"
        return ok([person(5, "a@one.example")])

    ledger.expect(TOKEN, token("tok-1"))
    ledger.expect(LOOKUP, failed(code))
    ledger.expect(TOKEN, token("tok-2"))
    ledger.expect(LOOKUP, retried)
    assert [p.id for p in await client.lookup(["a@one.example"])] == [5]
    assert client.calls == ["token", "lookup", "token", "lookup"]


async def test_a_second_token_error_is_raised(client, ledger):
    ledger.expect(TOKEN, token("tok-1"))
    ledger.expect(LOOKUP, failed("601"))
    ledger.expect(TOKEN, token("tok-2"))
    ledger.expect(LOOKUP, failed("602"))
    with pytest.raises(MarketoError) as raised:
        await client.lookup(["a@one.example"])
    assert (raised.value.code, raised.value.kind, raised.value.retryable) == ("602", "token", True)
    assert len(client.calls) == 4


async def test_concurrent_calls_share_one_token_request(client, ledger):
    ledger.expect(TOKEN, token())
    ledger.expect(LOOKUP, ok([]))
    ledger.expect(LOOKUP, ok([]))
    await asyncio.gather(client.lookup(["a@one.example"]), client.lookup(["b@one.example"]))
    assert client.calls.count("token") == 1


@pytest.mark.parametrize(
    ("response", "code"),
    [
        # A refusal of the credentials; any other status of the token endpoint is retried.
        (httpx.Response(401, json={"error": "unauthorized"}), "http_status"),
        (httpx.Response(403), "http_status"),
        (httpx.Response(404, text="nope"), "token_status"),
        (httpx.Response(429), "token_status"),
        (httpx.Response(302, headers={"location": "https://elsewhere.example/"}), "token_status"),
        (httpx.Response(503, text="busy"), "http_5xx"),
        (httpx.Response(200, json={}), "malformed"),
        (httpx.Response(200, json={"access_token": "t", "expires_in": "3599"}), "malformed"),
        (httpx.Response(200, json={"access_token": "", "expires_in": 3599}), "malformed"),
        (httpx.Response(200, text="<html>login</html>"), "malformed"),
    ],
)
async def test_token_failures(client, ledger, response, code):
    ledger.expect(TOKEN, response)
    with pytest.raises(MarketoError) as raised:
        await client.lookup(["a@one.example"])
    assert raised.value.code == code
    assert raised.value.retryable is (code in ("token_status", "http_5xx"))
    assert client.calls == ["token"]


# --- lookup ---------------------------------------------------------------------------------- #


async def test_lookup_sends_emails_in_a_form_body_never_the_url(client, ledger):
    def respond(request):
        assert form(request) == {
            "filterType": "email",
            "filterValues": "ada@one.example,bo@two.example",
            "fields": ",".join(contract.LOOKUP_FIELDS),
            "batchSize": str(contract.MAX_RECORDS),
        }
        assert "@" not in str(request.url) and "%40" not in str(request.url)
        return ok([person(1, "ada@one.example", unsubscribed=True), person(2, "bo@two.example")])

    ledger.expect(TOKEN, token())
    ledger.expect(LOOKUP, respond)
    assert await client.lookup(["ada@one.example", "bo@two.example"]) == [
        MarketoPerson(id=1, email="ada@one.example", unsubscribed=True),
        MarketoPerson(id=2, email="bo@two.example"),
    ]


async def test_lookup_paginates_until_no_page_token(client, ledger):
    def page(n, next_token, expected_token):
        def respond(request):
            assert form(request).get("nextPageToken") == expected_token
            extra = {"nextPageToken": next_token} if next_token else {}
            return ok([person(n, f"p{n}@one.example", suspended=n == 3)], **extra)

        return respond

    ledger.expect(TOKEN, token())
    ledger.expect(LOOKUP, page(1, "PAGE-2", None))
    ledger.expect(LOOKUP, page(2, "PAGE-3", "PAGE-2"))
    ledger.expect(LOOKUP, page(3, None, "PAGE-3"))
    people = await client.lookup(["p@one.example"])
    assert [p.id for p in people] == [1, 2, 3]
    assert people[2].marketing_suspended
    assert client.calls == ["token", "lookup", "lookup", "lookup"]


async def test_lookup_refuses_a_repeated_page_token(client, ledger):
    ledger.expect(TOKEN, token())
    ledger.expect(LOOKUP, ok([], nextPageToken="SAME"))
    ledger.expect(LOOKUP, ok([], nextPageToken="SAME"))
    with pytest.raises(MarketoError, match="malformed"):
        await client.lookup(["a@one.example"])


async def test_lookup_stops_after_the_most_pages_a_sound_answer_needs(client, ledger):
    """More than 1000 matches is a 1003, so five pages of 300 is the most a sound answer needs."""
    ledger.expect(TOKEN, token())
    for n in range(5):
        ledger.expect(LOOKUP, ok([], nextPageToken=f"P{n}"))
    with pytest.raises(MarketoError, match="malformed"):
        await client.lookup(["a@one.example"])


async def test_lookup_returns_every_match_so_callers_see_ambiguity(client, ledger):
    ledger.expect(TOKEN, token())
    ledger.expect(LOOKUP, ok([person(1, "twin@one.example"), person(2, "twin@one.example")]))
    assert [p.id for p in await client.lookup(["twin@one.example"])] == [1, 2]


async def test_too_many_lookup_results_is_1003_in_the_envelope(client, ledger):
    ledger.expect(TOKEN, token())
    ledger.expect(LOOKUP, failed("1003", "Too many results"))
    with pytest.raises(MarketoError) as raised:
        await client.lookup(["a@one.example"])
    assert (raised.value.code, raised.value.retryable) == ("1003", False)


@pytest.mark.parametrize(
    "result",
    [
        [{"email": "a@one.example", "unsubscribed": False, "marketingSuspended": False}],
        [person(True, "a@one.example")],
        [person("7", "a@one.example")],
        [{**person(1, "a@one.example"), "email": None}],
        [{**person(1, "a@one.example"), "unsubscribed": None}],
        [{k: v for k, v in person(1, "a@one.example").items() if k != "marketingSuspended"}],
        ["not an object"],
        {"id": 1},
        None,
    ],
)
async def test_lookup_results_that_are_not_understood_fail_closed(client, ledger, result):
    """A flag Marketo did not answer is never read as false: the lookup fails, which holds the
    lead, instead of pushing a person who may be suppressed."""
    ledger.expect(TOKEN, token())
    ledger.expect(LOOKUP, ok(result))
    with pytest.raises(MarketoError, match="malformed"):
        await client.lookup(["a@one.example"])


async def test_lookup_input_bounds(client, ledger):
    assert await client.lookup([]) == []
    with pytest.raises(ValueError, match="300"):
        await client.lookup([f"p{i}@one.example" for i in range(contract.MAX_RECORDS + 1)])
    with pytest.raises(ValueError, match="comma"):
        await client.lookup(['"a,b"@one.example'])
    assert client.calls == []


# --- upsert partitions ----------------------------------------------------------------------- #


async def test_unbound_rows_create_or_update_by_email(client, ledger):
    records = [{"email": "ada@one.example", "firstName": "Ada"}, {"email": "bo@two.example"}]

    def respond(request):
        assert body(request) == {
            "action": "createOrUpdate",
            "lookupField": "email",
            "input": records,
        }
        return ok([{"id": 10, "status": "created"}, {"id": 11, "status": "updated"}])

    ledger.expect(TOKEN, token())
    ledger.expect(UPSERT_BY_EMAIL, respond)
    assert await client.upsert_by_email(records) == [
        UpsertResult(status="created", lead_id=10),
        UpsertResult(status="updated", lead_id=11),
    ]
    assert client.calls == ["token", "upsert_by_email"]


async def test_bound_rows_update_only_by_id_with_no_lookup_field(client, ledger):
    """Adobe documents `id` in the record with updateOnly; it documents no lookupField=id."""
    records = [{"id": 10, "email": "ada@new.example"}]

    def respond(request):
        assert body(request) == {"action": "updateOnly", "input": records}
        return ok([{"id": 10, "status": "updated"}])

    ledger.expect(TOKEN, token())
    ledger.expect(UPDATE_BY_ID, respond)
    assert await client.update_by_id(records) == [UpsertResult(status="updated", lead_id=10)]


@pytest.mark.parametrize(
    ("method", "records", "match"),
    [
        ("upsert_by_email", [{"id": 1, "email": "a@one.example"}], "update_by_id"),
        ("upsert_by_email", [{"firstName": "no email"}], "email"),
        ("update_by_id", [{"email": "a@one.example"}], "id"),
        ("update_by_id", [{"id": True}], "id"),
        ("update_by_id", [{"id": "10"}], "id"),
        ("update_by_id", [{"id": 0}], "id"),
    ],
)
async def test_each_partition_refuses_the_other_partitions_records(
    client, ledger, method, records, match
):
    with pytest.raises(ValueError, match=match):
        await getattr(client, method)(records)
    assert client.calls == []


async def test_1004_on_update_only_is_reported_for_rebinding(client, ledger):
    """The caller clears the binding and requeues the row as unbound; the client reports it
    per record and keeps the other records' outcomes."""
    ledger.expect(TOKEN, token())
    ledger.expect(
        UPDATE_BY_ID,
        ok(
            [
                {"status": "skipped", "reasons": [{"code": "1004", "message": "Lead not found"}]},
                {"id": 11, "status": "updated"},
            ]
        ),
    )
    assert await client.update_by_id([{"id": 10}, {"id": 11}]) == [
        UpsertResult(status="failed", code="1004"),
        UpsertResult(status="updated", lead_id=11),
    ]


@pytest.mark.parametrize(
    ("item", "expected"),
    [
        ({"id": 1, "status": "created"}, UpsertResult(status="created", lead_id=1)),
        ({"id": 1, "status": "updated"}, UpsertResult(status="updated", lead_id=1)),
        (
            {"status": "skipped", "reasons": [{"code": "1006", "message": "x"}]},
            UpsertResult(status="failed", code="1006"),
        ),
        (
            {"status": "skipped", "reasons": [{"code": "1003", "message": "x"}]},
            UpsertResult(status="failed", code="1003"),
        ),
        (
            {"status": "skipped", "reasons": [{"code": "1002", "message": "x"}]},
            UpsertResult(status="failed", code="1002"),
        ),
        (
            {"status": "skipped", "reasons": [{"code": "1099", "message": "x"}]},
            UpsertResult(status="failed", code="1099"),
        ),
        (
            {"status": "skipped", "reasons": [{"code": "ada@one.example", "message": "x"}]},
            UpsertResult(status="failed", code="unknown"),
        ),
        ({"status": "skipped"}, UpsertResult(status="failed", code="malformed")),
        ({"status": "skipped", "reasons": []}, UpsertResult(status="failed", code="malformed")),
    ],
)
async def test_record_results(client, ledger, item, expected):
    ledger.expect(TOKEN, token())
    ledger.expect(UPSERT_BY_EMAIL, ok([item]))
    assert await client.upsert_by_email([{"email": "a@one.example"}]) == [expected]


async def test_an_update_result_for_another_id_is_malformed(client, ledger):
    """updateOnly must match on the sent id; a result for another person means it did not."""
    ledger.expect(TOKEN, token())
    ledger.expect(UPDATE_BY_ID, ok([{"id": 99, "status": "updated"}]))
    with pytest.raises(MarketoError, match="malformed"):
        await client.update_by_id([{"id": 10, "email": "ada@new.example"}])


async def test_record_results_follow_seq_when_marketo_sends_it(client, ledger):
    ledger.expect(TOKEN, token())
    ledger.expect(
        UPSERT_BY_EMAIL,
        ok([{"seq": 1, "id": 11, "status": "created"}, {"seq": 0, "id": 10, "status": "updated"}]),
    )
    results = await client.upsert_by_email([{"email": "a@one.example"}, {"email": "b@one.example"}])
    assert [r.lead_id for r in results] == [10, 11]


@pytest.mark.parametrize(
    "result",
    [
        [{"id": 1, "status": "created"}],  # one result for two records
        [{"status": "created"}, {"id": 2, "status": "created"}],  # an absent id
        [{"id": True, "status": "created"}, {"id": 2, "status": "created"}],
        [{"id": 1, "status": "deleted"}, {"id": 2, "status": "created"}],
        [{"seq": 0, "id": 1, "status": "created"}, {"id": 2, "status": "created"}],
        [{"seq": 0, "id": 1, "status": "created"}, {"seq": 0, "id": 2, "status": "created"}],
        [{"seq": 0, "id": 1, "status": "created"}, {"seq": 2, "id": 2, "status": "created"}],
        None,
    ],
)
async def test_record_results_that_are_not_understood(client, ledger, result):
    """A record whose outcome is unknown may have been written, so the call fails as a whole."""
    ledger.expect(TOKEN, token())
    ledger.expect(UPSERT_BY_EMAIL, ok(result))
    with pytest.raises(MarketoError, match="malformed"):
        await client.upsert_by_email([{"email": "a@one.example"}, {"email": "b@one.example"}])


async def test_a_batch_over_the_limits_is_refused_before_anything_is_sent(client, ledger):
    many = [{"email": f"p{i}@one.example"} for i in range(contract.MAX_RECORDS + 1)]
    with pytest.raises(ValueError, match="chunk_records"):
        await client.upsert_by_email(many)
    heavy = [{"email": f"p{i}@one.example", "notes": "x" * 200_000} for i in range(5)]
    with pytest.raises(ValueError, match="chunk_records"):
        await client.update_by_id([{"id": i + 1, **r} for i, r in enumerate(heavy)])
    assert await client.upsert_by_email([]) == []
    assert client.calls == []


async def test_chunked_batches_fit_adobe_limits_at_900_kb(client, ledger):
    """chunk_records splits on bytes, not characters; each chunk is one request inside Adobe's
    300-record and 1 MB limits."""
    records = [{"email": f"p{i}@one.example", "notes": "é" * 100_000} for i in range(10)]
    chunks = chunk_records(records)
    assert len(chunks) == 3

    def respond(request):
        assert len(request.content) <= contract.MAX_BODY_BYTES
        sent = body(request)["input"]
        assert 0 < len(sent) <= contract.MAX_RECORDS
        return ok([{"id": 1, "status": "updated"} for _ in sent])

    ledger.expect(TOKEN, token())
    for _ in chunks:
        ledger.expect(UPSERT_BY_EMAIL, respond)
    sent = [r for chunk in chunks for r in await client.upsert_by_email(chunk)]
    assert len(sent) == len(records)
    exactly = [{"email": f"p{i}@one.example"} for i in range(contract.MAX_RECORDS)]
    ledger.expect(UPSERT_BY_EMAIL, ok([{"id": 1, "status": "updated"}] * contract.MAX_RECORDS))
    assert len(await client.upsert_by_email(exactly)) == contract.MAX_RECORDS


# --- the HTTP and envelope layers ------------------------------------------------------------ #


@pytest.mark.parametrize(
    ("response", "code", "retryable"),
    [
        (httpx.Response(500, text="oops"), "http_5xx", True),
        (httpx.Response(502), "http_5xx", True),
        (httpx.Response(404, text="nope"), "http_status", False),
        (httpx.Response(413), "http_status", False),
        (
            httpx.Response(302, headers={"location": "https://elsewhere.example/"}),
            "http_status",
            False,
        ),
        (httpx.Response(200, text="not json"), "malformed", False),
        (httpx.Response(200, json=[1, 2]), "malformed", False),
        (httpx.Response(200, json={"result": []}), "malformed", False),
        (httpx.Response(200, json={"success": "true", "result": []}), "malformed", False),
        (httpx.Response(200, json={"success": False}), "malformed", False),
        (httpx.Response(200, json={"success": False, "errors": []}), "malformed", False),
        (
            httpx.Response(200, json={"success": False, "errors": [{"message": "x"}]}),
            "malformed",
            False,
        ),
    ],
)
async def test_http_and_envelope_layers(client, ledger, response, code, retryable):
    ledger.expect(TOKEN, token())
    ledger.expect(UPSERT_BY_EMAIL, response)
    with pytest.raises(MarketoError) as raised:
        await client.upsert_by_email([{"email": "a@one.example"}])
    assert (raised.value.code, raised.value.retryable) == (code, retryable)
    assert client.calls == ["token", "upsert_by_email"]  # no retry inside the client


@pytest.mark.parametrize(
    ("code", "kind", "retryable"),
    [
        ("606", "rate_limit", True),
        ("607", "quota", True),
        ("615", "concurrency", True),
        ("603", "permission", False),
        ("1002", "record", False),
        ("1003", "record", False),
        ("799", "unknown", False),
        (799, "unknown", False),
        ("free text ada@one.example", "unknown", False),
    ],
)
async def test_envelope_error_classes(client, ledger, code, kind, retryable):
    """Backoff belongs to the caller (next_attempt_at): the client makes one call and reports."""
    ledger.expect(TOKEN, token())
    ledger.expect(UPSERT_BY_EMAIL, failed(code))
    with pytest.raises(MarketoError) as raised:
        await client.upsert_by_email([{"email": "a@one.example"}])
    assert (raised.value.kind, raised.value.retryable) == (kind, retryable)
    assert "ada" not in str(raised.value)
    assert client.calls == ["token", "upsert_by_email"]


@pytest.mark.parametrize("code", sorted(contract.CODES))
def test_every_documented_code_is_in_the_code_table(code):
    err = MarketoError(code)
    assert err.code == code and err.kind != "unknown"
    assert err.retryable == (code in SPEC_RETRYABLE)


# --- membership ------------------------------------------------------------------------------ #


async def test_membership_body_path_and_results_by_seq(client, ledger):
    def respond(request):
        assert body(request) == {
            "statusName": "Attended",
            "input": [{"leadId": 10}, {"leadId": 11}, {"leadId": 12}, {"leadId": 13}],
        }
        return ok(
            [
                {"seq": 2, "leadId": 12, "status": "skipped", "reasons": [{"code": "1037"}]},
                {"seq": 0, "leadId": 10, "status": "updated"},
                {"seq": 3, "leadId": 13, "status": "skipped", "reasons": [{"code": "1004"}]},
                {"seq": 1, "leadId": 11, "status": "created"},
            ]
        )

    ledger.expect(TOKEN, token())
    ledger.expect(MEMBERSHIP, respond, program_id=1001)
    assert await client.set_program_status(1001, "Attended", [10, 11, 12, 13]) == [
        MembershipResult(lead_id=10, status="applied"),
        MembershipResult(lead_id=11, status="applied"),
        MembershipResult(lead_id=12, status="already_at_or_past", code="1037"),
        MembershipResult(lead_id=13, status="failed", code="1004"),
    ]
    assert client.calls == ["token", "set_program_status"]


@pytest.mark.parametrize(
    "result",
    [
        [{"leadId": 10, "status": "updated"}],  # no seq
        [{"seq": 1, "leadId": 10, "status": "updated"}],  # seq out of range
        [{"seq": 0, "leadId": 99, "status": "updated"}],  # a different lead
        [{"seq": 0, "leadId": 10, "status": "moved"}],
        [],
    ],
)
async def test_membership_results_that_are_not_understood(client, ledger, result):
    ledger.expect(TOKEN, token())
    ledger.expect(MEMBERSHIP, ok(result), program_id=1001)
    with pytest.raises(MarketoError, match="malformed"):
        await client.set_program_status(1001, "Attended", [10])


@pytest.mark.parametrize(
    ("program_id", "status", "lead_ids"),
    [
        (True, "Attended", [1]),
        (0, "Attended", [1]),
        ("1001", "Attended", [1]),
        (1001, "", [1]),
        (1001, "Attended", [0]),
        (1001, "Attended", list(range(1, contract.MAX_RECORDS + 2))),
    ],
)
async def test_membership_input_bounds(client, ledger, program_id, status, lead_ids):
    with pytest.raises(ValueError):
        await client.set_program_status(program_id, status, lead_ids)
    assert await client.set_program_status(1001, "Attended", []) == []
    assert client.calls == []


# --- check ----------------------------------------------------------------------------------- #


def program(channel="Tradeshow") -> httpx.Response:
    return ok([{"id": 1001, "name": "QA event", "channel": channel}])


def channel(*statuses) -> httpx.Response:
    return ok([{"name": "Tradeshow", "progressionStatuses": [{"name": s} for s in statuses]}])


async def test_check_reads_the_program_then_its_channel_by_name(client, ledger):
    def respond(request):
        assert request.url.params["Name"] == "Tradeshow"
        return channel("Registered", "Attended")

    ledger.expect(TOKEN, token())
    ledger.expect(PROGRAM, program(), program_id=1001)
    ledger.expect(CHANNEL, respond)
    await client.check(1001, "Attended")
    assert client.calls == ["token", "check", "check"]


@pytest.mark.parametrize(
    ("responses", "code"),
    [
        ([ok(None, warnings=["No assets found"])], "program_not_found"),
        ([ok([])], "program_not_found"),
        ([failed("603", "Access denied")], "603"),
        ([program(), channel("Registered")], "status_not_found"),
        ([program(), ok([])], "status_not_found"),
        ([ok([{"id": 1001}])], "malformed"),
        ([program(), ok([{"name": "Tradeshow"}])], "malformed"),
    ],
)
async def test_check_failures(client, ledger, responses, code):
    ledger.expect(TOKEN, token())
    for response, route in zip(responses, (PROGRAM, CHANNEL), strict=False):
        ledger.expect(route, response, program_id=1001)
    with pytest.raises(MarketoError) as raised:
        await client.check(1001, "Attended")
    assert raised.value.code == code and not raised.value.retryable


async def test_check_is_bounded_at_15_seconds(client, ledger):
    assert CHECK_TIMEOUT == 15
    client.check_timeout = 0.05

    async def slow(request):
        await asyncio.sleep(5)
        return program()

    ledger.expect(TOKEN, token())
    ledger.expect(PROGRAM, slow, program_id=1001)
    with pytest.raises(MarketoError) as raised:
        await client.check(1001, "Attended")
    assert (raised.value.code, raised.value.retryable) == ("timeout", True)


# --- transport failures and error chains ----------------------------------------------------- #


async def test_each_call_is_bounded_at_30_seconds(client, ledger):
    assert CALL_TIMEOUT == 30
    client.call_timeout = 0.05

    async def slow(request):
        await asyncio.sleep(5)
        return ok([])

    ledger.expect(TOKEN, token())
    ledger.expect(LOOKUP, slow)
    with pytest.raises(MarketoError) as raised:
        await client.lookup(["a@one.example"])
    assert (raised.value.code, raised.value.retryable) == ("timeout", True)


SENTINEL = "sentinel.ada@sentinel-mail.example access_token=SENTINEL-TOKEN client_secret=S3"


def _raise(exc):
    def respond(request):
        raise exc

    return respond


async def _slow(request):
    await asyncio.sleep(5)


@pytest.mark.parametrize(
    ("respond", "code"),
    [
        (_raise(httpx.ConnectError(SENTINEL)), "connection"),
        (_raise(httpx.ReadTimeout(SENTINEL)), "timeout"),
        (_raise(httpx.RemoteProtocolError(SENTINEL)), "connection"),
        (_slow, "timeout"),
        (httpx.Response(500, text=SENTINEL), "http_5xx"),
        (httpx.Response(200, text="{" + SENTINEL), "malformed"),
        (httpx.Response(200, content=b"\xff\xfe" + SENTINEL.encode()), "malformed"),
        (failed("606", SENTINEL), "606"),
        (ok([{"status": "mystery", "reasons": [{"code": "1", "message": SENTINEL}]}]), "malformed"),
    ],
)
async def test_errors_carry_a_code_and_no_chain(client, ledger, respond, code):
    """The error is built after the `except` block ends, so it has no cause and no context:
    a traceback shows the code, never the transport's URL, body, or Marketo's text."""
    client.call_timeout = 0.05
    ledger.expect(TOKEN, token())
    ledger.expect(UPSERT_BY_EMAIL, respond)
    with pytest.raises(MarketoError) as raised:
        await client.upsert_by_email([{"email": "a@one.example"}])
    exc = raised.value
    assert exc.code == code
    assert exc.__cause__ is None and exc.__context__ is None
    text = "".join(traceback.format_exception(exc)) + repr(exc) + str(exc.args)
    assert "sentinel" not in text.lower() and "S3" not in text


async def test_record_failures_keep_no_marketo_text(client, ledger):
    ledger.expect(TOKEN, token())
    ledger.expect(
        UPSERT_BY_EMAIL,
        ok([{"status": "skipped", "reasons": [{"code": "1006", "message": SENTINEL}]}]),
    )
    (result,) = await client.upsert_by_email([{"email": "a@one.example"}])
    assert "sentinel" not in repr(result).lower()


async def test_no_request_url_carries_a_secret_or_an_email(client, ledger):
    """End to end over every route: the ledger saw each request, and none of their URLs holds
    the client secret, the token, or an email."""
    ledger.expect(TOKEN, token("tok-secret-1"))
    ledger.expect(LOOKUP, ok([person(10, "ada@one.example")]))
    ledger.expect(UPSERT_BY_EMAIL, ok([{"id": 10, "status": "updated"}]))
    ledger.expect(UPDATE_BY_ID, ok([{"id": 10, "status": "updated"}]))
    ledger.expect(MEMBERSHIP, ok([{"seq": 0, "leadId": 10, "status": "updated"}]), program_id=7)
    ledger.expect(PROGRAM, program(), program_id=7)
    ledger.expect(CHANNEL, channel("Attended"))
    await client.lookup(["ada@one.example"])
    await client.upsert_by_email([{"email": "ada@one.example"}])
    await client.update_by_id([{"id": 10, "email": "ada@one.example"}])
    await client.set_program_status(7, "Attended", [10])
    await client.check(7, "Attended")
    assert len(ledger.requests) == 7
    for request in ledger.requests:
        url = str(request.url)
        for needle in (SECRET, "tok-secret-1", "@", "%40", "access_token", "client_secret"):
            assert needle not in url


# --- log redaction over the live client, in a fresh interpreter ------------------------------ #

# Like the probe in test_marketo_stub.py, this runs the API's or the worker's real logging
# setup. It then drives the live client over a MockTransport through the token, lookup, upsert,
# membership, and two error paths, with debug logging of every request and response body and
# header turned on for the `httpx` logger (the worst an operator could enable). In "control"
# mode the redaction installer is a no-op, so the same run shows what would leak.
_LIVE_PROBE = r"""
import asyncio, logging, sys

mode, process = sys.argv[1], sys.argv[2]
import httpx
import app.core.marketo as marketo

if mode == "control":
    marketo.install_log_redaction = lambda *loggers: None
if process == "api":
    import app.main  # noqa: F401
else:
    import logging.config

    from arq.logs import default_log_config

    from app.worker import MarketoWorkerSettings, WorkerSettings

    logging.config.dictConfig(default_log_config(False))
    cls = MarketoWorkerSettings if process == "marketo-worker" else WorkerSettings
    asyncio.run(cls.on_startup({}))

from app.config import Settings
from tests.marketo_contract import LOOKUP, MEMBERSHIP, PROGRAM, TOKEN

traffic = logging.getLogger("httpx")
traffic.setLevel(logging.DEBUG)


async def log_request(request):
    traffic.debug("request %s %s headers=%s body=%s", request.method, request.url,
                  dict(request.headers), request.content)


async def log_response(response):
    await response.aread()
    traffic.debug("response %s %s", response.status_code, response.text)


MAIL = "@sentinel-mail.example"


def handle(request):
    path = request.url.path
    if path == TOKEN.path:
        return httpx.Response(200, json={"access_token": "SENTINEL-TOKEN-L2", "expires_in": 3599,
                                         "scope": "sentinel.l8" + MAIL})
    if path == LOOKUP.path and request.url.params.get("_method") == "GET":
        return httpx.Response(200, json={"success": True, "result": [
            {"id": 7, "email": "sentinel.l3" + MAIL, "unsubscribed": False,
             "marketingSuspended": False}]})
    if path == LOOKUP.path:
        return httpx.Response(200, json={"success": True, "result": [
            {"status": "skipped", "reasons": [{"code": "1006",
                                               "message": "no field for sentinel.l4" + MAIL}]}]})
    if path == MEMBERSHIP.path.format(program_id=1001):
        return httpx.Response(200, json={"success": True, "result": [
            {"seq": 0, "leadId": 7, "status": "skipped",
             "reasons": [{"code": "1004", "message": "lead sentinel.l5" + MAIL}]}]})
    if path == PROGRAM.path.format(program_id=13):
        return httpx.Response(500, text="upstream failed for sentinel.l6" + MAIL)
    if path == PROGRAM.path.format(program_id=14):
        raise httpx.ConnectError("connect failed sentinel.l7" + MAIL + " client_secret=SENTINEL-7")
    raise AssertionError("unexpected request")


async def main():
    http = httpx.AsyncClient(transport=httpx.MockTransport(handle),
                             event_hooks={"request": [log_request], "response": [log_response]})
    client = marketo.LiveMarketoClient(
        Settings(_env_file=None, marketo_provider="live",
                 marketo_base_url="https://123-ABC-456.mktorest.com",
                 marketo_client_id="client-id", marketo_client_secret="SENTINEL-SECRET-L1"),
        http,
    )
    await client.lookup(["sentinel.l3" + MAIL])
    await client.upsert_by_email([{"email": "sentinel.l4" + MAIL}])
    await client.set_program_status(1001, "Attended", [7])
    log = logging.getLogger("arq.worker" if process != "api" else "app.core.marketo")
    for program_id in (13, 14):
        try:
            await client.check(program_id, "Attended")
        except marketo.MarketoError as exc:
            # arq.worker's job-failure line, verbatim: message + str(exc) + traceback.
            log.exception("%6.2fs ! %s failed, %s: %s", 0.01, "probe:check()",
                          type(exc).__name__, exc)
    await client.aclose()


asyncio.run(main())
"""

LIVE_LEAKS_WITHOUT_FILTER = [
    "SENTINEL-SECRET-L1",  # the token request's form body
    "SENTINEL-TOKEN-L2",  # the token response, and every later Authorization header
    "sentinel.l3",  # the lookup body (filterValues) and its result
    "sentinel.l4",  # the upsert body and a record reason
    "sentinel.l5",  # a membership reason
    "sentinel.l6",  # a 5xx body
    "sentinel.l8",  # the token response's scope (the API user's email)
]


def _live_probe(mode: str, process: str) -> str:
    result = subprocess.run(
        [sys.executable, "-c", _LIVE_PROBE, mode, process],
        cwd=ROOT,
        env=os.environ.copy(),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    return result.stderr


@pytest.mark.parametrize("process", ["api", "worker", "marketo-worker"])
def test_no_live_client_sentinel_reaches_the_log(process):
    out = _live_probe("redacted", process)
    for line in ("request POST", "response 200", "response 500", "probe:check() failed"):
        assert line in out  # the lines were written; only their secrets are gone
    assert "Marketo http_5xx" in out and "Marketo connection" in out and "Traceback" in out
    assert "sentinel" not in out.lower(), out


@pytest.mark.parametrize("process", ["api", "worker", "marketo-worker"])
def test_the_live_probe_leaks_without_the_filter(process):
    """Positive control. The transport exception's text (sentinel.l7) stays out either way:
    the client's error has no chain, so arq's traceback cannot print it."""
    out = _live_probe("control", process)
    assert [s for s in LIVE_LEAKS_WITHOUT_FILTER if s not in out] == []
    assert "sentinel.l7" not in out and "SENTINEL-7" not in out
    assert "Marketo connection" in out


# --- redaction of encoded and spaced secrets ------------------------------------------------- #


@pytest.mark.parametrize(
    ("text", "kept"),
    [
        ("url ?q=client_secret%3DS3CR3T&x=1", "x=1"),
        ("url ?q=CLIENT_SECRET%3dS3CR3T", "url"),
        ("body access_token%3AT0K3N%20T0K3N", "body"),
        ("body client_secret%3DS3CR3T%20with%20spaces&next=1", "next=1"),
        ('{"client_secret": "S3CR3T with spaces", "client_id": "c"}', "client_id"),
        ("{'access_token': 'T0K3N with spaces', 'expires_in': 3599}", "expires_in"),
        ('{"access_token": "T0K3N unclosed', "{"),
        ("client_secret=S3CR3T with spaces", "client_secret"),
        ("access_token=T0K3N spaced T0K3N expires_in=3599", "expires_in=3599"),
        ("filterValues=ada lovelace&fields=id", "fields=id"),
    ],
)
def test_redaction_covers_percent_encoded_and_spaced_values(text, kept):
    out = redact(text)
    for secret in ("S3CR3T", "T0K3N", "spaces", "lovelace", "unclosed"):
        assert secret not in out, out
    assert kept in out


def test_secret_redaction_stays_linear():
    """Same budget as the email pattern's test: a long value, a long run of spaced words, and
    an unclosed quote after many keys must not stall the worker's event loop."""
    cases = [
        "access_token=" + "A" * 50_000,
        "client_secret=" + "word " * 10_000,
        'access_token: "' * 5_000,
    ]
    for text in cases:
        start = time.perf_counter()
        redact(text)
        assert time.perf_counter() - start < 0.25


def test_every_marketo_error_raised_in_an_except_block_drops_its_cause():
    """MarketoError suppresses only its implicit context, so a `raise` inside an `except`
    block must say `from None`; `from exc` would print the transport error. The chain walk
    above checks the paths the tests reach; this checks every raise in the module."""
    tree = ast.parse((ROOT / "app" / "core" / "marketo.py").read_text())
    offenders = []
    for handler in ast.walk(tree):
        if not isinstance(handler, ast.ExceptHandler):
            continue
        for node in ast.walk(handler):
            if isinstance(node, ast.Raise) and node.exc is not None:
                named = ast.unparse(node.exc)
                is_marketo = "MarketoError" in named or "_malformed" in named
                if is_marketo and not (
                    isinstance(node.cause, ast.Constant) and node.cause.value is None
                ):
                    offenders.append(f"line {node.lineno}: {ast.unparse(node)}")
    assert offenders == []


# --- the API's uvicorn handlers -------------------------------------------------------------- #

# uvicorn logs an unhandled request exception on `uvicorn.error`, through the handler of the
# `uvicorn` logger, which does not propagate to the root handler. The API's Check and Preview
# will be the first API code to reach Marketo, so that handler must redact too.
_UVICORN_ERROR_PROBE = r"""
import logging, sys
import uvicorn

import app.core.marketo as marketo

if sys.argv[1] == "control":
    marketo.install_log_redaction = lambda *loggers: None
config = uvicorn.Config("app.main:app")
config.load()  # uvicorn's dictConfig first, then the app import, as `python -m app.serve` does
try:
    raise RuntimeError("echo sentinel.u1@sentinel-mail.example client_secret=SENTINEL-U2")
except RuntimeError:
    logging.getLogger("uvicorn.error").exception("Exception in ASGI application")
logging.getLogger("uvicorn.error").info("Started server process")
"""


def _uvicorn_probe(mode: str) -> str:
    result = subprocess.run(
        [sys.executable, "-c", _UVICORN_ERROR_PROBE, mode],
        cwd=ROOT,
        env=os.environ.copy(),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    return result.stderr


def test_uvicorn_error_lines_are_redacted_in_the_api():
    out = _uvicorn_probe("redacted")
    assert "Exception in ASGI application" in out and "Traceback" in out
    assert "Started server process" in out
    assert "sentinel" not in out.lower(), out


def test_the_uvicorn_probe_leaks_without_the_filter():
    out = _uvicorn_probe("control")
    assert "sentinel.u1" in out and "SENTINEL-U2" in out
