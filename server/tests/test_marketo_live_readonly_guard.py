"""The read-only guard of eval/marketo_live_readonly.py, offline (spec §13, PR 1 part 3).

No test here reaches the network: every request goes to httpx.MockTransport behind the script's
own allowlist hook. What a pass proves: the hook refuses every write route (and any route not on
its list) before the transport sees it, the reads the script makes pass, and the script exits 1
on missing input, a failed check, or a refusal, printing codes and names only. It does not prove
that a real instance answers these reads; the operator's `make marketo-live` run does that.
"""

import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from app.core import marketo as client_module
from app.core.marketo import LiveMarketoClient
from app.core.marketo_sync import _REST_FIELDS
from tests import marketo_contract as contract

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "eval" / "marketo_live_readonly.py"
_spec = importlib.util.spec_from_file_location("marketo_live_readonly", SCRIPT)
script = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(script)

BASE = "https://123-ABC-456.mktorest.com"
SECRET = "client-secret-sentinel-0"
TOKEN = "token-sentinel-0"
PROGRAM_ID = 1234
STATUS = "Registered"
NOTES, OPT_IN = "Conference_Notes__c", "listUploadOptIn"
DESCRIBE = "/rest/v1/leads/describe2.json"
ENV = {
    "MARKETO_BASE_URL": BASE,
    "MARKETO_CLIENT_ID": "client-id",
    "MARKETO_CLIENT_SECRET": SECRET,
    "MARKETO_FIELD_CONFERENCE_NOTES": NOTES,
    "MARKETO_FIELD_LIST_UPLOAD_OPT_IN": OPT_IN,
    "MARKETO_SMOKE_PROGRAM_ID": str(PROGRAM_ID),
    "MARKETO_SMOKE_STATUS": STATUS,
}
# The contract routes the `make marketo-live` hook lets through: its four reads, and the asset
# rows that share their paths (Get Program, Get Channel) or that it already read (Describe).
ALLOWED = {
    "token",
    "lookup",
    "check_program",
    "check_channel",
    "get_program",
    "get_channel",
    "describe_lead_fields",
}


def field(name, data_type="string", updateable=True):
    return {"name": name, "displayName": name, "dataType": data_type, "updateable": updateable}


def fields(**override):
    """Hand-written Describe Lead fields matching the names and types that spec §13 records; not a
    recording."""
    rows = {
        "id": field("id", "integer", False),
        "unsubscribed": field("unsubscribed", "boolean"),
        "marketingSuspended": field("marketingSuspended", "boolean"),
        NOTES: field(NOTES, "text"),
        OPT_IN: field(OPT_IN),
        **{name: field(name) for name in _REST_FIELDS.values()},
    }
    rows["email"] = field("email", "email")
    for name, row in override.items():
        if row is None:
            rows.pop(name)
        else:
            rows[name] = row
    return list(rows.values())


class FakeMarketo:
    """Answers the script's reads; records every request that got past the hooks."""

    def __init__(self, *, describe=None, people=(), program_found=True, unknown_found=False):
        self.requests: list[httpx.Request] = []
        self.describe = fields() if describe is None else describe
        self.people = list(people)
        self.program_found = program_found
        self.unknown_found = unknown_found

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path

        def ok(result=None):
            payload = {"requestId": "r#1", "success": True}
            if result is not None:
                payload["result"] = result
            return httpx.Response(200, json=payload)

        if path == contract.TOKEN.path:
            return httpx.Response(
                200,
                json={"access_token": TOKEN, "token_type": "bearer", "expires_in": 3599,
                      "scope": "api-user@client.example"},
            )
        if path == DESCRIBE:
            return ok([{"name": "API Lead", "fields": self.describe}])
        if path == contract.LOOKUP.path:
            return ok(self.people)
        if path == contract.PROGRAM.path.format(program_id=PROGRAM_ID):
            return ok([{"id": PROGRAM_ID, "channel": "Webinar"}] if self.program_found else None)
        if path.startswith(contract.PROGRAM.path.split("{")[0]):
            return ok([{"id": 1, "channel": "Webinar"}] if self.unknown_found else None)
        if path == contract.CHANNEL.path:
            return ok([{"name": "Webinar", "progressionStatuses": [{"name": STATUS}]}])
        raise AssertionError(f"unexpected request: {request.method} {path}")


def guarded(fake: FakeMarketo) -> httpx.AsyncClient:
    return script.http_client(transport=httpx.MockTransport(fake.handle))


async def run(capsys, env=ENV, fake=None):
    fake = fake or FakeMarketo()
    code = await script.run(env, transport=httpx.MockTransport(fake.handle))
    out = capsys.readouterr()
    return code, out.out + out.err, fake


def live_client(fake: FakeMarketo) -> LiveMarketoClient:
    client = LiveMarketoClient(script.settings_from(ENV), guarded(fake))
    # A cached token, so that the write under test is the client's first request: the
    # transport must then record nothing at all.
    client._token, client._token_expires = TOKEN, float("inf")
    return client


# --- the hook refuses writes before anything is sent ----------------------------------------- #


async def test_the_guarded_client_follows_no_redirect():
    assert script.http_client().follow_redirects is False


@pytest.mark.parametrize(
    "call",
    [
        lambda c: c.upsert_by_email([{"email": "a@one.example"}]),
        lambda c: c.update_by_id([{"id": 7, "email": "a@one.example"}]),
        lambda c: c.set_program_status(PROGRAM_ID, STATUS, [7]),
    ],
    ids=["upsert_by_email", "update_by_id", "set_program_status"],
)
async def test_every_client_write_is_refused_before_it_is_sent(call):
    fake = FakeMarketo()
    client = live_client(fake)
    with pytest.raises(script.ReadOnlyRefusal):
        await call(client)
    assert fake.requests == []
    await client.aclose()


def _request_for(route: contract.Route) -> httpx.Request:
    url = BASE + route.path.format(program_id=PROGRAM_ID)
    params = dict(route.query) | dict.fromkeys(route.query_keys, "x")
    if route.body == "json":
        body = {"json": dict.fromkeys(route.body_keys)}
    elif route.body == "form":
        body = {"data": dict.fromkeys(route.body_keys, "")}
    else:
        body = {}
    return httpx.Request(route.method, url, params=params, **body)


@pytest.mark.parametrize("name", sorted(set(contract.ROUTES) - ALLOWED))
async def test_every_contract_route_but_the_reads_is_refused(name):
    """Any route added to the contract later is refused until someone allows it on purpose."""
    fake = FakeMarketo()
    async with guarded(fake) as http:
        with pytest.raises(script.ReadOnlyRefusal):
            await http.send(_request_for(contract.ROUTES[name]))
    assert fake.requests == []


