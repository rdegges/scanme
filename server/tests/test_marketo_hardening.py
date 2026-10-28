"""The Marketo seam under pressure (spec MKT-1, PR 1 part 1).

`test_marketo_stub.py` and `test_guardrails_worker.py` cover the designed behavior. This file
covers the edges: settings normalization, error serialization (arq pickles a failed job's
exception), request sizing against the transport httpx actually sends, stub state after
failures and duplicates, the redaction filter's fail-closed branches, the worker's client
lifecycle, and the API's real start order (uvicorn configures logging before importing the app).
"""

import json
import logging
import os
import pickle
import subprocess
import sys
import time
import traceback
from pathlib import Path

import httpx
import pytest

from app.config import Settings, settings
from app.core.marketo import (
    MAX_BATCH_BYTES,
    MAX_BATCH_RECORDS,
    MarketoError,
    MembershipResult,
    RedactingFilter,
    StubMarketoClient,
    UpsertResult,
    _encoded_size,
    chunk_records,
    connection_fingerprint,
    redact,
)

ROOT = Path(__file__).resolve().parents[1]
ADOBE_REQUEST_LIMIT = 1024 * 1024  # Adobe's documented 1 MB request body limit


# --- settings -------------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("raw", "provider"), [("  STUB ", "stub"), ("Live", "live"), ("DISABLED", "disabled")]
)
def test_the_provider_is_normalized(raw, provider):
    assert Settings(_env_file=None, marketo_provider=raw).marketo_provider == provider


def test_the_documented_defaults(monkeypatch):
    for name in ("MARKETO_MAX_TRIES", "MARKETO_LEASE_SECONDS", "MARKETO_PROVIDER"):
        monkeypatch.delenv(name, raising=False)
    s = Settings(_env_file=None)
    assert (s.marketo_provider, s.marketo_max_tries, s.marketo_lease_seconds) == (
        "disabled",
        5,
        120,
    )


@pytest.mark.parametrize("field", ["marketo_max_tries", "marketo_lease_seconds"])
@pytest.mark.parametrize("value", [-1, -120])
def test_negative_bounds_are_rejected(field, value):
    with pytest.raises(ValueError, match=field.upper()):
        Settings(_env_file=None, **{field: value})


def test_a_bound_of_one_is_allowed():
    assert Settings(_env_file=None, marketo_max_tries=1).marketo_max_tries == 1


def test_a_lease_must_leave_time_for_the_check_and_the_call():
    """The worker sends only while its lease outlives the call (30 s) after the last check, so
    the lease must be at least two calls long; a shorter one could send every row back
    forever without a word."""
    from app.core.marketo_sync import CALL_TIMEOUT_SECONDS

    assert 2 * CALL_TIMEOUT_SECONDS == 60
    with pytest.raises(ValueError, match="MARKETO_LEASE_SECONDS must be at least 60"):
        Settings(_env_file=None, marketo_lease_seconds=59)
    assert Settings(_env_file=None, marketo_lease_seconds=60).marketo_lease_seconds == 60


# --- fingerprints ---------------------------------------------------------------------------- #


def _fp(provider: str = "live", base: str = "https://123-abc-456.mktorest.com", client="id"):
    return connection_fingerprint(
        Settings(
            _env_file=None,
            marketo_provider=provider,
            marketo_base_url=base,
            marketo_client_id=client,
        )
    )


@pytest.mark.parametrize(
    ("base", "client"),
    [
        ("HTTPS://123-ABC-456.MKTOREST.COM", "id"),
        ("  https://123-abc-456.mktorest.com/  ", "id"),
        ("https://123-abc-456.mktorest.com", "  id\t"),
    ],
)
def test_cosmetic_setting_changes_keep_the_fingerprint(base, client):
    """A re-typed setting must not orphan every binding recorded against the connection."""
    assert _fp(base=base, client=client) == _fp()


def test_the_separator_keeps_base_and_client_apart():
    """Without a separator, ("…com1", "23") and ("…com", "123") would hash the same input."""
    assert _fp(base="https://h.example/a", client="bc") != _fp(
        base="https://h.example/ab", client="c"
    )


def test_a_stub_instance_never_carries_the_live_fingerprint(monkeypatch):
    monkeypatch.delenv("RENDER", raising=False)
    monkeypatch.setattr(settings, "marketo_base_url", "https://123-abc-456.mktorest.com")
    monkeypatch.setattr(settings, "marketo_client_id", "id")
    assert StubMarketoClient().fingerprint == _fp("stub")
    assert StubMarketoClient().fingerprint != _fp("live")


