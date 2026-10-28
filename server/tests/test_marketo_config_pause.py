"""Connection and event config errors pause instead of failing every lead (spec MKT-4
amendment, BDFL M6).

A connection-wide error (603, or the token endpoint refusing the credentials) stops the run:
every row it holds goes back with the attempt refunded, one more error in a row, and one
capped wait, and no run claims a row of the connection until that wait is over. A config error
(program or status not found, 1025) pauses the event: its rows hold `marketo_config`, not
`failed`, other events still sync, and the next passing Check releases them, with the rows a
config error failed before this change. A transient error ends the run too; the rows it did not
send go back as they were. Every run goes through the stub, or the live client over
`httpx.MockTransport`; nothing reaches Marketo.
"""

import logging
import pickle
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import func, select

from app import worker
from app.config import settings
from app.core import marketo, marketo_sync
from app.core.marketo import MarketoError, MembershipResult, StubMarketoClient
from app.database import SessionLocal
from app.deps import CurrentUser
from app.models import Event
from app.worker import sweep_marketo_backstop, sweep_marketo_eligibility
from tests.marketo_contract import LOOKUP, TOKEN
from tests.test_marketo_client import Ledger, build, token
from tests.test_marketo_sync import _event, _lead, _owner, _row, _sql, _state
from tests.test_marketo_worker import _assert_synced, _due, _queued, _run

DENIED = str(MarketoError("603"))
STATUS_1025 = "Marketo 1025: program status not found"
CALLS = ["lookup", "upsert_by_email", "set_program_status"]


@pytest.fixture
def stub(monkeypatch):
    monkeypatch.setattr(settings, "marketo_provider", "stub")
    monkeypatch.setattr(settings, "marketo_base_url", "https://mkto.example")
    monkeypatch.setattr(settings, "marketo_client_id", "scanme-tests")
    return StubMarketoClient()


@pytest.fixture
def longest(monkeypatch) -> list[tuple[float, float]]:
    """Every backoff draws its longest wait; returns the (low, high) of each draw."""
    draws: list[tuple[float, float]] = []

    def uniform(low, high):
        draws.append((low, high))
        return high

    monkeypatch.setattr(marketo_sync.random, "uniform", uniform)
    return draws


async def _tick(client) -> int:
    return await worker.marketo_tick({"marketo": client})


async def _db_now():
    async with SessionLocal() as db:
        return (await db.execute(select(func.now()))).scalar_one()


async def _event_row(event_id) -> Event:
    async with SessionLocal() as db:
        return await db.get(Event, event_id)


async def _first(*lead_ids) -> None:
    """These rows are the oldest due, so the run reaches their event first."""
    for lead_id in lead_ids:
        await _sql(
            "UPDATE marketo_sync SET next_attempt_at = now() - interval '1 minute' "
            "WHERE lead_id = :id",
            id=lead_id,
        )


def _refuse_membership(stub, code="1025", *, times=1):
    """The next `times` membership calls answer every record with `code`."""
    real, left = stub.set_program_status, [times]

    async def wrapped(program_id, status_name, lead_ids):
        if left[0] <= 0:
            return await real(program_id, status_name, lead_ids)
        left[0] -= 1
        stub.calls.append("set_program_status")
        return [MembershipResult(lead_id=i, status="failed", code=code) for i in lead_ids]

    stub.set_program_status = wrapped


def _owner_actor(owner) -> CurrentUser:
    return CurrentUser(id=owner, role="owner")


async def _check(owner, event_id, client) -> marketo_sync.CheckResult:
    return await marketo_sync.check_event(
        client, actor=_owner_actor(owner), request_id="t", event_id=event_id
    )


# --- the codes --------------------------------------------------------------------------------- #


def test_1025_is_a_config_error_and_every_config_code_pauses_the_event():
    error = MarketoError("1025")
    assert (error.kind, error.retryable, str(error)) == ("config", False, STATUS_1025)
    config = {code for code, (kind, _, _) in marketo._CODES.items() if kind == "config"}
    assert config == set(marketo_sync.CONFIG_CODES)
    assert marketo_sync.CONNECTION_ERRORS == (DENIED, marketo_sync.TOKEN_REFUSED)
    assert len(marketo_sync.TOKEN_REFUSED) <= 200  # last_error VARCHAR(200)


