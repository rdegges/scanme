"""The Marketo seam (spec MKT-1): types, error table, batching, the stub, and log redaction.

No test here reaches Marketo. The live client's transport tests are in test_marketo_client.py.
"""

import dataclasses
import json
import logging
import os
import subprocess
import sys
import traceback
from pathlib import Path

import pytest

from app.config import Settings, settings
from app.core.marketo import (
    MAX_BATCH_BYTES,
    MAX_BATCH_RECORDS,
    MarketoClient,
    MarketoError,
    MarketoPerson,
    MembershipResult,
    RedactingFilter,
    StubMarketoClient,
    UpsertResult,
    chunk_records,
    connection_fingerprint,
    get_marketo_client,
    install_log_redaction,
    redact,
)

ROOT = Path(__file__).resolve().parents[1]


# --- provider selection ---------------------------------------------------------------------- #


def test_disabled_gives_no_client(monkeypatch):
    monkeypatch.setattr(settings, "marketo_provider", "disabled")
    assert get_marketo_client() is None


def test_stub_gives_the_stub(monkeypatch):
    monkeypatch.setattr(settings, "marketo_provider", "stub")
    client = get_marketo_client()
    assert isinstance(client, StubMarketoClient)
    assert isinstance(client, MarketoClient)
    assert client.name == "stub"


def test_live_without_credentials_refuses(monkeypatch):
    monkeypatch.setattr(settings, "marketo_provider", "live")
    with pytest.raises(ValueError, match="MARKETO_BASE_URL"):
        get_marketo_client()


@pytest.mark.parametrize(
    ("environment", "render"),
    [("production", False), ("staging", False), ("development", True), ("test", True)],
)
def test_the_stub_itself_refuses_a_hosted_environment(monkeypatch, environment, render):
    """The boot checks refuse MARKETO_PROVIDER=stub; this is the backstop for any code path that
    builds the stub directly."""
    monkeypatch.setattr(settings, "environment", environment)
    if render:
        monkeypatch.setenv("RENDER", "true")
    else:
        monkeypatch.delenv("RENDER", raising=False)
    with pytest.raises(RuntimeError, match="tests and local development"):
        StubMarketoClient()


def test_the_stub_builds_in_development(monkeypatch):
    monkeypatch.setattr(settings, "environment", "development")
    monkeypatch.delenv("RENDER", raising=False)
    assert StubMarketoClient().name == "stub"


# --- fingerprints ---------------------------------------------------------------------------- #


def _fp(provider: str, base: str = "https://123-ABC-456.mktorest.com", client: str = "id"):
    return connection_fingerprint(
        Settings(
            _env_file=None,
            marketo_provider=provider,
            marketo_base_url=base,
            marketo_client_id=client,
        )
    )


def test_the_stub_has_its_own_fingerprint_namespace():
    """A person bound through the stub can never be read as bound on a real instance."""
    assert _fp("stub") != _fp("live")
    assert len(_fp("stub")) == 64 and len(_fp("live")) == 64
    assert _fp("disabled") is None


def test_fingerprints_are_stable_and_follow_the_connection():
    assert _fp("live") == _fp("live")
    assert _fp("live") == _fp("live", base="https://123-ABC-456.mktorest.com/")
    assert _fp("live") != _fp("live", client="other")
    assert _fp("live") != _fp("live", base="https://999-XYZ-000.mktorest.com")


def test_a_stub_instance_carries_the_stub_namespace(monkeypatch):
    monkeypatch.setattr(settings, "marketo_provider", "stub")
    assert StubMarketoClient().fingerprint == connection_fingerprint(settings)
    monkeypatch.setattr(settings, "marketo_provider", "disabled")
    assert StubMarketoClient().fingerprint is not None  # still the stub's, never None or live


# --- types and errors ------------------------------------------------------------------------ #


@pytest.mark.parametrize(
    "value",
    [
        MarketoPerson(id=1, email="a@b.example"),
        UpsertResult(status="created", lead_id=1),
        MembershipResult(lead_id=1, status="applied"),
    ],
)
def test_results_are_frozen(value):
    field = dataclasses.fields(value)[0].name
    with pytest.raises(dataclasses.FrozenInstanceError):
        setattr(value, field, None)