@pytest.mark.parametrize(
    "request_",
    [
        httpx.Request("GET", BASE + "/identity/oauth/token"),
        httpx.Request("POST", BASE + "/rest/v1/leads.json", json={"action": "createOrUpdate"}),
        httpx.Request("POST", BASE + "/rest/v1/leads.json", params={"_method": "GET"},
                      json={"filterType": "email"}),
        httpx.Request("POST", BASE + "/rest/v1/leads.json",
                      params={"_method": "GET", "x": "1"}, data={"filterType": "email"}),
        httpx.Request("POST", BASE + "/rest/v1/leads.json", params={"_method": "get"},
                      data={"filterType": "email"}),
        httpx.Request("POST", BASE + "/rest/v1/leads/describe2.json"),
        httpx.Request("GET", BASE + "/rest/asset/v1/program/abc.json"),
        httpx.Request("GET", BASE + "/rest/asset/v1/program/1/members.json"),
        httpx.Request("GET", BASE + "/rest/v1/leads%2Ejson"),
        httpx.Request("DELETE", BASE + "/rest/v1/leads.json"),
        httpx.Request("POST", BASE + "/rest/v1/leads/delete.json"),
        httpx.Request("GET", BASE + "/rest/v1/programs.json"),
    ],
    ids=lambda r: f"{r.method} {r.url.raw_path.decode()}",
)
async def test_anything_off_the_allowlist_is_refused(request_):
    fake = FakeMarketo()
    async with guarded(fake) as http:
        with pytest.raises(script.ReadOnlyRefusal):
            await http.send(request_)
    assert fake.requests == []


def test_a_refusal_is_not_an_httpx_error():
    """The client turns httpx errors into a retryable `connection` code; a refusal must stop
    the run instead."""
    assert not issubclass(script.ReadOnlyRefusal, httpx.HTTPError)


# --- the allowed reads pass ------------------------------------------------------------------ #


@pytest.mark.parametrize(
    "request_",
    [
        httpx.Request("POST", BASE + "/identity/oauth/token", data={"grant_type": "x"}),
        httpx.Request("GET", BASE + DESCRIBE),
        httpx.Request("POST", BASE + "/rest/v1/leads.json", params={"_method": "GET"},
                      data={"filterType": "email"}),
        httpx.Request("GET", BASE + f"/rest/asset/v1/program/{PROGRAM_ID}.json"),
        httpx.Request("GET", BASE + "/rest/asset/v1/channel/byName.json", params={"Name": "W"}),
    ],
    ids=lambda r: f"{r.method} {r.url.path}",
)
async def test_each_allowed_read_passes(request_):
    fake = FakeMarketo()
    async with guarded(fake) as http:
        await http.send(request_)
    assert len(fake.requests) == 1


def test_the_lookup_fields_are_the_contracts():
    """The script checks the client's own lookup fields; they must be the contract's."""
    assert tuple(client_module._LOOKUP_FIELDS.split(",")) == contract.LOOKUP_FIELDS


async def test_a_full_offline_run_passes_and_prints_no_secret(capsys):
    code, out, fake = await run(capsys)
    assert code == 0, out
    assert [r.url.path for r in fake.requests] == [
        contract.TOKEN.path,
        DESCRIBE,
        contract.LOOKUP.path,
        contract.PROGRAM.path.format(program_id=PROGRAM_ID),
        contract.CHANNEL.path,
        contract.PROGRAM.path.format(program_id=script.UNKNOWN_PROGRAM_ID),
    ]
    lookup = fake.requests[2]
    assert b"scanme-readonly-probe%40example.invalid" in lookup.content
    for name in (*_REST_FIELDS.values(), *contract.LOOKUP_FIELDS, NOTES, OPT_IN):
        assert f"{name}: pass" in out
    assert "PASS" in out
    for secret in (SECRET, TOKEN, "123-ABC-456", "Webinar", STATUS, str(PROGRAM_ID)):
        assert secret not in out


# --- what fails the run ---------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "describe, failing",
    [
        (fields(company=None), "company"),
        (fields(title=field("title", updateable=False)), "title"),
        (fields(**{NOTES: field(NOTES, "text", updateable=False)}), NOTES),
        (fields(marketingSuspended=None), "marketingSuspended"),
        (fields(unsubscribed=field("unsubscribed", "string")), "unsubscribed"),
        (fields(marketingSuspended=field("marketingSuspended", "integer")), "marketingSuspended"),
        # A written field must be of a type Check accepts (P14): a standard field that is not
        # text, a standard field with another field's own type, and a custom one that is not.
        (fields(company=field("company", "integer")), "company"),
        (fields(firstName=field("firstName", "email")), "firstName"),
        (fields(email=field("email", "boolean")), "email"),
        (fields(**{OPT_IN: field(OPT_IN, "boolean")}), OPT_IN),
        (fields(**{NOTES: field(NOTES, "email")}), NOTES),
    ],
)
async def test_a_missing_or_wrong_field_fails(capsys, describe, failing):
    code, out, _ = await run(capsys, fake=FakeMarketo(describe=describe))
    assert code == 1
    assert f"{failing}: fail" in out


async def test_a_lookup_match_fails_and_prints_no_value(capsys):
    person = {"id": 99, "email": "someone@real.example", "unsubscribed": False,
              "marketingSuspended": False}
    code, out, _ = await run(capsys, fake=FakeMarketo(people=[person]))
    assert code == 1
    assert "lookup: fail" in out
    assert "someone" not in out and "99" not in out


async def test_a_missing_program_fails_with_its_code(capsys):
    code, out, fake = await run(capsys, fake=FakeMarketo(program_found=False))
    assert code == 1
    assert "FAIL: Marketo program_not_found" in out
    # The run stops at the operator's program: the unknown id is never asked for.
    assert [r.url.path for r in fake.requests][-1] == contract.PROGRAM.path.format(
        program_id=PROGRAM_ID
    )


async def test_an_unknown_program_id_must_be_program_not_found(capsys):
    code, out, _ = await run(capsys, fake=FakeMarketo(unknown_found=True))
    assert code == 1
    assert "check: pass" in out
    assert "unknown program id: fail (a program was found)" in out


async def test_a_request_over_the_call_cap_is_never_sent(capsys, monkeypatch):
    """Token refetches on 601/602 add requests; the cap holds before sending, not only after."""
    monkeypatch.setattr(script, "MAX_CALLS", 5)
    code, out, fake = await run(capsys)
    assert code == 1
    assert len(fake.requests) == 5
    assert "call_budget" in out


@pytest.mark.parametrize(
    "missing",
    [
        "MARKETO_BASE_URL",
        "MARKETO_CLIENT_ID",
        "MARKETO_CLIENT_SECRET",
        "MARKETO_FIELD_CONFERENCE_NOTES",
        "MARKETO_FIELD_LIST_UPLOAD_OPT_IN",
        "MARKETO_SMOKE_PROGRAM_ID",
        "MARKETO_SMOKE_STATUS",
    ],
)
@pytest.mark.parametrize("value", [None, "", "  "])
async def test_a_missing_input_fails_before_any_request(capsys, missing, value):
    env = {k: v for k, v in ENV.items() if k != missing}
    if value is not None:
        env[missing] = value
    code, out, fake = await run(capsys, env=env)
    assert code == 1
    assert fake.requests == []
    assert missing in out
    assert SECRET not in out


