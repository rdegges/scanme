"""The sweep's cut-off rule (issue #97): an extraction job left 'running' after its LAST
attempt was cancelled (ARQ job_timeout or a killed worker) must end failed with the lead in
review, and nothing else about the sweep may change. Hardening around the pinning test in
test_worker_sweep.py: boundaries, batching, mixed runs, the real claim path, and races."""

import asyncio
import logging

from sqlalchemy import text

from app.database import SessionLocal
from tests.helpers import auth, create_event, otp_login
from tests.test_extraction import _ingest_photo, _patch_storage, _use_stub
from tests.test_worker_sweep import FakePool, _job_id, _row, _set, _setup


async def _age_start(job_id: str, minutes: int) -> None:
    async with SessionLocal() as s:
        await s.execute(
            text(
                "UPDATE extraction_job SET started_at = now() - make_interval(mins => :m) "
                "WHERE id = :id"
            ),
            {"id": job_id, "m": minutes},
        )
        await s.commit()


async def _lead(lead_id: str) -> dict:
    async with SessionLocal() as s:
        r = await s.execute(
            text(
                "SELECT extraction_state, needs_review, image_object_key, updated_at "
                "FROM lead WHERE id = :id"
            ),
            {"id": lead_id},
        )
        return dict(r.mappings().one())


async def _stale_running(job_id: str, attempts: int, *, created_minutes: int = 10) -> None:
    await _set(job_id, state="running", attempts=attempts, age_minutes=created_minutes)
    await _age_start(job_id, 10)


async def test_one_attempt_short_of_the_limit_is_handed_back_not_failed(client, monkeypatch):
    """Boundary: attempts == max_tries - 1 still has a real attempt left."""
    from app.config import settings
    from app.worker import sweep_stuck_jobs

    _, lead_id, _, job_id = await _setup(client, monkeypatch)
    await _stale_running(job_id, settings.extraction_max_tries - 1)
    pool = FakePool()
    assert await sweep_stuck_jobs({"redis": pool}) == 1
    assert [c["job_id"] for c in pool.calls] == [job_id]
    assert (await _row(job_id))["state"] == "running"
    lead = await _lead(lead_id)
    assert lead["extraction_state"] == "pending"
    assert lead["needs_review"] is False


async def test_attempts_past_the_limit_are_cut_off_too(client, monkeypatch):
    """A stray delivery may re-claim a stale job without an attempts check, pushing attempts
    past max_tries; that job is just as finished."""
    from app.config import settings
    from app.worker import sweep_stuck_jobs

    _, lead_id, _, job_id = await _setup(client, monkeypatch)
    await _stale_running(job_id, settings.extraction_max_tries + 1)
    pool = FakePool()
    assert await sweep_stuck_jobs({"redis": pool}) == 0
    assert pool.calls == []
    assert (await _row(job_id))["state"] == "failed"
    assert (await _lead(lead_id))["extraction_state"] == "failed"


async def test_real_cancelled_attempts_converge_to_review(client, monkeypatch):
    """End to end through the real claim: every delivery is cancelled mid-extraction (what
    ARQ's job_timeout does), the sweep hands the job back while attempts remain, and after the
    last cut-off attempt it fails the job instead of leaving it 'running' forever."""
    from app import worker
    from app.config import settings

    token, lead_id, key, job_id = await _setup(client, monkeypatch)
    _patch_storage(monkeypatch, b"\xff\xd8canned")

    class Hangs:
        def extract(self, image_bytes):
            raise asyncio.CancelledError  # BaseException: no handler in extract_vision runs

    monkeypatch.setattr(worker, "get_extraction_provider", lambda: Hangs())
    handbacks = 0
    for attempt in range(1, settings.extraction_max_tries + 1):
        try:
            await worker.extract_vision({}, job_id=job_id, lead_id=lead_id, object_key=key)
        except asyncio.CancelledError:
            pass
        else:
            raise AssertionError("the cancelled attempt finished")
        assert await _row(job_id) == {"state": "running", "attempts": attempt, "error": None}
        await _age_start(job_id, 10)
        pool = FakePool()
        handbacks += await worker.sweep_stuck_jobs({"redis": pool})
        if attempt < settings.extraction_max_tries:
            assert [c["job_id"] for c in pool.calls] == [job_id], attempt
        else:
            assert pool.calls == []
    assert handbacks == settings.extraction_max_tries - 1
    assert await _row(job_id) == {
        "state": "failed",
        "attempts": settings.extraction_max_tries,
        "error": "attempt_cut_off",
    }
    got = (await client.get(f"/v1/leads/{lead_id}", headers=auth(token))).json()
    assert got["extraction_state"] == "failed"
    assert got["needs_review"] is True
    poll = (await client.get(f"/v1/leads/{lead_id}/extraction", headers=auth(token))).json()
    assert poll["job_id"] == job_id
    assert (await _lead(lead_id))["image_object_key"] == key
    # Settled: further sweeps find nothing to do.
    assert await worker.sweep_stuck_jobs({"redis": FakePool()}) == 0
    assert (await _row(job_id))["state"] == "failed"