# --- errors ---------------------------------------------------------------------------------- #


@pytest.mark.parametrize("code", ["", "-1", "1234567", "60 6", "606\n", True, "None"])
def test_codes_that_are_not_codes_become_unknown(code):
    err = MarketoError(code)
    assert (err.code, err.kind, err.retryable) == ("unknown", "unknown", False)
    assert str(err) == "Marketo unknown: unrecognized Marketo error"


@pytest.mark.parametrize("code", ["606", "1004", "http_5xx", "1099"])
def test_an_error_survives_pickling(code):
    """arq stores a failed job's exception with pickle, and copy.copy uses the same protocol.
    The copy must say what the original said. Observed: pickling rebuilds the error from
    `args` (the message, not the code), so the copy's message becomes "Marketo unknown" while
    its restored `code` attribute still says 606: the two disagree."""
    err = MarketoError(code)
    back = pickle.loads(pickle.dumps(err))
    assert (back.code, back.kind, back.retryable, str(back)) == (
        err.code,
        err.kind,
        err.retryable,
        str(err),
    )


def test_raising_from_none_prints_no_cause():
    try:
        try:
            raise RuntimeError('body {"notes": "PRIVATE-NOTE-VALUE"}')
        except RuntimeError:
            raise MarketoError("606") from None
    except MarketoError as err:
        text = "".join(traceback.format_exception(err))
    assert "PRIVATE-NOTE-VALUE" not in text


# --- request sizing -------------------------------------------------------------------------- #


def test_a_record_at_the_size_limit_fits_alone_and_one_byte_more_does_not():
    filler = MAX_BATCH_BYTES - 2 - _encoded_size({"email": "a@a.example", "notes": ""})
    exact = {"email": "a@a.example", "notes": "x" * filler}
    assert _encoded_size(exact) + 2 == MAX_BATCH_BYTES
    assert chunk_records([exact]) == [[exact]]
    with pytest.raises(ValueError, match="limit"):
        chunk_records([{**exact, "notes": exact["notes"] + "x"}])


def test_four_byte_characters_are_counted_in_bytes():
    emoji = "\U0001f600" * 60_000  # 240,000 bytes in UTF-8, 60,000 characters
    records = [{"email": f"p{i}@a.example", "notes": emoji} for i in range(8)]
    chunks = chunk_records(records)
    assert [len(c) for c in chunks] == [3, 3, 2]


def test_a_full_chunk_fits_the_request_httpx_sends():
    """The sizing must match the bytes httpx puts on the wire, envelope included. httpx 0.28
    encodes JSON compactly and without ASCII escapes; an encoder that escaped "é" as \\u00e9
    would triple these records and push a "full" chunk past Adobe's 1 MB limit."""
    records = [{"email": f"p{i}@a.example", "notes": "é" * 5_000} for i in range(400)]
    chunks = chunk_records(records)
    assert len(chunks) > 1
    for chunk in chunks:
        body = {"action": "createOrUpdate", "lookupField": "email", "input": chunk}
        request = httpx.Request(
            "POST", "https://123-abc-456.mktorest.com/rest/v1/leads.json", json=body
        )
        assert len(request.content) <= ADOBE_REQUEST_LIMIT
    # The first chunk is close to full, so the check above is not passing on slack.
    first = json.dumps(chunks[0], separators=(",", ":"), ensure_ascii=False).encode()
    assert len(first) > MAX_BATCH_BYTES - 11_000