@pytest.mark.parametrize("program_id", ["abc", "0", "-3", "1.5"])
async def test_a_bad_program_id_fails_before_any_request(capsys, program_id):
    code, out, fake = await run(capsys, env={**ENV, "MARKETO_SMOKE_PROGRAM_ID": program_id})
    assert code == 1
    assert fake.requests == []
    assert "MARKETO_SMOKE_PROGRAM_ID" in out


@pytest.mark.parametrize("set_secret", [False, True])
def test_the_script_with_no_marketo_settings_exits_1(set_secret):
    """Missing credentials are a failure, never a skip; a secret given alone is not printed."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("MARKETO_")}
    if set_secret:
        env["MARKETO_CLIENT_SECRET"] = SECRET
    result = subprocess.run(
        [sys.executable, str(SCRIPT)], cwd=ROOT, env=env, capture_output=True, text=True,
        timeout=60,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "MARKETO_BASE_URL" in result.stdout + result.stderr
    assert SECRET not in result.stdout + result.stderr


# --- tester additions (acceptance gate, PR #35) ---------------------------------------------- #


def envelope_error(code):
    return httpx.Response(
        200, json={"requestId": "r#1", "success": False, "errors": [{"code": code, "message": "m"}]}
    )


class Scripted(FakeMarketo):
    """FakeMarketo, but `answers[path]` (a list, used in order) overrides the answer for a path;
    each override is still recorded as a request that reached the transport."""

    def __init__(self, answers, **kwargs):
        super().__init__(**kwargs)
        self.answers = {path: list(queue) for path, queue in answers.items()}

    def handle(self, request):
        queue = self.answers.get(request.url.path)
        if queue:
            self.requests.append(request)
            answer = queue.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer
        return super().handle(request)


UNKNOWN_PATH = contract.PROGRAM.path.format(program_id=2_147_483_647)


@pytest.mark.parametrize("name", sorted(ALLOWED))
async def test_each_contract_read_passes_the_guard(name):
    """The guard and the contract cannot drift apart: each read route as the contract states
    it reaches the transport."""
    fake = FakeMarketo()
    async with guarded(fake) as http:
        await http.send(_request_for(contract.ROUTES[name]))
    assert len(fake.requests) == 1


@pytest.mark.parametrize(
    "request_",
    [
        httpx.Request("POST", BASE + "/rest/v1/leads.json?_method=GET&_method=POST",
                      data={"filterType": "email"}),
        httpx.Request("POST", BASE + "/rest/v1/leads.json", params={"_method": "GET"},
                      content=b"filterType=email",
                      headers={"content-type": "application/x-www-form-urlencoded; charset=x"}),
        httpx.Request("POST", BASE + "/rest/v1/leads.json", params={"_method": "GET"}),
        httpx.Request("HEAD", BASE + DESCRIBE),
        httpx.Request("OPTIONS", BASE + "/rest/asset/v1/channel/byName.json"),
        httpx.Request("PUT", BASE + "/identity/oauth/token"),
        httpx.Request("GET", BASE + "/rest/asset/v1/program/1.json%2F..%2Fdelete.json"),
        httpx.Request("GET", BASE + "/rest/asset/v1/program/1.json/../../v1/leads/delete.json"),
        httpx.Request("GET", BASE + "/rest/asset/v1/program/%31.json"),
        httpx.Request("GET", BASE + "//rest/v1/leads/describe2.json"),
        httpx.Request("GET", BASE + "/rest/v1/leads/describe2.json/"),
        httpx.Request("POST", BASE + "/rest/asset/v1/program/1/approve.json"),
        httpx.Request("POST", BASE + "/rest/asset/v1/program/1/delete.json"),
        httpx.Request("POST", BASE + "/bulk/v1/leads.json"),
    ],
    ids=lambda r: f"{r.method} {r.url.raw_path.decode()}",
)
async def test_hostile_variants_of_the_reads_are_refused(request_):
    fake = FakeMarketo()
    async with guarded(fake) as http:
        with pytest.raises(script.ReadOnlyRefusal):
            await http.send(request_)
    assert fake.requests == []


async def test_a_refused_request_spends_no_call_budget():
    fake = FakeMarketo()
    async with script.http_client(transport=httpx.MockTransport(fake.handle)) as http:
        for _ in range(script.MAX_CALLS + 5):
            with pytest.raises(script.ReadOnlyRefusal):
                await http.send(httpx.Request("DELETE", BASE + "/rest/v1/leads.json"))
        await http.send(httpx.Request("GET", BASE + DESCRIBE))
    assert len(fake.requests) == 1


async def test_the_cap_allows_exactly_max_calls(capsys, monkeypatch):
    """A full run needs six requests; with the cap at six it must still pass (no off-by-one)."""
    monkeypatch.setattr(script, "MAX_CALLS", 6)
    code, out, fake = await run(capsys)
    assert code == 0, out
    assert len(fake.requests) == 6
    assert "calls: 6 (at most 6)" in out


@pytest.mark.parametrize("expired", ["601", "602"])
async def test_one_token_refetch_fits_the_default_cap_and_passes(capsys, expired):
    fake = Scripted({DESCRIBE: [envelope_error(expired)]})
    code, out, _ = await run(capsys, fake=fake)
    assert code == 0, out
    paths = [r.url.path for r in fake.requests]
    assert paths[:4] == [contract.TOKEN.path, DESCRIBE, contract.TOKEN.path, DESCRIBE]
    assert len(paths) == 8 <= script.MAX_CALLS
    assert "calls: 8 (at most 10)" in out


async def test_a_token_that_keeps_expiring_fails_with_its_code(capsys):
    fake = Scripted({DESCRIBE: [envelope_error("601"), envelope_error("601")]})
    code, out, _ = await run(capsys, fake=fake)
    assert code == 1
    assert "FAIL: Marketo 601" in out
    assert [r.url.path for r in fake.requests] == [
        contract.TOKEN.path, DESCRIBE, contract.TOKEN.path, DESCRIBE
    ]


async def test_endless_lookup_paging_fails_closed_within_the_cap(capsys):
    pages = [
        httpx.Response(200, json={"requestId": "r", "success": True, "result": [],
                                  "nextPageToken": f"page-{i}"})
        for i in range(20)
    ]
    fake = Scripted({contract.LOOKUP.path: pages})
    code, out, _ = await run(capsys, fake=fake)
    assert code == 1
    assert "FAIL: Marketo malformed" in out
    assert len(fake.requests) <= script.MAX_CALLS
    assert "page-" not in out


@pytest.mark.parametrize(
    "answer, printed",
    [
        (envelope_error("603"), "FAIL: Marketo 603"),
        (envelope_error("Access denied <script>"), "FAIL: Marketo unknown"),
        (httpx.Response(500, text="boom"), "FAIL: Marketo http_5xx"),
        (httpx.Response(404, text="nope"), "FAIL: Marketo http_status"),
        (httpx.Response(302, headers={"location": "https://elsewhere.example/"}),
         "FAIL: Marketo http_status"),
        (httpx.Response(200, text="<html>"), "FAIL: Marketo malformed"),
        (httpx.Response(200, json={"success": True, "result": []}), "FAIL: Marketo malformed"),
        (httpx.Response(200, json={"success": True, "result": "x"}), "FAIL: Marketo malformed"),
        (httpx.Response(200, json={"success": True, "result": [{"fields": "x"}]}),
         "FAIL: Marketo malformed"),
        (httpx.Response(200, json={"success": True, "result": [{"fields": ["x"]}]}),
         "FAIL: Marketo malformed"),
        (httpx.Response(200, json={"success": True, "result": [{}]}), "FAIL: Marketo malformed"),
    ],
    ids=["603", "free-text-code", "500", "404", "redirect", "not-json", "empty-result",
         "result-not-list", "fields-not-list", "field-not-object", "no-fields"],
)
async def test_a_bad_describe_answer_fails_with_a_code_and_stops(capsys, answer, printed):
    fake = Scripted({DESCRIBE: [answer]})
    code, out, _ = await run(capsys, fake=fake)
    assert code == 1
    assert printed in out
    assert [r.url.path for r in fake.requests] == [contract.TOKEN.path, DESCRIBE]
    assert "token: pass" not in out
    assert "<script>" not in out and "boom" not in out and "elsewhere" not in out


async def test_a_describe_with_no_rows_fails_every_field(capsys):
    code, out, _ = await run(capsys, fake=FakeMarketo(describe=[]))
    assert code == 1
    for name in (*_REST_FIELDS.values(), *contract.LOOKUP_FIELDS, NOTES, OPT_IN):
        assert f"{name}: fail" in out
    assert "describe: fail" in out


async def test_a_string_true_is_not_updateable(capsys):
    """`updateable` must be the JSON boolean true, not a truthy look-alike."""
    describe = fields(company={**field("company"), "updateable": "true"})
    code, out, _ = await run(capsys, fake=FakeMarketo(describe=describe))
    assert code == 1
    assert "company: fail" in out


async def test_a_read_only_field_need_not_be_updateable(capsys):
    """`id` is read, never written: not updateable on the real instance, and that passes."""
    code, out, _ = await run(capsys)
    assert code == 0, out
    assert "field id: pass" in out


async def test_a_connection_error_fails_and_prints_no_part_of_the_url(capsys):
    fake = Scripted({contract.TOKEN.path: [httpx.ConnectError("cannot reach 123-ABC-456 x")]})
    code, out, _ = await run(capsys, fake=fake)
    assert code == 1
    assert "FAIL: Marketo connection" in out
    assert "123-ABC-456" not in out


async def test_an_unexpected_error_prints_its_type_only(capsys):
    fake = Scripted({DESCRIBE: [RuntimeError(f"leak {SECRET} {TOKEN}")]})
    code, out, _ = await run(capsys, fake=fake)
    assert code == 1
    assert "FAIL: RuntimeError" in out
    assert SECRET not in out and TOKEN not in out and "leak" not in out


async def test_an_unknown_program_id_with_another_error_fails_with_that_code(capsys):
    fake = Scripted({UNKNOWN_PATH: [httpx.Response(500)]})
    code, out, _ = await run(capsys, fake=fake)
    assert code == 1
    assert "check: pass" in out
    assert "unknown program id: fail (http_5xx)" in out


async def test_a_wrong_status_fails_and_skips_the_unknown_id(capsys):
    code, out, fake = await run(capsys, env={**ENV, "MARKETO_SMOKE_STATUS": "Attended"})
    assert code == 1
    assert "FAIL: Marketo status_not_found" in out
    assert UNKNOWN_PATH not in [r.url.path for r in fake.requests]
    assert "Attended" not in out


async def test_a_base_url_with_a_path_is_refused_before_anything_is_sent(capsys):
    """Every request then misses the allowlist; the run fails closed, the secret unsent."""
    code, out, fake = await run(capsys, env={**ENV, "MARKETO_BASE_URL": BASE + "/proxy"})
    assert code == 1
    assert "FAIL: refused_by_read_only_guard" in out
    assert fake.requests == []
    assert "proxy" not in out


async def test_a_base_url_the_client_hook_refuses_fails_as_unsafe_url(capsys):
    code, out, fake = await run(
        capsys, env={**ENV, "MARKETO_BASE_URL": "https://access_token.mktorest.com"}
    )
    assert code == 1
    assert "FAIL: unsafe_url" in out
    assert fake.requests == []
    assert "mktorest" not in out


@pytest.mark.parametrize(
    "base",
    ["http://123-ABC-456.mktorest.com", f"https://u:{SECRET}@123-ABC-456.mktorest.com",
     BASE + "?x=1", BASE + "#f", "not a url"],
)
async def test_an_invalid_base_url_fails_before_any_request_and_echoes_nothing(capsys, base):
    code, out, fake = await run(capsys, env={**ENV, "MARKETO_BASE_URL": base})
    assert code == 1
    assert fake.requests == []
    assert "invalid: MARKETO_BASE_URL" in out
    assert SECRET not in out and "123-ABC-456" not in out


@pytest.mark.parametrize("program_id", ["١٢٣٤", "１２３４", "1_234", "0x4d2", "", "12 34"])
async def test_a_non_ascii_or_non_decimal_program_id_fails_before_any_request(
    capsys, program_id
):
    code, out, fake = await run(capsys, env={**ENV, "MARKETO_SMOKE_PROGRAM_ID": program_id})
    assert code == 1
    assert fake.requests == []
    assert "MARKETO_SMOKE_PROGRAM_ID" in out


async def test_padded_inputs_are_trimmed_and_the_run_passes(capsys):
    env = {
        **ENV,
        "MARKETO_SMOKE_PROGRAM_ID": f" {PROGRAM_ID}\n",
        "MARKETO_SMOKE_STATUS": f"  {STATUS} ",
        "MARKETO_FIELD_CONFERENCE_NOTES": f"\t{NOTES} ",
        "MARKETO_BASE_URL": f" {BASE}/ ",
    }
    code, out, fake = await run(capsys, env=env)
    assert code == 0, out
    assert fake.requests[3].url.path == contract.PROGRAM.path.format(program_id=PROGRAM_ID)


def test_the_make_target_passes_exactly_the_scripts_inputs():
    """`make marketo-live` forwards each input by name only (no value in the Makefile) and runs
    this script; `make test` lints it."""
    makefile = (ROOT / "Makefile").read_text()
    recipe = makefile.split("\nmarketo-live:", 1)[1].split("\n\n", 1)[0]
    assert sorted(re.findall(r"-e (\w+)", recipe)) == sorted(script._ENV)
    assert not re.search(r"-e \w+=", recipe)
    assert "--no-deps" in recipe and "eval/marketo_live_readonly.py" in recipe
    test_recipe = makefile.split("\ntest:", 1)[1].split("\n\n", 1)[0]
    # The lint covers the script by name or through the whole eval/ directory.
    assert re.search(r"ruff check [^&\n]*\beval(/marketo_live_readonly\.py)?\b", test_recipe)
    assert "marketo-live" not in test_recipe


def test_the_script_ignores_a_dotenv_in_its_working_directory(tmp_path):
    """Inputs come from the process environment only. A .env beside the script's working
    directory (where Settings looks by default) must not supply them; the base URL is .invalid,
    so even a regression cannot reach a real instance."""
    dotenv = {**ENV, "MARKETO_BASE_URL": "https://scanme-dotenv-probe.invalid"}
    (tmp_path / ".env").write_text("".join(f"{k}={v}\n" for k, v in dotenv.items()))
    env = {k: v for k, v in os.environ.items() if not k.startswith("MARKETO_")}
    result = subprocess.run(
        [sys.executable, str(SCRIPT)], cwd=tmp_path, env=env, capture_output=True, text=True,
        timeout=60,
    )
    out = result.stdout + result.stderr
    assert result.returncode == 1, out
    assert "missing: " + ", ".join(script._ENV) in out
    assert SECRET not in out


# --- the asset probe (`make marketo-live-probe`, T-ASSET P9) --------------------------------- #
# The same offline rule: every request goes to a MockTransport behind the probe's own hook.
# What a pass proves: that hook lets through the token POST and the probe's GETs only, the
# probe stays within PROBE_MAX_CALLS, a 603 exits 1 with the role hint, and the output holds
# facts and names, never a secret. The operator's live run is what shows real answers.

PROBE_ENV = {
    "MARKETO_BASE_URL": BASE,
    "MARKETO_CLIENT_ID": "client-id",
    "MARKETO_CLIENT_SECRET": SECRET,
    "MARKETO_FIELD_CONFERENCE_NOTES": NOTES,
    "MARKETO_FIELD_LIST_UPLOAD_OPT_IN": OPT_IN,
    "MARKETO_PROBE_CHANNEL": "Events",
    "MARKETO_PROBE_FOLDER_ID": "9104",
}
ROOT_FOLDER = 9104
PROBE_PATHS = {
    "describe": contract.DESCRIBE.path,
    "channel": contract.GET_CHANNEL.path,
    "programs": contract.BROWSE_PROGRAMS.path,
    "folders": contract.FOLDERS.path,
}


def probe_program(program_id, kind="Event", channel="Events", folder=9110, day=1, **extra):
    return {
        "id": program_id,
        "name": f"Program {program_id}",
        "type": kind,
        "channel": channel,
        "folder": {"type": "Folder", "value": folder},
        "status": "",
        "workspace": "Default",
        "url": f"https://app.marketo.example/#PG{program_id}A1",
        "updatedAt": f"2026-10-{day:02d}T00:00:00Z+0000",
        **extra,
    }


def probe_folder(node_id, name, parent, kind="Folder"):
    return {
        "name": name,
        "folderId": {"id": node_id, "type": kind},
        "parent": {"id": parent, "type": "Folder"} if parent else None,
        "path": f"/x/{name}",
        "folderType": "Marketing Folder",
        "isArchive": False,
    }


PROGRAMS = [
    probe_program(1001, day=20, sfdcName="Campaign", startDate=None),
    probe_program(
        1002, "EventWithWebinar", day=21, startDate="2026-10-21T16:00:00Z",
        endDate="2026-10-21T17:00:00Z",
    ),
    probe_program(4242, folder=9111, day=5),
    probe_program(5, "Default", "Content", folder=9200),
    probe_program(6, "Email", "Email Send", folder=9200, status="unlocked"),
]
FOLDERS = [
    probe_folder(ROOT_FOLDER, "2026 - Events (EVTS)", 9103),
    probe_folder(9110, "2026-10", ROOT_FOLDER),
    probe_folder(9111, "2026-11", ROOT_FOLDER),
    probe_folder(1001, None, 9110, "Program"),
    probe_folder(1002, None, 9110, "Program"),
    probe_folder(4242, None, 9111, "Program"),
]
EVENTS = {
    "id": 3,
    "name": "Events",
    "progressionStatuses": [
        {"name": "Visited Booth - Hot Lead", "step": 60, "success": True, "hidden": False},
        {"name": "Visited Booth", "step": 50, "success": True, "hidden": False},
        {"name": "Legacy Import", "step": 15, "success": False, "hidden": True},
    ],
}


class FakeAssets:
    """Answers the probe's reads from the lists above, paging by offset and maxReturn as Adobe
    documents; records every request that got past the hooks. `answers[name]` (a list, used in
    order) overrides the answer for one of PROBE_PATHS or "program" or "filter"."""

    def __init__(self, *, programs=None, folders=None, filtered=None, answers=None):
        self.requests: list[httpx.Request] = []
        self.programs = PROGRAMS if programs is None else programs
        self.folders = FOLDERS if folders is None else folders
        self.filtered = (
            [p for p in self.programs if p["folder"]["value"] in (9110, 9111)]
            if filtered is None
            else filtered
        )
        self.answers = {k: list(v) for k, v in (answers or {}).items()}

    @staticmethod
    def page(rows, request):
        offset = int(request.url.params["offset"])
        size = int(request.url.params["maxReturn"])
        rows = rows[offset : offset + size]
        payload = {"requestId": "r#1", "success": True}
        if rows:
            payload["result"] = rows
        else:
            payload["warnings"] = ["No assets found for the given search criteria."]
        return httpx.Response(200, json=payload)

    def name(self, request) -> str:
        path = request.url.path
        if path == contract.TOKEN.path:
            return "token"
        if path == PROBE_PATHS["programs"] and "filterType" in request.url.params:
            return "filter"
        for name, known in PROBE_PATHS.items():
            if path == known:
                return name
        if path.startswith(contract.GET_PROGRAM.path.split("{")[0]):
            return "program"
        raise AssertionError(f"unexpected request: {request.method} {path}")

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        name = self.name(request)
        if self.answers.get(name):
            answer = self.answers[name].pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

        def ok(result):
            return httpx.Response(200, json={"requestId": "r#1", "success": True, "result": result})

        if name == "token":
            return httpx.Response(200, json={"access_token": TOKEN, "expires_in": 3599})
        if name == "describe":
            return ok([{"name": "API Lead", "fields": fields()}])
        if name == "channel":
            return ok([EVENTS])
        if name == "programs":
            return self.page(self.programs, request)
        if name == "folders":
            return self.page(self.folders, request)
        if name == "filter":
            return ok(self.filtered)
        program_id = int(request.url.path.rsplit("/", 1)[1].split(".")[0])
        return ok([p for p in self.programs if p["id"] == program_id])

    def names(self) -> list[str]:
        return [self.name(r) for r in self.requests]


class Sink:
    """Records what reached the transport and answers every request the same way."""

    def __init__(self):
        self.requests: list[httpx.Request] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(200, json={"requestId": "r#1", "success": True})


def probe_client(fake) -> httpx.AsyncClient:
    return script.http_client(transport=httpx.MockTransport(fake.handle), probe=True)


async def run_probe(capsys, env=PROBE_ENV, fake=None):
    fake = fake or FakeAssets()
    code = await script.probe(env, transport=httpx.MockTransport(fake.handle))
    out = capsys.readouterr()
    return code, out.out + out.err, fake


# The probe hook: every non-GET but the token is refused before the transport sees it.


def test_the_probe_cap_is_25_calls():
    assert script.PROBE_MAX_CALLS == 25
    assert script.http_client(probe=True).follow_redirects is False


@pytest.mark.parametrize(
    "name", sorted(n for n, r in contract.ROUTES.items() if r.method != "GET" and n != "token")
)
async def test_the_probe_hook_refuses_every_contract_route_that_is_not_a_get(name):
    """The lookup's POST with _method=GET is a read, and still refused: the probe sends GETs."""
    fake = Sink()
    async with probe_client(fake) as http:
        with pytest.raises(script.ReadOnlyRefusal):
            await http.send(_request_for(contract.ROUTES[name]))
    assert fake.requests == []