@pytest.mark.parametrize(
    ("code", "kind", "retryable"),
    [
        ("601", "token", True),
        ("602", "token", True),
        ("606", "rate_limit", True),
        ("607", "quota", True),
        ("615", "concurrency", True),
        ("1001", "record", False),
        ("1004", "record", False),
        ("1007", "record", False),
        ("http_5xx", "transient", True),
        ("connection", "transient", True),
        ("timeout", "transient", True),
    ],
)
def test_the_code_table(code, kind, retryable):
    err = MarketoError(code)
    assert (err.code, err.kind, err.retryable) == (code, kind, retryable)
    assert str(err).startswith(f"Marketo {code}: ")


def test_an_unknown_code_is_recorded_and_not_retried():
    err = MarketoError(1099)
    assert (err.code, err.kind, err.retryable) == ("1099", "unknown", False)


def test_a_code_that_is_not_a_code_is_not_recorded():
    """Only a code reaches the message; free text in the code slot is dropped."""
    err = MarketoError("ada@sentinel.example said no")
    assert err.code == "unknown"
    assert "ada" not in str(err)


def test_a_wrapped_error_does_not_print_its_cause():
    try:
        try:
            raise RuntimeError("ada@sentinel.example access_token=SENTINEL")
        except RuntimeError:
            raise MarketoError("606")  # noqa: B904 — the point: even without `from None`
    except MarketoError as exc:
        text = "".join(traceback.format_exception(exc))
    assert "Marketo 606" in text
    assert "sentinel" not in text.lower()


# --- batching -------------------------------------------------------------------------------- #


def _size(chunk) -> int:
    return len(json.dumps(chunk, separators=(",", ":"), ensure_ascii=False).encode())


def test_chunks_hold_at_most_300_records_in_order():
    records = [{"email": f"p{i}@a.example"} for i in range(301)]
    chunks = chunk_records(records)
    assert [len(c) for c in chunks] == [300, 1]
    assert [r for c in chunks for r in c] == records
    assert MAX_BATCH_RECORDS == 300


def test_chunks_stay_under_900_kb_encoded():
    assert MAX_BATCH_BYTES == 900 * 1024
    big = "é" * 100_000  # two bytes each in UTF-8: the limit is on bytes, not characters
    records = [{"email": f"p{i}@a.example", "notes": big} for i in range(10)]
    chunks = chunk_records(records)
    assert len(chunks) > 1
    assert all(_size(c) <= MAX_BATCH_BYTES for c in chunks)
    assert [r for c in chunks for r in c] == records


def test_chunking_edges():
    assert chunk_records([]) == []
    assert chunk_records([{"email": "a@a.example"}]) == [[{"email": "a@a.example"}]]
    with pytest.raises(ValueError, match="limit") as raised:
        chunk_records([{"email": "huge@a.example", "notes": "x" * MAX_BATCH_BYTES}])
    assert "huge" not in str(raised.value)


# --- the stub -------------------------------------------------------------------------------- #


@pytest.fixture
def stub(monkeypatch):
    monkeypatch.delenv("RENDER", raising=False)
    return StubMarketoClient()


