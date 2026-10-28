"""Edges of the config and connection pause (spec MKT-4 amendment of 2026-10-28, BDFL M6) that
test_marketo_config_pause.py does not reach: a connection-wide error on the upsert and on the
membership (after the upsert checkpoint), a token 5xx (transient, not a pause), a per-record
1025 over the live client's JSON, the pause scoped to its connection, a Check that releases
only its own event, a lead edit during an event pause, and the health of a connection pause.
Nothing reaches Marketo: the stub, or the live client over `httpx.MockTransport`.
"""

import dataclasses
import uuid
from datetime import timedelta

import httpx
import pytest

from app.config import settings
from app.core import marketo_sync
from app.core.marketo import MarketoError
from app.database import SessionLocal
from app.worker import sweep_marketo_eligibility
from tests.marketo_contract import LOOKUP, MEMBERSHIP, TOKEN, UPSERT_BY_EMAIL
from tests.test_marketo_client import Ledger, build, ok, token
from tests.test_marketo_config_pause import (
    DENIED,
    STATUS_1025,
    _check,
    _db_now,
    _event_row,
    _first,
    _health,
    _refuse_membership,
    _tick,
)
from tests.test_marketo_config_pause import longest as longest  # noqa: PLC0414 — fixture
from tests.test_marketo_config_pause import stub as stub  # noqa: PLC0414 — fixture
from tests.test_marketo_sync import PROGRAM, _owner, _row, _sql, _state
from tests.test_marketo_worker import _assert_synced, _due, _queued, _run

# --- connection-wide errors on the later calls ------------------------------------------------- #


async def test_a_603_on_the_upsert_refunds_and_waits_without_failing_the_row(stub, longest):
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint)
    stub.fail_next("upsert_by_email", MarketoError("603"))
    run = await _run(stub)
    assert stub.calls == ["lookup", "upsert_by_email"]
    assert run.synced == 0
    row = await _row(lead_id)
    assert (row.state, row.attempts, row.retries, row.claim_token, row.last_error) == (
        "queued", 0, 1, None, DENIED,
    )
    assert (row.upsert_outcome, row.membership_outcome, row.phase) == (None, None, None)
    assert longest == [(0, 30)]
    # The wait passes: the row goes from the start, and syncs.
    await _due(lead_id)
    stub.calls.clear()
    assert await _tick(stub) == 1
    _assert_synced(await _row(lead_id))


async def test_a_603_on_the_membership_keeps_the_upsert_checkpoint_and_resumes_membership_only(
    stub, longest
):
    owner = await _owner()
    event_id, lead_id = await _queued(owner, stub.fingerprint)
    stub.fail_next("set_program_status", MarketoError("603"))
    await _run(stub)
    assert stub.calls == ["lookup", "upsert_by_email", "set_program_status"]
    row = await _row(lead_id)
    assert (row.state, row.attempts, row.retries, row.last_error) == ("queued", 0, 1, DENIED)
    # The upsert happened in Marketo: its checkpoint stays, so the person is not sent again.
    assert (row.phase, row.upsert_outcome, row.membership_outcome) == (
        "upserted", "created", None,
    )
    assert (await _event_row(event_id)).marketo_config_failed_at is None  # not an event pause
    await _due(lead_id)
    stub.calls.clear()
    await _run(stub)
    assert stub.calls == ["lookup", "set_program_status"]  # the upsert is never repeated
    _assert_synced(await _row(lead_id))


async def test_a_token_5xx_is_a_transient_retry_not_a_connection_pause(stub):
    """The token endpoint's 5xx is Marketo down, not refused credentials: the row is queued
    again with the transient backoff and `last_error` is the 5xx, so `_connection_paused` does
    not stop the next run."""
    ledger = Ledger()
    live, _ = build(ledger)
    try:
        owner = await _owner()
        _, lead_id = await _queued(owner, stub.fingerprint)
        ledger.expect(TOKEN, httpx.Response(503))
        await _run(live)
        row = await _row(lead_id)
        assert (row.state, row.attempts, row.retries) == ("queued", 0, 1)
        assert row.last_error == str(MarketoError("http_5xx"))
        assert row.last_error not in marketo_sync.CONNECTION_ERRORS
        async with SessionLocal() as db, db.begin():
            connection = await marketo_sync.register_connection(db)
        async with SessionLocal() as db:
            assert await marketo_sync._connection_paused(db, connection) is False
        ledger.verify()
    finally:
        await live.aclose()


async def test_a_connection_pause_blocks_only_its_own_connection(stub):
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint)
    stub.fail_next("lookup", MarketoError("603"))
    await _run(stub)
    assert (await _row(lead_id)).last_error == DENIED
    async with SessionLocal() as db, db.begin():
        connection = await marketo_sync.register_connection(db)
    other = dataclasses.replace(connection, id=uuid.uuid4())
    async with SessionLocal() as db:
        assert await marketo_sync._connection_paused(db, connection) is True
        assert await marketo_sync._connection_paused(db, other) is False
    # The wait over (next_attempt_at == now() is due, not paused): the pause lifts.
    await _due(lead_id)
    async with SessionLocal() as db:
        assert await marketo_sync._connection_paused(db, connection) is False