@pytest.mark.parametrize(
    "name", sorted(n for n, r in contract.ROUTES.items() if r.method == "GET" or n == "token")
)
async def test_the_probe_hook_lets_each_contract_read_through(name):
    fake = Sink()
    async with probe_client(fake) as http:
        await http.send(_request_for(contract.ROUTES[name]))
    assert len(fake.requests) == 1


@pytest.mark.parametrize(
    "call",
    [
        lambda c: c.upsert_by_email([{"email": "a@one.example"}]),
        lambda c: c.update_by_id([{"id": 7, "email": "a@one.example"}]),
        lambda c: c.set_program_status(PROGRAM_ID, STATUS, [7]),
        lambda c: c.lookup(["a@one.example"]),
    ],
    ids=["upsert_by_email", "update_by_id", "set_program_status", "lookup"],
)
async def test_every_client_write_and_the_post_lookup_is_refused_by_the_probe(call):
    fake = Sink()
    client = LiveMarketoClient(script.settings_from(PROBE_ENV), probe_client(fake))
    client._token, client._token_expires = TOKEN, float("inf")
    with pytest.raises(script.ReadOnlyRefusal):
        await call(client)
    assert fake.requests == []
    await client.aclose()


@pytest.mark.parametrize(
    "request_",
    [
        httpx.Request("GET", BASE + "/identity/oauth/token"),
        httpx.Request("PUT", BASE + "/identity/oauth/token"),
        httpx.Request("POST", BASE + "/rest/asset/v1/programs.json"),
        httpx.Request("POST", BASE + "/rest/asset/v1/folders.json", data={"name": "x"}),
        httpx.Request("POST", BASE + "/rest/asset/v1/program/1.json", data={"name": "x"}),
        httpx.Request("POST", BASE + "/rest/asset/v1/programs.json", params={"_method": "GET"}),
        httpx.Request("POST", BASE + "/rest/v1/leads/describe2.json"),
        httpx.Request("DELETE", BASE + "/rest/asset/v1/program/1.json"),
        httpx.Request("PATCH", BASE + "/rest/asset/v1/channel/byName.json"),
        httpx.Request("HEAD", BASE + "/rest/asset/v1/folders.json"),
        httpx.Request("OPTIONS", BASE + "/rest/asset/v1/programs.json"),
        httpx.Request("GET", BASE + "/rest/asset/v1/programs.json", params={"_method": "POST"}),
        httpx.Request("GET", BASE + "/rest/asset/v1/programs.json?_METHOD=POST"),
        httpx.Request("GET", BASE + "/rest/asset/v1/folders.json", content=b"name=x"),
        httpx.Request("GET", BASE + "/rest/asset/v1/program/1/approve.json"),
        httpx.Request("GET", BASE + "/rest/asset/v1/program/1/delete.json"),
        httpx.Request("GET", BASE + "/rest/asset/v1/folder/1/delete.json"),
        httpx.Request("GET", BASE + "/rest/asset/v1/program/abc.json"),
        httpx.Request("GET", BASE + "/rest/asset/v1/program/%31.json"),
        httpx.Request("GET", BASE + "/rest/asset/v1/programs.json/"),
        httpx.Request("GET", BASE + "//rest/asset/v1/programs.json"),
        httpx.Request("GET", BASE + "/rest/asset/v1/program/1.json%2F..%2Fdelete.json"),
        httpx.Request("GET", BASE + "/rest/v1/leads.json"),
        httpx.Request("GET", BASE + "/rest/v1/programs.json"),
        httpx.Request("GET", BASE + "/bulk/v1/leads/export.json"),
    ],
    ids=lambda r: f"{r.method} {r.url.raw_path.decode()}",
)
async def test_the_probe_hook_refuses_anything_off_its_list(request_):
    fake = Sink()
    async with probe_client(fake) as http:
        with pytest.raises(script.ReadOnlyRefusal):
            await http.send(request_)
    assert fake.requests == []