def test_the_record_cap_and_byte_cap_interact():
    """300 small records then a big one: the record cap closes the first chunk, and the big
    record starts the next."""
    small = [{"email": f"p{i}@a.example"} for i in range(MAX_BATCH_RECORDS)]
    big = {"email": "big@a.example", "notes": "x" * (MAX_BATCH_BYTES // 2)}
    chunks = chunk_records([*small, big, big])
    assert [len(c) for c in chunks] == [300, 1, 1]


# --- the stub -------------------------------------------------------------------------------- #


@pytest.fixture
def stub(monkeypatch):
    monkeypatch.delenv("RENDER", raising=False)
    return StubMarketoClient()


async def test_one_email_twice_in_a_batch_is_one_person(stub):
    results = await stub.upsert_by_email(
        [{"email": "dup@a.example", "firstName": "A"}, {"email": "DUP@a.example ", "lastName": "B"}]
    )
    assert results == [
        UpsertResult(status="created", lead_id=1),
        UpsertResult(status="updated", lead_id=1),
    ]
    assert len(stub.people) == 1
    assert stub.people[1]["firstName"] == "A" and stub.people[1]["lastName"] == "B"
    assert stub.people[1]["email"] == "dup@a.example"


async def test_a_scripted_failure_writes_nothing(stub):
    stub.fail_next("upsert_by_email", MarketoError("615"))
    with pytest.raises(MarketoError, match="615"):
        await stub.upsert_by_email([{"email": "a@a.example"}])
    assert stub.people == {}
    assert stub.calls == ["upsert_by_email"]
    assert await stub.upsert_by_email([{"email": "a@a.example"}]) == [
        UpsertResult(status="created", lead_id=1)
    ]


async def test_an_update_to_a_trigger_domain_fails_and_keeps_the_person(stub):
    person = stub.add_person("ada@one.example")
    assert await stub.update_by_id([{"id": person.id, "email": "ada@skip-1003.example"}]) == [
        UpsertResult(status="failed", code="1003")
    ]
    assert stub.people[person.id]["email"] == "ada@one.example"


async def test_lookup_matches_case_and_whitespace_insensitively(stub):
    person = stub.add_person(" Ada@One.Example ")
    assert [p.id for p in await stub.lookup(["ADA@one.example\n"])] == [person.id]


async def test_program_status_moves_and_programs_are_independent(stub):
    pid = stub.add_person("a@a.example").id
    assert await stub.set_program_status(1, "Registered", [pid]) == [
        MembershipResult(lead_id=pid, status="applied")
    ]
    assert await stub.set_program_status(1, "Attended", [pid]) == [
        MembershipResult(lead_id=pid, status="applied")
    ]
    assert await stub.set_program_status(2, "Attended", [pid]) == [
        MembershipResult(lead_id=pid, status="applied")
    ]
    assert stub.memberships == {(1, pid): "Attended", (2, pid): "Attended"}


@pytest.mark.parametrize(
    ("operation", "args"),
    [
        ("lookup", (["a@a.example"],)),
        ("upsert_by_email", ([{"email": "a@a.example"}],)),
        ("update_by_id", ([{"id": 1}],)),
        ("set_program_status", (1, "Attended", [1])),
        ("check", (1, "Attended")),
    ],
)
async def test_a_closed_stub_refuses_every_operation_without_spending_a_call(stub, operation, args):
    await stub.aclose()
    with pytest.raises(RuntimeError, match="closed"):
        await getattr(stub, operation)(*args)
    assert stub.calls == []


async def test_an_oversized_update_is_refused_before_it_is_counted(stub):
    with pytest.raises(ValueError, match="300"):
        await stub.update_by_id([{"id": i} for i in range(MAX_BATCH_RECORDS + 1)])
    assert stub.calls == []


# --- redaction filter ------------------------------------------------------------------------ #


def _record(name: str, msg, *args, **extra) -> logging.LogRecord:
    record = logging.LogRecord(name, logging.WARNING, __file__, 1, msg, args or None, None)
    for key, value in extra.items():
        setattr(record, key, value)
    return record


def test_a_record_that_cannot_be_formatted_is_withheld_not_raised():
    record = _record("httpx", "sent %s to %s", "ada@one.example")  # one arg for two slots
    assert RedactingFilter().filter(record) is True
    text = logging.Formatter().format(record)
    assert "withheld" in text and "ada" not in text


def test_preformatted_exception_text_is_redacted():
    """An earlier handler may already have cached exc_text; the filter must redact that too."""
    record = _record("arq.worker", "job failed", exc_text="RuntimeError: ada@one.example")
    RedactingFilter().filter(record)
    assert "ada" not in logging.Formatter().format(record)


def test_stack_info_is_redacted():
    record = _record(
        "app.core.marketo", "here", stack_info="File x, in f\n  lookup(ada@one.example)"
    )
    RedactingFilter().filter(record)
    assert "ada" not in logging.Formatter().format(record)


def test_filtering_twice_is_stable_and_keeps_literal_percent_signs():
    """Two handlers (root and arq's) can each run the filter on one record."""
    record = _record("httpx", "100%% of %s", "ada@one.example")
    RedactingFilter().filter(record)
    RedactingFilter().filter(record)
    assert logging.Formatter().format(record) == "100% of [redacted]"


def test_mapping_args_are_redacted():
    record = logging.LogRecord(
        "httpcore.http11",
        logging.WARNING,
        __file__,
        1,
        "to %(who)s",
        ({"who": "ada@one.example"},),
        None,
    )
    RedactingFilter().filter(record)
    assert logging.Formatter().format(record) == "to [redacted]"


def test_redaction_is_not_quadratic_in_a_long_token():
    """The filter runs synchronously inside the worker's event loop, on every arq job-failure
    traceback (extraction jobs too, not only Marketo). A 20,000-character token with no "@"
    (a base64url blob, a hex dump) must not stall it. Observed: the email pattern retries
    from every start position, so 20,000 characters take about 1.5 s and 40,000 about 6 s;
    linear work takes about a millisecond."""
    blob = "eyJ" + "A" * 20_000
    start = time.perf_counter()
    assert redact(blob) == blob
    assert time.perf_counter() - start < 0.25


def test_out_of_scope_records_keep_lazy_arguments():
    record = _record("app.worker", "lead %s", "ada@one.example")
    RedactingFilter().filter(record)
    assert record.msg == "lead %s" and record.args == ("ada@one.example",)


# --- worker client lifecycle ----------------------------------------------------------------- #


async def test_the_worker_holds_one_stub_and_closes_it(monkeypatch):
    from app.worker import MarketoWorkerSettings

    monkeypatch.delenv("RENDER", raising=False)
    monkeypatch.setattr(settings, "marketo_provider", "stub")
    ctx: dict = {}
    await MarketoWorkerSettings.on_startup(ctx)
    client = ctx["marketo"]
    assert isinstance(client, StubMarketoClient)
    await MarketoWorkerSettings.on_shutdown(ctx)
    assert "marketo" not in ctx
    with pytest.raises(RuntimeError, match="closed"):
        await client.lookup(["a@a.example"])


async def test_shutdown_after_a_refused_startup_does_not_raise(monkeypatch):
    """arq's Worker.run calls close() (and so on_shutdown) even when on_startup raised."""
    from app.worker import MarketoWorkerSettings

    monkeypatch.setenv("RENDER", "true")
    monkeypatch.setattr(settings, "marketo_provider", "stub")
    ctx: dict = {}
    with pytest.raises(RuntimeError, match="MARKETO_PROVIDER=stub"):
        await MarketoWorkerSettings.on_startup(ctx)
    assert "marketo" not in ctx
    await MarketoWorkerSettings.on_shutdown(ctx)


async def test_the_arq_handler_is_filtered_before_the_refusal(monkeypatch):
    """The refusal itself is logged by arq; its handler must already redact."""
    from app.worker import MarketoWorkerSettings

    handler = logging.StreamHandler()
    arq_logger = logging.getLogger("arq")
    arq_logger.addHandler(handler)
    monkeypatch.setenv("RENDER", "true")
    monkeypatch.setattr(settings, "marketo_provider", "live")
    try:
        with pytest.raises(RuntimeError, match="MARKETO_PROVIDER=live needs"):
            await MarketoWorkerSettings.on_startup({})
        assert any(isinstance(f, RedactingFilter) for f in handler.filters)
    finally:
        arq_logger.removeHandler(handler)


# --- the API's real start order -------------------------------------------------------------- #

# `python -m app.serve` (render.yaml) calls uvicorn.run: uvicorn's Config applies its logging
# dictConfig, then imports app.main. The redaction must survive that order.
_UVICORN_PROBE = r"""
import logging
import uvicorn

config = uvicorn.Config("app.main:app")
config.load()
logging.getLogger("httpx").warning("HTTP Request: GET %s",
    "https://h.example/rest/v1/leads.json?access_token=SENTINEL-T&filterValues=s%40sentinel.example")
logging.getLogger("app.core.marketo").warning("lookup for sentinel.two@sentinel-mail.example")
logging.getLogger("scanme.email").warning("[console-email] OTP for owner@example.com -> 428913")
"""


def test_redaction_survives_uvicorns_logging_setup():
    result = subprocess.run(
        [sys.executable, "-c", _UVICORN_PROBE],
        cwd=ROOT,
        env=os.environ.copy(),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    out = result.stderr
    assert "HTTP Request: GET" in out and "lookup for" in out
    assert "sentinel" not in out.lower(), out
    assert "OTP for owner@example.com -> 428913" in out
