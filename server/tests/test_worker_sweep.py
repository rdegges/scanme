"""The worker's periodic sweep: re-enqueue jobs whose enqueue was lost and jobs that failed
only because no AI provider was configured, without touching anything else."""

from sqlalchemy import text

from app.database import SessionLocal
from tests.helpers import auth, create_event, otp_login
from tests.test_extraction import _ingest_photo, _use_stub


class FakePool:
    """Records enqueues and mimics ARQ's dedup: a second enqueue with a job id that is still
    "in flight" returns None."""

    def __init__(self, in_flight: set[str] | None = None) -> None:
        self.calls: list[dict] = []
        self.in_flight = in_flight or set()

    async def enqueue_job(self, name: str, **kwargs):
        if kwargs.get("_job_id") in self.in_flight:
            return None
        self.calls.append({"name": name, **kwargs})
        return object()


async def _job_id(client, token, lead_id) -> str:
    poll = (await client.get(f"/v1/leads/{lead_id}/extraction", headers=auth(token))).json()
    return poll["job_id"]


async def _set(job_id: str, *, age_minutes: int | None = None, **cols) -> None:
    sets = [f"{k} = :{k}" for k in cols]
    if age_minutes is not None:
        sets.append("created_at = now() - make_interval(mins => :age)")
        cols["age"] = age_minutes
    async with SessionLocal() as s:
        await s.execute(
            text(f"UPDATE extraction_job SET {', '.join(sets)} WHERE id = :id"),
            {"id": job_id, **cols},
        )
        await s.commit()


async def _row(job_id: str) -> dict:
    async with SessionLocal() as s:
        r = await s.execute(
            text("SELECT state, attempts, error FROM extraction_job WHERE id = :id"), {"id": job_id}
        )
        state, attempts, error = r.one()
        return {"state": state, "attempts": attempts, "error": error}


async def _setup(client, monkeypatch, provider="stub"):
    _use_stub(monkeypatch, provider=provider)
    owner = await otp_login(client, "owner@example.com")
    token = owner["access_token"]
    event_id = (await create_event(client, token))["id"]
    lead_id, key = await _ingest_photo(client, token, event_id)
    return token, lead_id, key, await _job_id(client, token, lead_id)


async def test_stale_queued_job_is_re_enqueued(client, monkeypatch):
    from app.worker import sweep_stuck_jobs

    token, lead_id, key, job_id = await _setup(client, monkeypatch)
    await _set(job_id, age_minutes=10)
    pool = FakePool()
    assert await sweep_stuck_jobs({"redis": pool}) == 1
    assert pool.calls == [
        {
            "name": "extract_vision",
            "job_id": job_id,
            "lead_id": lead_id,
            "object_key": key,
            "_job_id": f"extract:{job_id}",
        }
    ]
    assert (await _row(job_id))["attempts"] == 0  # a lost enqueue spends no attempt


async def test_fresh_queued_job_is_left_alone(client, monkeypatch):
    from app.worker import sweep_stuck_jobs

    await _setup(client, monkeypatch)
    pool = FakePool()
    assert await sweep_stuck_jobs({"redis": pool}) == 0
    assert pool.calls == []


async def test_exhausted_attempts_are_not_retried(client, monkeypatch):
    from app.config import settings
    from app.worker import sweep_stuck_jobs

    _, _, _, job_id = await _setup(client, monkeypatch)
    await _set(job_id, age_minutes=10, attempts=settings.extraction_max_tries)
    pool = FakePool()
    assert await sweep_stuck_jobs({"redis": pool}) == 0


async def test_done_and_refused_jobs_are_untouched(client, monkeypatch):
    from app.worker import sweep_stuck_jobs

    token, lead_id, key, job_id = await _setup(client, monkeypatch)
    for state in ("done", "refused", "running"):
        await _set(job_id, state=state, age_minutes=10)
        assert await sweep_stuck_jobs({"redis": FakePool()}) == 0, state
    assert (await _row(job_id))["state"] == "running"