def test_a_pickled_error_keeps_the_operation_that_raised_it():
    copy = pickle.loads(pickle.dumps(MarketoError("http_status", "token")))
    assert (copy.code, copy.operation, copy.kind) == ("http_status", "token", "protocol")
    assert MarketoError("http_status").operation is None


# --- connection-wide: stop the run, refund, one capped wait ------------------------------------ #


async def test_a_603_on_the_first_call_fails_no_row_and_spends_no_attempt(
    stub, longest, caplog, monkeypatch
):
    # The session's alembic upgrade (fileConfig) disables existing loggers; caplog needs this.
    monkeypatch.setattr(marketo_sync.logger, "disabled", False)
    owner = await _owner()
    first_event, first = await _queued(owner, stub.fingerprint, "first@example.com")
    second = await _lead(first_event, owner, email="second@example.com")
    _, other = await _queued(owner, stub.fingerprint, "other@example.com")
    await sweep_marketo_eligibility({})
    await _first(first, second)
    await _sql("UPDATE marketo_sync SET retries = 3 WHERE lead_id = :id", id=first)
    stub.fail_next("lookup", MarketoError("603"))
    caplog.set_level(logging.WARNING, logger="app.core.marketo_sync")
    stamp = await _db_now()
    run = await _run(stub)
    assert stub.calls == ["lookup"]  # the other event's rows are not tried
    assert (run.claimed, run.synced) == (3, 0)
    # One wait for the whole run, from the most errors in a row among its rows (3: 240 s).
    assert longest == [(0, 240)]
    for lead_id, retries in ((first, 4), (second, 1), (other, 1)):
        row = await _row(lead_id)
        assert (row.state, row.attempts, row.retries, row.claim_token) == (
            "queued", 0, retries, None,
        ), lead_id
        assert row.last_error == DENIED and row.upsert_outcome is None
        wait = row.next_attempt_at - stamp
        assert timedelta(seconds=239) < wait < timedelta(seconds=250), wait
    assert "Marketo 603" in caplog.text and "@example.com" not in caplog.text


async def test_while_a_connection_waits_no_run_claims_and_a_success_ends_the_wait(
    stub, longest
):
    owner = await _owner()
    _, paused = await _queued(owner, stub.fingerprint, "paused@example.com")
    stub.fail_next("lookup", MarketoError("603"))
    await _tick(stub)
    assert (await _row(paused)).retries == 1
    # A lead that arrives during the wait is due at once, and still nothing is claimed.
    _, fresh = await _queued(owner, stub.fingerprint, "fresh@example.com")
    stub.calls.clear()
    for _ in range(3):
        assert await _tick(stub) == 0
    assert stub.calls == []
    row = await _row(fresh)
    assert (row.state, row.attempts, row.claim_at) == ("queued", 0, None)
    # The wait passes: one run, and both go.
    await _due(paused)
    assert await _tick(stub) == 2
    for lead_id in (paused, fresh):
        row = await _row(lead_id)
        _assert_synced(row)
        assert row.retries == 0
    # A later 603 starts from the first wait again (A -> B -> A).
    _, later = await _queued(owner, stub.fingerprint, "later@example.com")
    stub.fail_next("lookup", MarketoError("603"))
    await _tick(stub)
    assert longest[-1] == (0, 30)
    row = await _row(later)
    assert (row.state, row.attempts, row.retries, row.last_error) == ("queued", 0, 1, DENIED)


async def test_a_refused_token_pauses_like_a_603_and_a_rest_http_status_still_fails(stub):
    owner = await _owner()
    _, refused = await _queued(owner, stub.fingerprint, "refused@example.com")
    stub.fail_next("lookup", MarketoError("http_status", "token"))
    await _run(stub)
    row = await _row(refused)
    assert (row.state, row.attempts, row.retries) == ("queued", 0, 1)
    assert row.last_error == marketo_sync.TOKEN_REFUSED
    await _sql("UPDATE marketo_sync SET next_attempt_at = now(), retries = 0")
    stub.fail_next("lookup", MarketoError("http_status", "lookup"))
    await _run(stub)
    row = await _row(refused)
    assert (row.state, row.attempts) == ("failed", 1)
    assert row.last_error == str(MarketoError("http_status"))