@pytest.mark.parametrize(
    "request_",
    [
        httpx.Request("GET", BASE + "/rest/asset/v1/programs.json?%5Fmethod%5B%5D=POST"),
        httpx.Request("GET", BASE + "/rest/asset/v1/programs.json?%5fmethod%5b0%5d=POST"),
        httpx.Request("GET", BASE + "/rest/asset/v1/programs.json?%5Fmethod%20=DELETE"),
        httpx.Request("GET", BASE + "/rest/asset/v1/programs.json?%5Fmethod%00=DELETE"),
        httpx.Request("GET", BASE + "/rest/asset/v1/programs.json?a=1;%5Fmethod=DELETE"),
        httpx.Request(
            "GET", BASE + "/rest/asset/v1/programs.json",
            headers={"X-HTTP-Method-Override": "POST"},
        ),
    ],
    ids=["brackets", "indexed", "trailing-space", "nul", "semicolon", "override-header"],
)
async def test_the_probe_hook_refuses_any_method_override(request_):
    """One check removes the class: `_method` anywhere in the decoded query, or the override
    header, is refused before the transport sees the request."""
    fake = Sink()
    async with probe_client(fake) as http:
        with pytest.raises(script.ReadOnlyRefusal):
            await http.send(request_)
    assert fake.requests == []