async def test_cut_off_failures_respect_the_batch_limit_oldest_first(client, monkeypatch):
    from app.config import settings
    from app.worker import sweep_stuck_jobs

    _use_stub(monkeypatch)
    monkeypatch.setattr(settings, "extraction_sweep_batch_size", 2)
    token = (await otp_login(client, "owner@example.com"))["access_token"]
    event_id = (await create_event(client, token))["id"]
    jobs = []
    for age in (30, 20, 10):  # oldest first
        lead_id, _ = await _ingest_photo(client, token, event_id)
        job_id = await _job_id(client, token, lead_id)
        await _stale_running(job_id, settings.extraction_max_tries, created_minutes=age)
        jobs.append((job_id, lead_id))

    assert await sweep_stuck_jobs({"redis": FakePool()}) == 0
    states = [(await _row(j))["state"] for j, _ in jobs]
    assert states == ["failed", "failed", "running"]
    assert (await _lead(jobs[2][1]))["extraction_state"] == "pending"

    assert await sweep_stuck_jobs({"redis": FakePool()}) == 0
    assert [(await _row(j))["state"] for j, _ in jobs] == ["failed"] * 3
    for _, lead_id in jobs:
        lead = await _lead(lead_id)
        assert (lead["extraction_state"], lead["needs_review"]) == ("failed", True)


async def test_cut_off_and_lost_enqueue_are_handled_in_one_sweep(client, monkeypatch):
    """The new step must not swallow the existing cases in the same run."""
    from app.config import settings
    from app.worker import sweep_stuck_jobs

    _use_stub(monkeypatch)
    token = (await otp_login(client, "owner@example.com"))["access_token"]
    event_id = (await create_event(client, token))["id"]
    cut_lead, _ = await _ingest_photo(client, token, event_id)
    cut_job = await _job_id(client, token, cut_lead)
    lost_lead, _ = await _ingest_photo(client, token, event_id)
    lost_job = await _job_id(client, token, lost_lead)
    await _stale_running(cut_job, settings.extraction_max_tries)
    await _set(lost_job, age_minutes=10)

    pool = FakePool()
    assert await sweep_stuck_jobs({"redis": pool}) == 1
    assert [c["job_id"] for c in pool.calls] == [lost_job]
    assert (await _row(cut_job))["state"] == "failed"
    assert (await _row(lost_job))["state"] == "queued"
    assert (await _lead(lost_lead))["extraction_state"] == "pending"