async def test_the_live_client_tells_a_token_401_from_a_rest_401(stub):
    """Over MockTransport: a 401 from the token endpoint is the credentials (the run stops and
    the row waits); a 401 from the lookup itself fails the row as before."""
    ledger = Ledger()
    live, _ = build(ledger)
    try:
        ledger.expect(TOKEN, httpx.Response(401))
        with pytest.raises(MarketoError) as raised:
            await live.lookup(["a@one.example"])
        assert (raised.value.code, raised.value.operation) == ("http_status", "token")
        ledger.expect(TOKEN, token())
        ledger.expect(LOOKUP, httpx.Response(401))
        with pytest.raises(MarketoError) as raised:
            await live.lookup(["a@one.example"])
        assert (raised.value.code, raised.value.operation) == ("http_status", "lookup")

        owner = await _owner()
        _, lead_id = await _queued(owner, stub.fingerprint)
        live._token = None  # the next call asks for a token again
        ledger.expect(TOKEN, httpx.Response(403))
        await _run(live)
        row = await _row(lead_id)
        assert (row.state, row.attempts, row.last_error) == (
            "queued", 0, marketo_sync.TOKEN_REFUSED,
        )
        await _due(lead_id)
        ledger.expect(TOKEN, token())
        ledger.expect(LOOKUP, httpx.Response(401))
        await _run(live)
        row = await _row(lead_id)
        assert (row.state, row.last_error) == ("failed", str(MarketoError("http_status")))
        ledger.verify()
    finally:
        await live.aclose()


# --- a transient error ends the run ------------------------------------------------------------ #


async def test_a_transient_error_stops_the_run_and_the_rest_go_back_as_they_were(stub, longest):
    owner = await _owner()
    _, down = await _queued(owner, stub.fingerprint, "down@example.com")
    _, rest = await _queued(owner, stub.fingerprint, "rest@example.com")
    await _first(down)
    due = (await _row(rest)).next_attempt_at
    stub.fail_next("lookup", MarketoError("http_5xx"))
    await _run(stub)
    assert stub.calls == ["lookup"]
    row = await _row(down)
    assert (row.state, row.attempts, row.retries) == ("queued", 0, 1)
    row = await _row(rest)  # given back untouched: no error, no wait, no attempt
    assert (row.state, row.attempts, row.retries, row.last_error, row.claim_at) == (
        "queued", 0, 0, None, None,
    )
    assert row.next_attempt_at == due
    stub.calls.clear()
    await _run(stub)
    assert stub.calls == CALLS
    _assert_synced(await _row(rest))


# --- event-level config: hold the event's rows, other events go on ------------------------------ #


@pytest.mark.parametrize("answer", ["record", "call"])
async def test_a_1025_holds_that_events_rows_and_other_events_still_sync(stub, answer):
    owner = await _owner()
    bad_event, bad = await _queued(owner, stub.fingerprint, "bad@example.com")
    bad_too = await _lead(bad_event, owner, email="bad.too@example.com")
    good_event, good = await _queued(owner, stub.fingerprint, "good@example.com")
    await sweep_marketo_eligibility({})
    await _first(bad, bad_too)
    if answer == "record":
        _refuse_membership(stub)
    else:
        stub.fail_next("set_program_status", MarketoError("1025"))
    await _run(stub)
    for lead_id in (bad, bad_too):
        row = await _row(lead_id)
        assert (row.state, row.hold_reason, row.attempts, row.phase) == (
            "held", "marketo_config", 0, "upserted",
        )
        assert (row.membership_outcome, row.membership_code) == (None, None)
        assert row.last_error == STATUS_1025
    assert (await _event_row(bad_event)).marketo_config_failed_at is not None
    _assert_synced(await _row(good))
    assert (await _event_row(good_event)).marketo_config_failed_at is None
    # A new lead of the paused event is held as it is made, and makes no call.
    fresh = await _lead(bad_event, owner, email="fresh@example.com")
    stub.calls.clear()
    await _tick(stub)
    await sweep_marketo_backstop({})
    assert stub.calls == []
    for lead_id in (bad, bad_too, fresh):
        assert await _state(lead_id) == ("held", "marketo_config")