async def test_provider_unavailable_retries_once_a_provider_exists(client, monkeypatch):
    from app.worker import PROVIDER_UNAVAILABLE, sweep_stuck_jobs

    _, lead_id, key, job_id = await _setup(client, monkeypatch, provider="disabled")
    await _set(job_id, state="failed", error=PROVIDER_UNAVAILABLE, attempts=3)
    # Still no provider: leave it, the image is kept for later.
    assert await sweep_stuck_jobs({"redis": FakePool()}) == 0
    assert (await _row(job_id))["state"] == "failed"
    # A provider appears: re-enqueued with the wasted attempts forgiven.
    _use_stub(monkeypatch, provider="stub")
    pool = FakePool()
    assert await sweep_stuck_jobs({"redis": pool}) == 1
    assert pool.calls[0]["job_id"] == job_id
    row = await _row(job_id)
    assert row == {"state": "queued", "attempts": 0, "error": None}


async def test_real_failures_are_not_swept(client, monkeypatch):
    from app.worker import sweep_stuck_jobs

    _, _, _, job_id = await _setup(client, monkeypatch)
    await _set(job_id, state="failed", error="extraction_failed: boom")
    assert await sweep_stuck_jobs({"redis": FakePool()}) == 0


async def test_batch_limit_is_respected(client, monkeypatch):
    from app.config import settings
    from app.worker import sweep_stuck_jobs

    _use_stub(monkeypatch)
    monkeypatch.setattr(settings, "extraction_sweep_batch_size", 2)
    owner = await otp_login(client, "owner@example.com")
    token = owner["access_token"]
    event_id = (await create_event(client, token))["id"]
    for _ in range(3):
        lead_id, _ = await _ingest_photo(client, token, event_id)
        await _set(await _job_id(client, token, lead_id), age_minutes=10)
    pool = FakePool()
    assert await sweep_stuck_jobs({"redis": pool}) == 2
    assert await sweep_stuck_jobs({"redis": pool}) == 1  # the rest on the next run
    assert await sweep_stuck_jobs({"redis": pool}) == 0  # re-enqueued jobs are not swept again


async def test_stale_running_job_is_handed_back_to_the_queue(client, monkeypatch):
    from app.worker import sweep_stuck_jobs

    _, _, _, job_id = await _setup(client, monkeypatch)
    await _set(job_id, state="running", attempts=1)
    await _set(job_id, age_minutes=10)  # created long ago
    async with SessionLocal() as s:
        stmt = "UPDATE extraction_job SET started_at = now() - interval '10 minutes' WHERE id = :id"
        await s.execute(text(stmt), {"id": job_id})
        await s.commit()
    pool = FakePool()
    assert await sweep_stuck_jobs({"redis": pool}) == 1
    row = await _row(job_id)
    assert row["state"] == "running"  # the claim, not the sweep, takes it over
    assert pool.calls[0]["_job_id"] == f"extract:{job_id}"


async def test_stale_running_job_out_of_attempts_goes_to_review(client, monkeypatch):
    """The last attempt was cut off mid-flight (ARQ job_timeout or a killed worker), so
    nothing finalized it. The sweep must fail the job and route the lead to review, keeping
    the photo, instead of leaving it 'running' and the lead 'pending' forever (issue #97)."""
    from app.config import settings
    from app.worker import extract_vision, sweep_stuck_jobs

    token, lead_id, key, job_id = await _setup(client, monkeypatch)
    await _set(job_id, state="running", attempts=settings.extraction_max_tries)
    async with SessionLocal() as s:
        await s.execute(
            text("UPDATE extraction_job SET started_at = now() WHERE id = :id"), {"id": job_id}
        )
        await s.commit()
    # Still inside the stale threshold: the attempt may yet finish, so leave it alone.
    assert await sweep_stuck_jobs({"redis": FakePool()}) == 0
    assert (await _row(job_id))["state"] == "running"

    async with SessionLocal() as s:
        stmt = "UPDATE extraction_job SET started_at = now() - interval '10 minutes' WHERE id = :id"
        await s.execute(text(stmt), {"id": job_id})
        await s.commit()
    pool = FakePool()
    assert await sweep_stuck_jobs({"redis": pool}) == 0
    assert pool.calls == []  # no attempts left: never handed back to the queue
    row = await _row(job_id)
    assert row["state"] == "failed"
    assert row["attempts"] == settings.extraction_max_tries
    assert row["error"] == "attempt_cut_off"
    got = (await client.get(f"/v1/leads/{lead_id}", headers=auth(token))).json()
    assert got["extraction_state"] == "failed"
    assert got["needs_review"] is True
    async with SessionLocal() as s:
        kept = await s.execute(
            text("SELECT image_object_key FROM lead WHERE id = :id"), {"id": lead_id}
        )
        assert kept.scalar_one() == key  # the photo stays for the reviewer

    # A later sweep and a stray delivery both leave the finished job alone.
    assert await sweep_stuck_jobs({"redis": FakePool()}) == 0
    assert await extract_vision({}, job_id=job_id, lead_id=lead_id, object_key=key) == "failed"
    assert await _row(job_id) == row