async def test_a_connection_pause_shows_as_retrying_and_goes_late_after_the_max_age(stub):
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint)
    stub.fail_next("lookup", MarketoError("http_status", "token"))
    await _run(stub)
    assert (await _row(lead_id)).last_error == marketo_sync.TOKEN_REFUSED
    stamp = await _db_now()
    h = await _health(stamp)
    assert h.healthy
    [event] = [e for e in h.events if e.retrying or e.paused or e.failed]
    assert (event.retrying, event.paused, event.failed) == (1, 0, 0)
    late = await _health(stamp + timedelta(minutes=settings.marketo_health_max_age_minutes + 1))
    assert not late.healthy and late.late == 1 and late.failed == 0


# --- event-level config ------------------------------------------------------------------------ #


async def test_a_per_record_1025_over_the_live_clients_json_pauses_the_event(stub):
    """The live client turns a membership record `skipped` with reason 1025 into a failed
    result with code "1025"; the worker pauses the event on it, as for the whole call."""
    ledger = Ledger()
    live, _ = build(ledger)
    try:
        owner = await _owner()
        event_id, lead_id = await _queued(owner, stub.fingerprint, "ada@example.com")
        ledger.expect(TOKEN, token())
        ledger.expect(LOOKUP, ok([]))
        ledger.expect(UPSERT_BY_EMAIL, ok([{"id": 501, "status": "created"}]))
        ledger.expect(
            MEMBERSHIP,
            ok([{"seq": 0, "leadId": 501, "status": "skipped", "reasons": [{"code": "1025"}]}]),
            program_id=PROGRAM,
        )
        await _run(live)
        ledger.verify()
        row = await _row(lead_id)
        assert (row.state, row.hold_reason, row.attempts, row.phase) == (
            "held", "marketo_config", 0, "upserted",
        )
        assert row.last_error == STATUS_1025 and row.membership_outcome is None
        assert (await _event_row(event_id)).marketo_config_failed_at is not None
    finally:
        await live.aclose()


async def test_a_lead_edit_during_an_event_pause_stays_held_and_makes_no_call(stub):
    owner = await _owner()
    event_id, lead_id = await _queued(owner, stub.fingerprint)
    _refuse_membership(stub)
    await _run(stub)
    assert await _state(lead_id) == ("held", "marketo_config")
    await _sql(
        "UPDATE lead SET first_name = 'Edited', updated_at = now() WHERE id = :id", id=lead_id
    )
    await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("held", "marketo_config")
    stub.calls.clear()
    await _tick(stub)
    assert stub.calls == []
    assert (await _event_row(event_id)).marketo_config_failed_at is not None


async def test_a_check_releases_only_its_own_events_config_failures(stub):
    owner = await _owner()
    checked_event, mine = await _queued(owner, stub.fingerprint, "mine@example.com")
    other_event, theirs = await _queued(owner, stub.fingerprint, "theirs@example.com")
    for lead_id in (mine, theirs):
        await _sql(
            "UPDATE marketo_sync SET state = 'failed', attempts = 5, claim_at = now(), "
            "last_error = :e, upsert_outcome = 'failed' WHERE lead_id = :id",
            e=str(MarketoError("program_not_found")), id=lead_id,
        )
    await _sql(
        "UPDATE event SET marketo_config_failed_at = now() WHERE id = :id", id=other_event
    )
    await _check(owner, checked_event, stub)
    assert (await _row(mine)).state == "queued"
    row = await _row(theirs)
    assert (row.state, row.attempts, row.upsert_outcome) == ("failed", 5, "failed")
    assert (await _event_row(other_event)).marketo_config_failed_at is not None


async def test_a_config_pause_on_one_event_does_not_stop_the_run_for_the_next(stub):
    """The run goes on after an event pause within the same tick (not only on a later one)."""
    owner = await _owner()
    _, bad = await _queued(owner, stub.fingerprint, "bad@example.com")
    _, good = await _queued(owner, stub.fingerprint, "good@example.com")
    await _first(bad)
    stub.fail_next("lookup", MarketoError("program_not_found"))
    run = await _run(stub)
    assert await _state(bad) == ("held", "marketo_config")
    _assert_synced(await _row(good))
    assert run.synced == 1


@pytest.mark.xfail(
    reason="PROPOSED CONTRACT (not agreed): a config error from a request sent before a later "
    "passing Check re-pauses the event; the guard is only marketo_config_generation, which a "
    "Check of the same program and status does not move",
    strict=False,
)
async def test_PROPOSED_CONTRACT_a_stale_config_error_does_not_undo_a_check_that_passed_during_the_call(  # noqa: E501
    stub,
):
    owner = await _owner()
    event_id, lead_id = await _queued(owner, stub.fingerprint)
    real = stub.set_program_status

    async def fixed_and_checked_during_the_call(program_id, status_name, lead_ids):
        stub.calls.append("set_program_status")
        # The admin fixes the status in Marketo and runs a passing Check while this request,
        # sent with the old Marketo state, is in flight.
        await _check(owner, event_id, stub)
        assert (await _event_row(event_id)).marketo_config_failed_at is None
        raise MarketoError("1025")

    stub.set_program_status = fixed_and_checked_during_the_call
    await _run(stub)
    stub.set_program_status = real
    assert (await _event_row(event_id)).marketo_config_failed_at is None