@pytest.mark.parametrize("code", ["program_not_found", "status_not_found"])
@pytest.mark.parametrize("operation", ["lookup", "upsert_by_email", "set_program_status"])
async def test_a_config_error_on_any_call_pauses_the_event(stub, code, operation):
    owner = await _owner()
    event_id, lead_id = await _queued(owner, stub.fingerprint)
    stub.fail_next(operation, MarketoError(code))
    await _run(stub)
    row = await _row(lead_id)
    assert (row.state, row.hold_reason, row.attempts, row.retries) == (
        "held", "marketo_config", 0, 0,
    )
    assert (row.upsert_outcome == "failed", row.membership_outcome) == (False, None)
    assert (await _event_row(event_id)).marketo_config_failed_at is not None


async def test_the_pause_survives_the_push_turned_off_and_on_without_a_check(stub):
    owner = await _owner()
    event_id, lead_id = await _queued(owner, stub.fingerprint)
    _refuse_membership(stub)
    await _run(stub)
    assert await _state(lead_id) == ("held", "marketo_config")
    await _sql("UPDATE event SET marketo_enabled = false WHERE id = :id", id=event_id)
    await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("held", "disabled")
    await _sql("UPDATE event SET marketo_enabled = true WHERE id = :id", id=event_id)
    await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("held", "marketo_config")
    stub.calls.clear()
    await _tick(stub)
    assert stub.calls == []


async def test_a_dry_run_event_waits_in_the_pause_too(stub):
    owner = await _owner()
    event_id = await _event(owner, stub.fingerprint, dry_run=True)
    lead_id = await _lead(event_id, owner)
    await _sql("UPDATE event SET marketo_config_failed_at = now() WHERE id = :id", id=event_id)
    await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("held", "marketo_config")
    await _check(owner, event_id, stub)
    await sweep_marketo_eligibility({})
    stub.calls.clear()
    await _run(stub)
    assert stub.calls == [] and (await _row(lead_id)).state == "dry_run"


async def test_per_lead_errors_still_fail_only_their_row(stub):
    owner = await _owner()
    event_id, lead_id = await _queued(owner, stub.fingerprint, "pat@skip-1007.example")
    fine = await _lead(event_id, owner, email="fine@example.com")
    await sweep_marketo_eligibility({})
    await _run(stub)
    row = await _row(lead_id)
    assert (row.state, row.upsert_code) == ("failed", 1007)
    _assert_synced(await _row(fine))
    assert (await _event_row(event_id)).marketo_config_failed_at is None


async def test_a_config_error_for_settings_changed_since_the_claim_pauses_nothing(stub):
    owner = await _owner()
    event_id, lead_id = await _queued(owner, stub.fingerprint)
    real = stub.set_program_status

    async def saved_during_the_call(program_id, status_name, lead_ids):
        await real(program_id, status_name, lead_ids)
        await _sql(
            "UPDATE event SET marketo_config_generation = marketo_config_generation + 1 "
            "WHERE id = :id",
            id=event_id,
        )
        raise MarketoError("1025")

    stub.set_program_status = saved_during_the_call
    await _run(stub)
    assert (await _event_row(event_id)).marketo_config_failed_at is None
    assert await _state(lead_id) == ("held", "marketo_config")
    await sweep_marketo_eligibility({})  # the gate is open: the row goes for the new settings
    assert await _state(lead_id) == ("queued", None)


# --- a passing Check releases the pause --------------------------------------------------------- #