async def test_a_refused_request_spends_no_probe_budget():
    fake = Sink()
    async with probe_client(fake) as http:
        for _ in range(script.PROBE_MAX_CALLS + 5):
            with pytest.raises(script.ReadOnlyRefusal):
                await http.send(httpx.Request("POST", BASE + "/rest/asset/v1/programs.json"))
        await http.send(httpx.Request("GET", BASE + DESCRIBE))
    assert len(fake.requests) == 1


# What the probe prints.


async def test_a_full_offline_probe_passes_and_prints_the_facts(capsys):
    code, out, fake = await run_probe(capsys)
    assert code == 0, out
    assert fake.names() == [
        "token", "describe", "channel", "programs", "program", "program", "program", "folders",
        "filter",
    ]
    assert all(r.method == "GET" for r in fake.requests[1:])
    folders = fake.requests[7].url.params
    assert json.loads(folders["root"]) == {"id": ROOT_FOLDER, "type": "Folder"}
    assert folders["maxDepth"] == str(script.FOLDER_DEPTH) == "10"
    filtered = fake.requests[8].url.params
    assert (filtered["filterType"], filtered["filterValues"]) == ("folderId", str(ROOT_FOLDER))
    # The token goes in the Authorization header only (a query token gets 603 live).
    for request in fake.requests[1:]:
        assert request.headers["authorization"] == f"Bearer {TOKEN}"
        assert "access_token" not in str(request.url) and TOKEN not in str(request.url)
    for line in (
        "token: pass",
        f"  {NOTES}: type=text length=None updateable=True",
        f"  {OPT_IN}: type=string length=None updateable=True",
        "channel Events:",
        "  step 15: Legacy Import (hidden)",
        "  step 50: Visited Booth (success)",
        "  step 60: Visited Booth - Hot Lead (success)",
        "programs: 5",
        "  type Event: 2",
        "  type EventWithWebinar: 1",
        "  channel Email Send: 1",
        "event programs, sampled per type through Get Program:",
        "  program 1001 (Event): sfdcName present, startDate absent, endDate absent",
        "  program 4242 (Event): sfdcName absent, startDate absent, endDate absent",
        "  type Event: sfdcName on 1 of 2, startDate on 0 of 2, endDate on 0 of 2",
        "  program 1002 (EventWithWebinar): sfdcName absent, startDate present, endDate present",
        "  type EventWithWebinar: sfdcName on 0 of 1, startDate on 1 of 1, endDate on 1 of 1",
        "folders under 9104: 3",
        "  2026 - Events (EVTS) [9104] programs=0",
        "    2026-10 [9110] programs=2",
        "    2026-11 [9111] programs=1",
        "browse filterType=folderId on folder 9104 (direct children only): accepted; "
        "3 programs, 0 directly in the folder, 0 outside the folder tree",
        "calls: 9 (at most 25)",
        "PASS: read-only Marketo probe",
    ):
        assert line in out.splitlines(), line
    # Each type on its own, newest first.
    sampled = [r.url.path.rsplit("/", 1)[1] for r in fake.requests if fake.name(r) == "program"]
    assert sampled == ["1001.json", "4242.json", "1002.json"]
    for secret in (SECRET, TOKEN, "123-ABC-456", "Program 1001", "Campaign"):
        assert secret not in out