async def test_default_success_end_to_end(stub):
    assert await stub.lookup(["ada@one.example"]) == []
    (created,) = await stub.upsert_by_email([{"email": "Ada@One.example", "firstName": "Ada"}])
    assert created.status == "created" and created.lead_id is not None
    (found,) = await stub.lookup(["ada@one.example"])
    assert found == MarketoPerson(id=created.lead_id, email="ada@one.example")

    (again,) = await stub.upsert_by_email([{"email": "ada@one.example", "lastName": "L"}])
    assert again == UpsertResult(status="updated", lead_id=created.lead_id)
    (moved,) = await stub.update_by_id([{"id": created.lead_id, "email": "ada@two.example"}])
    assert moved == UpsertResult(status="updated", lead_id=created.lead_id)
    assert await stub.lookup(["ada@one.example"]) == []
    assert [p.id for p in await stub.lookup(["ada@two.example"])] == [created.lead_id]

    await stub.check(1001, "Attended")
    first = await stub.set_program_status(1001, "Attended", [created.lead_id])
    second = await stub.set_program_status(1001, "Attended", [created.lead_id])
    assert first == [MembershipResult(lead_id=created.lead_id, status="applied")]
    assert second == [
        MembershipResult(lead_id=created.lead_id, status="already_at_or_past", code="1037")
    ]
    assert stub.calls == [
        "lookup",
        "upsert_by_email",
        "lookup",
        "upsert_by_email",
        "update_by_id",
        "lookup",
        "lookup",
        "check",
        "set_program_status",
        "set_program_status",
    ]


async def test_ids_are_deterministic():
    a, b = StubMarketoClient(), StubMarketoClient()
    records = [{"email": "one@a.example"}, {"email": "two@a.example"}]
    assert await a.upsert_by_email(records) == await b.upsert_by_email(records)


async def test_unknown_ids_and_members_fail_with_1004(stub):
    assert await stub.update_by_id([{"id": 999, "email": "x@a.example"}]) == [
        UpsertResult(status="failed", code="1004")
    ]
    assert await stub.set_program_status(1001, "Attended", [999]) == [
        MembershipResult(lead_id=999, status="failed", code="1004")
    ]


async def test_trigger_domains_live_only_under_example(stub):
    results = await stub.upsert_by_email(
        [
            {"email": "a@skip-1006.example"},
            {"email": "b@skip-1006.example.com"},  # a real-looking domain is never a trigger
            {"email": "c@unsubscribed.example"},
            {"email": "d@suspended.example"},
        ]
    )
    assert results[0] == UpsertResult(status="failed", code="1006")
    assert [r.status for r in results[1:]] == ["created"] * 3
    people = {
        p.email: p
        for p in await stub.lookup(
            ["b@skip-1006.example.com", "c@unsubscribed.example", "d@suspended.example"]
        )
    }
    assert not people["b@skip-1006.example.com"].unsubscribed
    assert people["c@unsubscribed.example"].unsubscribed
    assert people["d@suspended.example"].marketing_suspended


async def test_ambiguity_is_visible_to_lookup_and_refused_by_upsert(stub):
    one = stub.add_person("twin@a.example")
    two = stub.add_person("twin@a.example")
    assert [p.id for p in await stub.lookup(["twin@a.example"])] == [one.id, two.id]
    assert await stub.upsert_by_email([{"email": "twin@a.example"}]) == [
        UpsertResult(status="failed", code="1007")
    ]


async def test_the_fault_queue_is_per_operation_and_drains(stub):
    """A -> B -> A: success, scripted failure, success again."""
    await stub.check(1, "Attended")
    stub.fail_next("check", MarketoError("606"))
    stub.fail_next("check", MarketoError("http_5xx"))
    await stub.lookup(["x@a.example"])  # another operation does not consume check's faults
    with pytest.raises(MarketoError) as first:
        await stub.check(1, "Attended")
    with pytest.raises(MarketoError) as second:
        await stub.check(1, "Attended")
    assert (first.value.code, second.value.code) == ("606", "http_5xx")
    await stub.check(1, "Attended")
    assert stub.calls.count("check") == 4  # a failed call is still a call


def test_the_fault_queue_rejects_unknown_operations(stub):
    with pytest.raises(ValueError, match="operation"):
        stub.fail_next("delete", MarketoError("606"))


@pytest.mark.parametrize("operation", ["delete", "unsubscribe"])
async def test_calls_scanme_never_makes_raise(stub, operation):
    with pytest.raises(RuntimeError, match="never"):
        await getattr(stub, operation)([1])
    assert stub.calls == [operation]  # recorded even if a caller swallows the error