async def test_fresh_running_job_is_left_alone(client, monkeypatch):
    from app.worker import sweep_stuck_jobs

    _, _, _, job_id = await _setup(client, monkeypatch)
    await _set(job_id, state="running")
    async with SessionLocal() as s:
        await s.execute(
            text("UPDATE extraction_job SET started_at = now() WHERE id = :id"), {"id": job_id}
        )
        await s.commit()
    assert await sweep_stuck_jobs({"redis": FakePool()}) == 0


async def test_in_flight_delivery_is_not_duplicated(client, monkeypatch):
    from app.worker import sweep_stuck_jobs

    _, _, _, job_id = await _setup(client, monkeypatch)
    await _set(job_id, age_minutes=10)
    pool = FakePool(in_flight={f"extract:{job_id}"})
    assert await sweep_stuck_jobs({"redis": pool}) == 0
    assert pool.calls == []


async def test_misconfigured_provider_does_not_stop_the_sweep(client, monkeypatch):
    from app.config import settings
    from app.worker import sweep_stuck_jobs

    _, _, _, job_id = await _setup(client, monkeypatch)
    await _set(job_id, age_minutes=10)
    monkeypatch.setattr(settings, "extraction_provider", "bogus")
    pool = FakePool()
    assert await sweep_stuck_jobs({"redis": pool}) == 1


async def test_swept_job_runs_end_to_end_and_respects_a_finished_review(client, monkeypatch):
    """A self-host captured a badge before its API key existed, a rep completed the lead by
    hand, then the key arrived: the sweep re-runs extraction, gaps are filled, and the rep's
    cleared review stays cleared."""
    from app.worker import PROVIDER_UNAVAILABLE, extract_vision, sweep_stuck_jobs
    from tests.test_extraction import _patch_storage

    token, lead_id, key, job_id = await _setup(client, monkeypatch, provider="disabled")
    _patch_storage(monkeypatch, b"\xff\xd8canned")
    state = await extract_vision({}, job_id=job_id, lead_id=lead_id, object_key=key)
    assert state == "needs_review"
    assert (await _row(job_id))["error"] == PROVIDER_UNAVAILABLE
    # The rep finishes the lead by hand and clears review.
    r = await client.patch(
        f"/v1/leads/{lead_id}",
        json={
            "email": "ada@example.com",
            "last_name": "Lovelace",
            "company": "Analytical",
            "needs_review": False,
        },
        headers=auth(token),
    )
    assert r.status_code == 200 and r.json()["needs_review"] is False
    # A key appears; the sweep hands the job back and the worker runs it.
    _use_stub(monkeypatch, provider="stub")
    pool = FakePool()
    assert await sweep_stuck_jobs({"redis": pool}) == 1
    call = pool.calls[0]
    state = await extract_vision(
        {}, job_id=call["job_id"], lead_id=call["lead_id"], object_key=call["object_key"]
    )
    assert state == "done"
    got = (await client.get(f"/v1/leads/{lead_id}", headers=auth(token))).json()
    assert got["needs_review"] is False
    assert got["extraction_state"] == "done"
    assert got["email"] == "ada@example.com"  # rep's value wins over the stub's