async def test_a_passing_check_releases_held_rows_and_rows_a_config_error_failed(stub):
    owner = await _owner()
    event_id, held = await _queued(owner, stub.fingerprint, "held@example.com")
    legacy = {
        email: await _lead(event_id, owner, email=email)
        for email in ("program@example.com", "status@example.com", "record@example.com")
    }
    await sweep_marketo_eligibility({})
    failed = "state = 'failed', attempts = 5, retries = 0, claim_at = now(), "
    await _sql(
        f"UPDATE marketo_sync SET {failed} last_error = :e, upsert_outcome = 'failed' "
        "WHERE lead_id = :id",
        e=str(MarketoError("program_not_found")), id=legacy["program@example.com"],
    )
    # As the code before this change recorded a 1025: an unknown code, on the membership.
    await _sql(
        f"UPDATE marketo_sync SET {failed} last_error = 'Marketo 1025: unrecognized Marketo "
        "error', phase = 'upserted', upsert_outcome = 'created', membership_outcome = 'failed', "
        "membership_code = 1025 WHERE lead_id = :id",
        id=legacy["status@example.com"],
    )
    await _sql(
        f"UPDATE marketo_sync SET {failed} last_error = :e, upsert_outcome = 'failed', "
        "upsert_code = 1003 WHERE lead_id = :id",
        e=str(MarketoError("1003")), id=legacy["record@example.com"],
    )
    _refuse_membership(stub)
    await _run(stub)
    assert await _state(held) == ("held", "marketo_config")
    stub.fail_next("check", MarketoError("program_not_found"))
    with pytest.raises(MarketoError):
        await _check(owner, event_id, stub)
    assert (await _event_row(event_id)).marketo_config_failed_at is not None
    assert (await _row(legacy["program@example.com"])).state == "failed"

    stamp = await _db_now()
    await _check(owner, event_id, stub)
    assert (await _event_row(event_id)).marketo_config_failed_at is None
    for email in ("program@example.com", "status@example.com"):
        row = await _row(legacy[email])
        assert (row.state, row.attempts, row.claim_at, row.last_error) == (
            "queued", 0, None, None,
        ), email
        assert row.queued_at >= stamp and row.next_attempt_at >= stamp
        assert "failed" not in (row.upsert_outcome, row.membership_outcome)
    assert (await _row(legacy["record@example.com"])).state == "failed"  # a lead's own error
    await sweep_marketo_eligibility({})
    row = await _row(held)
    assert (row.state, row.hold_reason) == ("queued", None) and row.queued_at >= stamp
    assert await _tick(stub) == 3
    for lead_id in (held, legacy["program@example.com"], legacy["status@example.com"]):
        _assert_synced(await _row(lead_id))


@pytest.mark.parametrize("gate", ["paused", "disabled"])
async def test_a_check_releases_an_old_config_failure_that_a_hold_took_meanwhile(stub, gate):
    """A row a config error failed, then held by a gate (the hold keeps the failed outcome):
    after the Check and the gate lifting, it is queued, not failed again."""
    owner = await _owner()
    event_id, lead_id = await _queued(owner, stub.fingerprint)
    await _sql(
        "UPDATE marketo_sync SET state = 'failed', attempts = 5, claim_at = now(), "
        "last_error = :e, upsert_outcome = 'failed' WHERE lead_id = :id",
        e=str(MarketoError("status_not_found")), id=lead_id,
    )
    change = (
        "marketo_config_failed_at = now()" if gate == "paused" else "marketo_enabled = false"
    )
    await _sql(f"UPDATE event SET {change} WHERE id = :id", id=event_id)
    await sweep_marketo_eligibility({})
    held = "marketo_config" if gate == "paused" else "disabled"
    assert await _state(lead_id) == ("held", held)
    assert (await _row(lead_id)).upsert_outcome == "failed"
    await _check(owner, event_id, stub)
    row = await _row(lead_id)
    assert (row.state, row.hold_reason, row.upsert_outcome, row.attempts) == (
        "held", held, None, 0,
    )
    await _sql("UPDATE event SET marketo_enabled = true WHERE id = :id", id=event_id)
    await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("queued", None)
    await _run(stub)
    _assert_synced(await _row(lead_id))


# --- health ------------------------------------------------------------------------------------ #


async def _health(at):
    async with SessionLocal() as db:
        return await marketo_sync.health(db, at=at)


async def test_config_and_connection_changed_holds_count_as_paused_and_go_late(stub):
    assert marketo_sync.PAUSED_HOLDS == ("connection_changed", "marketo_config")
    owner = await _owner()
    _, held = await _queued(owner, stub.fingerprint, "held@example.com")
    _refuse_membership(stub)
    await _run(stub)
    _, moved = await _queued(owner, stub.fingerprint, "moved@example.com")
    await _sql(
        "UPDATE marketo_sync SET state = 'held', hold_reason = 'connection_changed' "
        "WHERE lead_id = :id",
        id=moved,
    )
    stamp = await _db_now()
    h = await _health(stamp)
    assert h.healthy and sum(e.paused for e in h.events) == 2
    late = await _health(stamp + timedelta(minutes=settings.marketo_health_max_age_minutes + 1))
    assert not late.healthy and late.late == 2