async def test_oversized_requests_are_refused(stub):
    many = [f"p{i}@a.example" for i in range(MAX_BATCH_RECORDS + 1)]
    with pytest.raises(ValueError, match="300"):
        await stub.lookup(many)
    with pytest.raises(ValueError, match="300"):
        await stub.upsert_by_email([{"email": e} for e in many])
    with pytest.raises(ValueError, match="300"):
        await stub.set_program_status(1, "Attended", list(range(MAX_BATCH_RECORDS + 1)))


async def test_a_closed_stub_refuses_calls(stub):
    await stub.aclose()
    with pytest.raises(RuntimeError, match="closed"):
        await stub.lookup(["x@a.example"])


# --- redaction ------------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("text", "kept"),
    [
        ("POST https://h.example/identity/oauth/token?client_secret=S3CR3T&x=1", "x=1"),
        ("GET /rest/v1/leads.json?access_token=T0K3N", "/rest/v1/leads.json"),
        ('{"access_token": "T0K3N", "expires_in": 3599}', "expires_in"),
        ("b'filterType=email&filterValues=ada%40one.example%2Cbo%40two.example'", "filterType"),
        ("Authorization: Bearer T0K3N", "Authorization"),
        ("lookup for ada.lovelace+tag@one.example failed", "lookup for"),
        ("person bo%40two.example", "person"),
    ],
)
def test_redact(text, kept):
    out = redact(text)
    for secret in ("S3CR3T", "T0K3N", "ada", "bo%40", "two.example", "one.example"):
        assert secret not in out
    assert kept in out


def _record(name: str, msg: str, *args, exc_info=None) -> logging.LogRecord:
    return logging.LogRecord(name, logging.WARNING, __file__, 1, msg, args, exc_info)


@pytest.mark.parametrize(
    "name", ["httpx", "httpcore", "httpcore.http11", "app.core.marketo", "app.core.marketo_sync"]
)
def test_the_filter_covers_its_loggers(name):
    record = _record(name, "sent %s", "ada@one.example")
    assert RedactingFilter().filter(record) is True  # redacts, never drops
    assert "ada" not in logging.Formatter().format(record)


@pytest.mark.parametrize("name", ["scanme.email", "app.worker", "httpxx", "app.core.marketing"])
def test_the_filter_leaves_other_loggers_alone(name):
    """`make otp` reads the console sign-in code and its email from the API log."""
    record = _record(name, "[console-email] OTP for %s -> %s", "owner@example.com", "428913")
    RedactingFilter().filter(record)
    assert "owner@example.com" in logging.Formatter().format(record)


def test_the_filter_redacts_tracebacks():
    try:
        raise RuntimeError("upstream echoed ada@one.example access_token=T0K3N")
    except RuntimeError:
        record = _record("app.core.marketo", "call failed", exc_info=sys.exc_info())
    RedactingFilter().filter(record)
    text = logging.Formatter().format(record)
    assert "Traceback" in text and "RuntimeError" in text
    assert "ada" not in text and "T0K3N" not in text


def test_installing_twice_adds_one_filter():
    logger = logging.getLogger("tests.marketo.install")
    handler = logging.StreamHandler()
    logger.addHandler(handler)
    try:
        install_log_redaction(logger)
        install_log_redaction(logger)
        assert sum(isinstance(f, RedactingFilter) for f in handler.filters) == 1
        assert logging.getLogger("httpx").level == logging.WARNING
        assert logging.getLogger("httpcore").level == logging.WARNING
    finally:
        logger.removeHandler(handler)