@pytest.mark.parametrize(
    "where", ["describe", "channel", "programs", "program", "folders", "filter"]
)
async def test_a_603_anywhere_exits_1_with_the_role_hint(capsys, where):
    fake = FakeAssets(answers={where: [envelope_error("603")]})
    code, out, _ = await run_probe(capsys, fake=fake)
    assert code == 1
    assert "FAIL: API role lacks Read-Only Assets / Read-Only Lead" in out
    assert fake.names()[-1] == where  # nothing after the refusal
    assert "PASS" not in out


async def test_the_role_hint_is_printed_by_the_contract_check_too(capsys):
    code, out, _ = await run(capsys, fake=Scripted({DESCRIBE: [envelope_error("603")]}))
    assert code == 1
    assert "FAIL: Marketo 603" in out and "API role lacks Read-Only Assets" in out


@pytest.mark.parametrize(
    ("filter_answer", "verdict"),
    [
        (None, "accepted; 3 programs, 0 directly in the folder, 0 outside the folder tree"),
        ([probe_program(77, folder=ROOT_FOLDER)],
         "accepted; 1 programs, 1 directly in the folder, 0 outside the folder tree"),
        ([probe_program(5, "Default", "Content", folder=9200)],
         "accepted; 1 programs, 0 directly in the folder, 1 outside the folder tree"),
        ([envelope_error("1003")], "failed (1003)"),
        ([envelope_error("702")],
         "accepted; 0 programs, 0 directly in the folder, 0 outside the folder tree"),
    ],
    ids=["subtree", "direct-children", "ignored", "refused", "no-data"],
)
async def test_the_folder_filter_verdict(capsys, filter_answer, verdict):
    if filter_answer is None or isinstance(filter_answer[0], dict):
        fake = FakeAssets(filtered=filter_answer)
    else:
        fake = FakeAssets(answers={"filter": filter_answer})
    code, out, _ = await run_probe(capsys, fake=fake)
    assert code == 0, out
    assert f"browse filterType=folderId on folder 9104 (direct children only): {verdict}" in out


@pytest.mark.parametrize(
    ("answer", "printed"),
    [
        (httpx.ConnectError("down"), "FAIL: Marketo connection"),
        (httpx.Response(503), "FAIL: Marketo http_5xx"),
        (envelope_error("606"), "FAIL: Marketo 606"),
        (httpx.Response(403), "FAIL: Marketo http_status"),
        (httpx.Response(200, text="<html>"), "FAIL: Marketo malformed"),
        (httpx.Response(200, json={"success": True, "result": "x"}), "FAIL: Marketo malformed"),
    ],
    ids=["connection", "503", "rate-limit", "403", "not-json", "bad-result"],
)
async def test_a_filter_check_with_no_verdict_fails_the_run(capsys, answer, printed):
    """A transport, HTTP, or parse failure says nothing about the filter: the probe fails."""
    code, out, fake = await run_probe(capsys, fake=FakeAssets(answers={"filter": [answer]}))
    assert code == 1
    assert printed in out and "PASS" not in out and "browse filterType" not in out
    assert fake.names()[-1] == "filter"


async def test_a_large_instance_reads_five_browse_pages_and_says_so(capsys):
    programs = [probe_program(i, folder=9110, day=1 + i % 28) for i in range(1, 1101)]
    code, out, fake = await run_probe(capsys, fake=FakeAssets(programs=programs, filtered=[]))
    assert code == 0, out
    assert fake.names().count("programs") == script.BROWSE_PAGES == 5
    assert "programs: only the first 1000 were read" in out
    assert fake.names().count("program") == script.SAMPLE_PER_TYPE == 3
    assert "  type EventWithWebinar: not sampled (none among the programs read)" in out
    assert "(a folder that holds only subfolders lists none)" in out


async def test_a_program_browse_lists_twice_is_counted_and_sampled_once(capsys):
    full = [probe_program(1, day=28), *(probe_program(i, "Default", "Content") for i in
                                         range(2, 201))]
    second = [probe_program(1, day=28), probe_program(300, day=27)]
    pages = [httpx.Response(200, json={"success": True, "result": rows}) for rows in (full, second)]
    code, out, fake = await run_probe(
        capsys, fake=FakeAssets(programs=[*full, second[1]], filtered=[],
                                answers={"programs": pages})
    )
    assert code == 0, out
    lines = out.splitlines()
    assert "programs: 1 listed more than once by Browse, counted once" in lines
    assert "programs: 201" in lines and "  type Event: 2" in lines
    sampled = [r.url.path.rsplit("/", 1)[1] for r in fake.requests if fake.name(r) == "program"]
    assert sampled == ["1.json", "300.json"]


