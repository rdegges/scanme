"""The read-only guard of eval/marketo_live_readonly.py, offline (spec §13, PR 1 part 3).

No test here reaches the network: every request goes to httpx.MockTransport behind the script's
own allowlist hook. What a pass proves: the hook refuses every write route (and any route not on
its list) before the transport sees it, the reads the script makes pass, and the script exits 1
on missing input, a failed check, or a refusal, printing codes and names only. It does not prove
that a real instance answers these reads; the operator's `make marketo-live` run does that.
"""

import importlib.util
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
ALLOWED = {"token", "lookup", "check_program", "check_channel"}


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
    assert "eval/marketo_live_readonly.py" in test_recipe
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
