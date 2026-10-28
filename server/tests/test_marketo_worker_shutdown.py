"""A cancelled sync run (arq cancels the job on SIGTERM and at the cron's timeout).

Rows the run has not sent go back queued with the attempt refunded. A row in the request that
was in flight, or already upserted, stays claimed for the stale-reclaim path, which resumes it.
"""

import asyncio

import pytest

from app import worker
from app.config import settings
from app.core import marketo_sync
from app.core.marketo import StubMarketoClient, connection_fingerprint
from app.models import MarketoPerson
from tests.test_marketo_sync import _count, _event, _owner, _row, _sql
from tests.test_marketo_worker import _assert_synced, _Gate, _queued, _run


@pytest.fixture
def stub(monkeypatch):
    monkeypatch.setattr(settings, "marketo_provider", "stub")
    monkeypatch.setattr(settings, "marketo_base_url", "https://mkto.example")
    monkeypatch.setattr(settings, "marketo_client_id", "scanme-tests")
    client = StubMarketoClient()
    assert client.fingerprint == connection_fingerprint(settings)
    return client


async def _cancel(task: asyncio.Task) -> None:
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


def _queued_refunded(row) -> None:
    assert (row.state, row.claim_token, row.claim_at, row.attempts) == ("queued", None, None, 0)


def _claimed(row) -> None:
    assert row.state == "running" and row.claim_token is not None and row.attempts == 1


async def _make_stale(*lead_ids) -> None:
    for lead_id in lead_ids:
        await _sql(
            "UPDATE marketo_sync SET started_at = now() - interval '1 day' WHERE lead_id = :id",
            id=lead_id,
        )
    await _sql("UPDATE marketo_person SET lease_expires_at = now() - interval '1 second'")


async def test_a_cancelled_upsert_stays_claimed_and_the_unreached_event_goes_back(stub):
    owner = await _owner()
    _, first = await _queued(owner, stub.fingerprint)
    _, second = await _queued(owner, stub.fingerprint, email="kim.reyes@example.com")
    gate = _Gate(stub, "upsert_by_email")
    task = asyncio.create_task(_run(stub))
    await gate.wait_entered()
    await _cancel(task)
    rows = {lead_id: await _row(lead_id) for lead_id in (first, second)}
    (sent,) = [lead_id for lead_id, row in rows.items() if row.state == "running"]
    (unreached,) = {first, second} - {sent}
    _claimed(rows[sent])  # Marketo may have this upsert: only the stale reclaim resumes it
    _queued_refunded(rows[unreached])

    # The other row goes on the next run; the one in flight waits for its claim to go stale.
    gate.release.set()
    stub.calls.clear()
    assert (await _run(stub)).synced == 1
    _assert_synced(await _row(unreached))
    _claimed(await _row(sent))
    await _make_stale(sent)
    assert (await _run(stub)).synced == 1
    _assert_synced(await _row(sent))


async def test_rows_looked_up_but_not_yet_upserted_go_back_with_their_lease(stub, monkeypatch):
    """Cancelled between the lookup and the upsert: nothing was written in Marketo, so the row
    goes back with the attempt refunded, and its creation lease is given back too."""
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint)
    entered, renews = asyncio.Event(), []
    real = marketo_sync._Run._renew

    async def renew(self, pushes):
        renews.append(1)
        if len(renews) == 2:  # the upsert's: the lookup has answered
            entered.set()
            await asyncio.Event().wait()
        return await real(self, pushes)

    monkeypatch.setattr(marketo_sync._Run, "_renew", renew)
    task = asyncio.create_task(_run(stub))
    await asyncio.wait_for(entered.wait(), timeout=20)
    await _cancel(task)
    assert stub.calls == ["lookup"]
    _queued_refunded(await _row(lead_id))
    assert await _count(MarketoPerson) == 0  # never bound, so the released lease's person goes

    monkeypatch.setattr(marketo_sync._Run, "_renew", real)
    assert (await _run(stub)).synced == 1
    _assert_synced(await _row(lead_id))


async def test_an_upserted_row_cancelled_at_membership_resumes_membership_only(stub):
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint)
    gate = _Gate(stub, "set_program_status")
    task = asyncio.create_task(_run(stub))
    await gate.wait_entered()
    await _cancel(task)
    row = await _row(lead_id)
    _claimed(row)
    assert (row.phase, row.upsert_outcome) == ("upserted", "created")

    gate.release.set()
    stub.calls.clear()
    assert (await _run(stub)).claimed == 0  # not stale yet: nobody takes it over
    await _make_stale(lead_id)
    assert (await _run(stub)).synced == 1
    assert "upsert_by_email" not in stub.calls and stub.calls[-1] == "set_program_status"
    _assert_synced(await _row(lead_id))


async def test_a_cancelled_dry_run_gives_every_unfinished_row_back(stub, monkeypatch):
    """A dry run sends nothing to Marketo, so every row it had not finished goes back."""
    owner = await _owner()
    event_id = await _event(owner, stub.fingerprint, dry_run=True)
    _, first = await _queued(owner, stub.fingerprint, event_id=event_id)
    _, second = await _queued(
        owner, stub.fingerprint, email="kim.reyes@example.com", event_id=event_id
    )
    entered, real = asyncio.Event(), marketo_sync.run_dry

    async def run_dry(db, claim, connection):
        entered.set()
        await asyncio.Event().wait()
        return await real(db, claim, connection)

    monkeypatch.setattr(marketo_sync, "run_dry", run_dry)
    task = asyncio.create_task(_run(stub))
    await asyncio.wait_for(entered.wait(), timeout=20)
    await _cancel(task)
    assert stub.calls == []
    _queued_refunded(await _row(first))
    _queued_refunded(await _row(second))


async def test_the_cron_timeout_cancels_the_run_and_gives_the_unsent_rows_back(stub):
    """The arq job timeout is a cancellation of the cron function: the same give-back."""
    owner = await _owner()
    _, first = await _queued(owner, stub.fingerprint)
    _, second = await _queued(owner, stub.fingerprint, email="kim.reyes@example.com")
    gate = _Gate(stub, "lookup")
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(worker.sync_marketo_leads({"marketo": stub}), timeout=2)
    assert gate.used
    rows = [await _row(first), await _row(second)]
    assert sorted(row.state for row in rows) == ["queued", "running"]
    for row in rows:
        if row.state == "queued":
            _queued_refunded(row)
        else:
            _claimed(row)  # its lookup was in flight
    gate.release.set()