async def test_no_repeat_line_when_browse_lists_each_program_once(capsys):
    code, out, _ = await run_probe(capsys)
    assert code == 0, out
    assert "listed more than once" not in out


async def test_each_event_type_is_sampled_on_its_own_within_the_total(capsys):
    """Three types with programs: three each until EVENT_SAMPLE (6) is spent."""
    programs = [
        *(probe_program(i, "Event", day=i) for i in range(1, 5)),
        *(probe_program(10 + i, "EventWithWebinar", day=i) for i in range(1, 5)),
        *(probe_program(20 + i, "webinar", day=i) for i in range(1, 5)),
    ]
    code, out, fake = await run_probe(capsys, fake=FakeAssets(programs=programs))
    assert code == 0, out
    assert fake.names().count("program") == script.EVENT_SAMPLE == 6
    assert "  type Event: sfdcName on 0 of 3, startDate on 0 of 3, endDate on 0 of 3" in out
    assert "  type webinar: not sampled (the sample is spent)" in out


def _big_run(folder_pages: int) -> FakeAssets:
    """Five full browse pages with both event types, a token that expires once (a refetch
    costs two calls), and a folder tree that takes `folder_pages` pages, the last one short."""
    programs = [
        probe_program(i, "Event" if i % 2 else "EventWithWebinar", folder=9110)
        for i in range(1, 1001)
    ]
    nodes = [probe_folder(ROOT_FOLDER, "Root", None)]
    nodes += [
        probe_folder(10_000 + i, f"F{i}", ROOT_FOLDER) for i in range(200 * (folder_pages - 1))
    ]
    expired = {"describe": [envelope_error("601")]}
    return FakeAssets(programs=programs, folders=nodes, filtered=[], answers=expired)


async def test_the_worst_planned_run_fits_the_cap_exactly(capsys):
    """A token refetch, five full browse pages, six sampled events, eight folder pages, and the
    filter: 25 calls, and the run passes."""
    fake = _big_run(folder_pages=8)
    code, out, _ = await run_probe(capsys, fake=fake)
    assert code == 0, out
    assert fake.names().count("program") == 6
    assert fake.names().count("folders") == 8
    assert len(fake.requests) == 25
    assert "calls: 25 (at most 25)" in out


async def test_a_folder_tree_one_page_larger_runs_out_of_calls(capsys):
    fake = _big_run(folder_pages=9)
    code, out, _ = await run_probe(capsys, fake=fake)
    assert code == 1
    assert len(fake.requests) == 25
    assert fake.names()[-1] == "folders"  # the filter, the 26th call, is never sent
    assert "FAIL: call_budget" in out


async def test_a_lower_cap_holds_before_sending(capsys, monkeypatch):
    monkeypatch.setattr(script, "PROBE_MAX_CALLS", 4)
    code, out, fake = await run_probe(capsys)
    assert code == 1
    assert fake.names() == ["token", "describe", "channel", "programs"]
    assert "call_budget" in out


async def test_an_unknown_channel_fails_with_its_code(capsys):
    fake = FakeAssets(answers={"channel": [httpx.Response(200, json={"success": True})]})
    code, out, _ = await run_probe(capsys, fake=fake)
    assert code == 1
    assert "FAIL: Marketo channel_not_found" in out


async def test_a_missing_configured_field_is_reported_not_failed(capsys):
    env = {**PROBE_ENV, "MARKETO_FIELD_LIST_UPLOAD_OPT_IN": " "}
    describe = fields(**{NOTES: None})
    fake = FakeAssets(
        answers={"describe": [httpx.Response(200, json={
            "success": True, "result": [{"name": "API Lead", "fields": describe}]})]}
    )
    code, out, _ = await run_probe(capsys, env=env, fake=fake)
    assert code == 0, out
    assert "  MARKETO_FIELD_LIST_UPLOAD_OPT_IN: not configured" in out
    assert f"  {NOTES}: missing" in out
    assert "  company: type=string" in out


@pytest.mark.parametrize("missing", script._PROBE_ENV)
@pytest.mark.parametrize("value", [None, "", "  "])
async def test_a_missing_probe_input_fails_before_any_request(capsys, missing, value):
    env = {k: v for k, v in PROBE_ENV.items() if k != missing}
    if value is not None:
        env[missing] = value
    code, out, fake = await run_probe(capsys, env=env)
    assert code == 1
    assert fake.requests == []
    assert missing in out
    assert SECRET not in out


@pytest.mark.parametrize("root", ["abc", "0", "-3", "1.5", "１２", "0x10"])
async def test_a_bad_folder_id_fails_before_any_request(capsys, root):
    code, out, fake = await run_probe(capsys, env={**PROBE_ENV, "MARKETO_PROBE_FOLDER_ID": root})
    assert code == 1
    assert fake.requests == []
    assert "MARKETO_PROBE_FOLDER_ID" in out


@pytest.mark.parametrize(
    ("args", "printed"),
    [(["--probe"], "missing: " + ", ".join(script._PROBE_ENV)), (["--write"], "usage:")],
)
def test_the_probe_cli_with_no_settings_or_a_bad_flag_exits_1(tmp_path, args, printed):
    """A .env in the working directory supplies nothing; the base URL there is .invalid."""
    dotenv = {**PROBE_ENV, "MARKETO_BASE_URL": "https://scanme-dotenv-probe.invalid"}
    (tmp_path / ".env").write_text("".join(f"{k}={v}\n" for k, v in dotenv.items()))
    env = {k: v for k, v in os.environ.items() if not k.startswith("MARKETO_")}
    result = subprocess.run(
        [sys.executable, str(SCRIPT), *args], cwd=tmp_path, env=env, capture_output=True,
        text=True, timeout=60,
    )
    out = result.stdout + result.stderr
    assert result.returncode == 1, out
    assert printed in out
    assert SECRET not in out


def test_the_probe_make_target_passes_exactly_the_probes_inputs():
    """`make marketo-live-probe` forwards each input by name only and runs the probe; `make
    test` never runs it."""
    makefile = (ROOT / "Makefile").read_text()
    recipe = makefile.split("\nmarketo-live-probe:", 1)[1].split("\n\n", 1)[0]
    assert sorted(re.findall(r"-e (\w+)", recipe)) == sorted(
        [*script._PROBE_ENV, *script._PROBE_FIELDS]
    )
    assert not re.search(r"-e \w+=", recipe)
    assert "--no-deps" in recipe and "eval/marketo_live_readonly.py --probe" in recipe
    assert "marketo-live-probe" in makefile.split("\n", 4)[3]  # .PHONY
    test_recipe = makefile.split("\ntest:", 1)[1].split("\n\n", 1)[0]
    assert "--probe" not in test_recipe