# The probe runs the process's real logging setup in a fresh interpreter, then logs sentinels
# the way httpx, httpcore, scanme's Marketo code, and arq's job runner would. In "control" mode
# the installer is replaced with a no-op before the app is imported, so the same lines show
# what would have leaked.
_PROBE = r"""
import asyncio, logging, sys

mode, process = sys.argv[1], sys.argv[2]
import app.core.marketo as marketo

if mode == "control":
    marketo.install_log_redaction = lambda *loggers: None
if process == "api":
    import app.main  # noqa: F401
else:
    import logging.config

    from arq.logs import default_log_config

    from app.worker import MarketoWorkerSettings, WorkerSettings

    # The arq CLI imports the settings class, then configures its own logger, then starts.
    logging.config.dictConfig(default_log_config(False))
    cls = MarketoWorkerSettings if process == "marketo-worker" else WorkerSettings
    asyncio.run(cls.on_startup({}))

URL = ("https://123-ABC-456.mktorest.com/rest/v1/leads.json?access_token=SENTINEL-TOKEN-1"
       "&filterValues=sentinel.one%40sentinel-mail.example")
logging.getLogger("httpx").info("HTTP Request: GET %s", "https://h.example/?x=SENTINEL-INFO-3")
logging.getLogger("httpx").warning("HTTP Request: POST %s", URL)
logging.getLogger("httpcore.http11").warning(
    "send_request_body %s", "client_id=c&client_secret=SENTINEL-SECRET-2")
logging.getLogger("app.core.marketo").warning("lookup for sentinel.four@sentinel-mail.example")
logging.getLogger("app.core.marketo_sync").warning("to %s", "sentinel.five@sentinel-mail.example")
try:
    raise RuntimeError("echo sentinel.six@sentinel-mail.example access_token=SENTINEL-TOKEN-6")
except RuntimeError:
    logging.getLogger("app.core.marketo").error("call failed", exc_info=True)
if process != "api":
    try:
        raise RuntimeError("echo sentinel.eight@sentinel-mail.example client_secret=SENTINEL-8")
    except RuntimeError as exc:
        # arq.worker's own job-failure line, verbatim: message + str(exc) + traceback.
        logging.getLogger("arq.worker").exception(
            "%6.2fs ! %s failed, %s: %s", 0.01, "probe:sync()", type(exc).__name__, exc)
try:
    try:
        raise RuntimeError("echo sentinel.seven@sentinel-mail.example client_secret=SENTINEL-7")
    except RuntimeError:
        raise marketo.MarketoError("606")
except marketo.MarketoError as exc:
    logging.getLogger("arq.worker" if process != "api" else "app.core.marketo").exception(
        "%6.2fs ! %s failed, %s: %s", 0.02, "probe:wrapped()", type(exc).__name__, exc)
logging.getLogger("scanme.email").info("[console-email] OTP for owner@example.com -> 428913")
"""

LEAKS_WITHOUT_FILTER = [
    "SENTINEL-TOKEN-1",
    "sentinel.one",
    "SENTINEL-SECRET-2",
    "SENTINEL-INFO-3",
    "sentinel.four",
    "sentinel.five",
    "sentinel.six",
    "SENTINEL-TOKEN-6",
]
WORKER_ONLY = ["sentinel.eight", "SENTINEL-8"]


def _probe(mode: str, process: str) -> str:
    result = subprocess.run(
        [sys.executable, "-c", _PROBE, mode, process],
        cwd=ROOT,
        env=os.environ.copy(),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    return result.stderr


@pytest.mark.parametrize("process", ["api", "worker", "marketo-worker"])
def test_no_sentinel_reaches_the_log(process):
    out = _probe("redacted", process)
    for line in ("HTTP Request: POST", "send_request_body", "call failed", "probe:wrapped()"):
        assert line in out  # the lines were written; only their secrets are gone
    assert "Traceback" in out and "Marketo 606" in out
    if process != "api":
        assert "probe:sync() failed" in out
    assert "sentinel" not in out.lower(), out
    # No global email redaction: `make otp` still finds its line.
    assert "OTP for owner@example.com -> 428913" in out


@pytest.mark.parametrize("process", ["api", "worker", "marketo-worker"])
def test_the_probe_leaks_without_the_filter(process):
    """Positive control: the same run with the installer stubbed out shows every sentinel the
    filter removes. The wrapped MarketoError's cause stays hidden either way: wrapping, not the
    filter, is what keeps a Marketo failure's chain out of arq's traceback."""
    out = _probe("control", process)
    expected = LEAKS_WITHOUT_FILTER + (WORKER_ONLY if process != "api" else [])
    assert [s for s in expected if s not in out] == []
    assert "sentinel.seven" not in out and "SENTINEL-7" not in out
    assert "Marketo 606" in out
