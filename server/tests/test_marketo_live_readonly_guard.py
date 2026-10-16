"""The read-only guard of eval/marketo_live_readonly.py, offline (spec §13, PR 1 part 3).

No test here reaches the network: every request goes to httpx.MockTransport behind the script's
own allowlist hook. What a pass proves: the hook refuses every write route (and any route not on
its list) before the transport sees it, the reads the script makes pass, and the script exits 1
on missing input, a failed check, or a refusal, printing codes and names only. It does not prove
that a real instance answers these reads; the operator's `make marketo-live` run does that.
"""

import importlib.util
import os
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
    """Describe Lead's fields, as the real instance answered on 2026-10-15 (names and types)."""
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
    assert "someone" not in out and "99" not in out


async def test_a_missing_program_fails_with_its_code(capsys):
    code, out, _ = await run(capsys, fake=FakeMarketo(program_found=False))
    assert code == 1
    assert "program_not_found" in out


async def test_an_unknown_program_id_must_be_program_not_found(capsys):
    code, out, _ = await run(capsys, fake=FakeMarketo(unknown_found=True))
    assert code == 1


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