async def test_cut_off_runs_whatever_the_provider_configuration(client, monkeypatch):
    """The cut-off step sits before provider resolution: a bogus or disabled provider must
    not leave the job stuck, and a 'failed' cut-off job is never mistaken for the
    provider-unavailable re-run case once a provider exists."""
    from app.config import settings
    from app.worker import sweep_stuck_jobs

    token = (await otp_login(client, "owner@example.com"))["access_token"]
    event_id = (await create_event(client, token))["id"]
    jobs = []
    for provider in ("bogus", "disabled"):
        _use_stub(monkeypatch, provider="stub")
        lead_id, _ = await _ingest_photo(client, token, event_id)
        job_id = await _job_id(client, token, lead_id)
        await _stale_running(job_id, settings.extraction_max_tries)
        monkeypatch.setattr(settings, "extraction_provider", provider)
        assert await sweep_stuck_jobs({"redis": FakePool()}) == 0, provider
        assert (await _row(job_id))["state"] == "failed", provider
        assert (await _lead(lead_id))["extraction_state"] == "failed", provider
        jobs.append(job_id)
    _use_stub(monkeypatch, provider="stub")
    pool = FakePool()
    assert await sweep_stuck_jobs({"redis": pool}) == 0
    assert pool.calls == []
    assert [(await _row(j))["state"] for j in jobs] == ["failed", "failed"]


async def test_cut_off_is_a_material_change_to_the_lead(client, monkeypatch):
    """Like every worker write-back, the sweep's verdict must move updated_at so a portal save
    prepared before it cannot silently overwrite the review flag."""
    from app.config import settings
    from app.worker import sweep_stuck_jobs

    _, lead_id, _, job_id = await _setup(client, monkeypatch)
    before = (await _lead(lead_id))["updated_at"]
    await _stale_running(job_id, settings.extraction_max_tries)
    assert await sweep_stuck_jobs({"redis": FakePool()}) == 0
    assert (await _lead(lead_id))["updated_at"] > before


async def test_cut_off_logs_a_warning_with_the_count(client, monkeypatch, caplog):
    """The warning is the operator's only signal that attempts are being cut off."""
    from app import worker
    from app.config import settings
    from app.worker import sweep_stuck_jobs

    # Tests that run Alembic mid-suite call logging.fileConfig, which disables every existing
    # logger (app.worker included) for the rest of the process; undo that for this test.
    monkeypatch.setattr(worker.logger, "disabled", False)
    _, _, _, job_id = await _setup(client, monkeypatch)
    await _stale_running(job_id, settings.extraction_max_tries)
    with caplog.at_level(logging.INFO, logger="app.worker"):
        await sweep_stuck_jobs({"redis": FakePool()})
    warnings = [r for r in caplog.records if r.name == "app.worker" and r.levelname == "WARNING"]
    assert len(warnings) == 1
    assert warnings[0].args == (1,)

    caplog.clear()
    with caplog.at_level(logging.INFO, logger="app.worker"):
        await sweep_stuck_jobs({"redis": FakePool()})
    assert not [r for r in caplog.records if r.levelname == "WARNING"]  # nothing new to report


async def test_a_racing_reclaim_wins_over_the_sweep(client, monkeypatch):
    """A stray delivery re-claims the stale job (holding the row lock, uncommitted) while the
    sweep runs. Postgres re-checks the sweep's WHERE after the lock is released: the job is
    freshly running again, so the sweep must skip it and leave the lead alone."""
    from app.config import settings
    from app.worker import sweep_stuck_jobs

    _, lead_id, _, job_id = await _setup(client, monkeypatch)
    max_tries = settings.extraction_max_tries
    await _stale_running(job_id, max_tries)
    async with SessionLocal() as claim:
        # The same conditional UPDATE extract_vision's claim issues for a stale running job.
        claimed = await claim.execute(
            text(
                "UPDATE extraction_job SET state = 'running', started_at = now(), "
                "attempts = attempts + 1 WHERE id = :id AND state = 'running' "
                "AND started_at < now() - make_interval(secs => :stale) RETURNING attempts"
            ),
            {"id": job_id, "stale": settings.extraction_stale_running_seconds},
        )
        assert claimed.scalar_one() == max_tries + 1
        sweep = asyncio.create_task(sweep_stuck_jobs({"redis": FakePool()}))
        await asyncio.sleep(0.5)  # let the sweep reach the claimed row before the commit
        await claim.commit()
    assert await asyncio.wait_for(sweep, timeout=10) == 0
    assert await _row(job_id) == {"state": "running", "attempts": max_tries + 1, "error": None}
    lead = await _lead(lead_id)
    assert (lead["extraction_state"], lead["needs_review"]) == ("pending", False)
