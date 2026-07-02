"""M1 extraction pipeline: ingest a photo lead -> ExtractionJob -> worker -> write-back -> poll.

Runs the worker (`extract_vision`) directly with the deterministic StubExtractionProvider, so
the full pipeline is exercised with no Claude tokens, no Redis, and no MinIO (storage is
monkeypatched). The "image" bytes double as a JSON script the stub interprets, letting each
test drive a specific outcome (good / incomplete / refused).
"""

import json
import uuid

from pytest import approx

from tests.helpers import auth, create_event, otp_login


async def _setup(client):
    owner = await otp_login(client, "owner@snyk.io")  # first user -> owner
    token = owner["access_token"]
    return token, (await create_event(client, token))["id"]


def _photo_body(**over):
    body = {
        "client_uuid": str(uuid.uuid4()),
        "captured_at": "2026-05-04T10:15:00-07:00",
        "source_type": "photo",
    }
    body.update(over)
    return body


def _use_stub(monkeypatch, *, provider="stub", retain=False, threshold=0.7):
    from app.config import settings

    monkeypatch.setattr(settings, "extraction_provider", provider)
    monkeypatch.setattr(settings, "retain_capture_image", retain)
    monkeypatch.setattr(settings, "extraction_confidence_threshold", threshold)


def _patch_storage(monkeypatch, image: bytes):
    """Return the image bytes for any key; record deleted keys."""
    from app.core import storage

    deleted: list[str] = []
    monkeypatch.setattr(storage, "get_object", lambda key: image)
    monkeypatch.setattr(storage, "delete_object", lambda key: deleted.append(key))
    return deleted


async def _ingest_photo(client, token, event_id, **over):
    # Keys are minted server-side namespaced by user ('<user_id>/<uuid>.jpg'); ingest rejects
    # a key not owned by the caller (B1), so build one under this user's id.
    me = (await client.get("/v1/me", headers=auth(token))).json()
    key = f"{me['id']}/{uuid.uuid4()}.jpg"
    body = _photo_body(image_object_key=key, **over)
    r = await client.post(
        f"/v1/events/{event_id}/leads",
        json=body,
        headers={**auth(token), "Idempotency-Key": body["client_uuid"]},
    )
    assert r.status_code == 201, r.text
    assert r.json()["extraction_state"] == "pending"
    return r.json()["id"], key


async def _run_worker(client, token, lead_id, key):
    """Drive the job to a terminal state exactly as ARQ would — re-invoking on each Retry with
    an incrementing job_try until the worker stops deferring (B2)."""
    from arq import Retry

    from app.worker import extract_vision

    poll = (await client.get(f"/v1/leads/{lead_id}/extraction", headers=auth(token))).json()
    assert poll["job_state"] == "queued"
    job_try = 1
    while True:
        try:
            await extract_vision(
                {"job_try": job_try}, job_id=poll["job_id"], lead_id=lead_id, object_key=key
            )
            break
        except Retry:
            job_try += 1
    return (await client.get(f"/v1/leads/{lead_id}/extraction", headers=auth(token))).json()


async def test_extraction_fills_lead_and_marks_done(client, monkeypatch):
    _use_stub(monkeypatch)
    # Non-JSON bytes -> the stub returns its canned business card.
    deleted = _patch_storage(monkeypatch, b"\xff\xd8not-json-canned-card")
    token, event_id = await _setup(client)
    lead_id, key = await _ingest_photo(client, token, event_id)

    poll = await _run_worker(client, token, lead_id, key)
    assert poll["extraction_state"] == "done"
    assert poll["needs_review"] is False
    assert poll["job_state"] == "done"
    assert poll["overall_confidence"] == approx(0.95)

    lead = (await client.get(f"/v1/leads/{lead_id}", headers=auth(token))).json()
    assert lead["company"] == "Analytical Engines"
    assert lead["email"] == "ada@analyticalengines.example"
    assert lead["scorable"] is True
    assert deleted == [key]  # capture image purged after extraction (PII default)


async def test_incomplete_extraction_routes_needs_review(client, monkeypatch):
    _use_stub(monkeypatch)
    image = json.dumps(
        {"fields": {"first_name": "Bob", "last_name": "Stone"}, "overall_confidence": 0.9}
    ).encode()
    deleted = _patch_storage(monkeypatch, image)
    token, event_id = await _setup(client)
    lead_id, key = await _ingest_photo(client, token, event_id)

    poll = await _run_worker(client, token, lead_id, key)
    assert poll["extraction_state"] == "needs_review"  # missing email + company
    assert poll["needs_review"] is True
    assert poll["job_state"] == "done"
    assert deleted == [key]


async def test_refusal_routes_needs_review(client, monkeypatch):
    _use_stub(monkeypatch)
    deleted = _patch_storage(monkeypatch, json.dumps({"refused": True}).encode())
    token, event_id = await _setup(client)
    lead_id, key = await _ingest_photo(client, token, event_id)

    poll = await _run_worker(client, token, lead_id, key)
    assert poll["extraction_state"] == "needs_review"
    assert poll["job_state"] == "refused"
    assert deleted == [key]


async def test_rep_edits_win_over_extraction(client, monkeypatch):
    _use_stub(monkeypatch)
    image = json.dumps(
        {
            "fields": {
                "email": "ada@ex.com",
                "last_name": "Lovelace",
                "company": "AI Extracted Co",
            },
            "overall_confidence": 0.95,
        }
    ).encode()
    _patch_storage(monkeypatch, image)
    token, event_id = await _setup(client)
    # Rep already typed a company before the photo extraction lands.
    lead_id, key = await _ingest_photo(client, token, event_id, company="Rep Typed Co")

    poll = await _run_worker(client, token, lead_id, key)
    assert poll["extraction_state"] == "done"

    lead = (await client.get(f"/v1/leads/{lead_id}", headers=auth(token))).json()
    assert lead["company"] == "Rep Typed Co"  # rep edit preserved, not clobbered
    assert lead["email"] == "ada@ex.com"  # empty field filled by extraction


async def test_double_delivery_does_not_reprocess(client, monkeypatch):
    # A redelivered job must not be processed twice (atomic queued/failed -> running claim).
    _use_stub(monkeypatch)
    deleted = _patch_storage(monkeypatch, b"\xff\xd8canned")
    token, event_id = await _setup(client)
    lead_id, key = await _ingest_photo(client, token, event_id)

    from app.worker import extract_vision

    poll = (await client.get(f"/v1/leads/{lead_id}/extraction", headers=auth(token))).json()
    job_id = poll["job_id"]
    args = dict(job_id=job_id, lead_id=lead_id, object_key=key)
    s1 = await extract_vision({}, **args)
    s2 = await extract_vision({}, **args)
    assert s1 == "done"
    assert s2 == "done"  # second delivery sees the terminal state and skips
    assert deleted == [key]  # image purged exactly once


async def test_transient_failure_retries_then_succeeds(client, monkeypatch):
    # B2(a): a transient blip (image fetch fails once) must RETRY via ARQ and then succeed —
    # not finalize to 'failed' on the first attempt.
    from app.core import storage

    _use_stub(monkeypatch)
    calls = {"n": 0}
    deleted: list[str] = []

    def flaky_get(key, *, max_bytes=None):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("s3 blip")
        return b"\xff\xd8canned"

    monkeypatch.setattr(storage, "get_object", flaky_get)
    monkeypatch.setattr(storage, "delete_object", lambda key: deleted.append(key))

    token, event_id = await _setup(client)
    lead_id, key = await _ingest_photo(client, token, event_id)

    poll = await _run_worker(client, token, lead_id, key)
    assert calls["n"] == 2  # failed once, retried, succeeded
    assert poll["extraction_state"] == "done"
    assert poll["job_state"] == "done"
    assert deleted == [key]


async def test_stale_running_job_is_reclaimed(client, monkeypatch):
    # B2(b): a job stranded in 'running' (worker killed mid-flight) past the stale timeout must
    # be re-claimable so the lead isn't stuck 'pending' forever.
    from sqlalchemy import text

    from app.database import SessionLocal
    from app.worker import extract_vision

    _use_stub(monkeypatch)
    deleted = _patch_storage(monkeypatch, b"\xff\xd8canned")
    token, event_id = await _setup(client)
    lead_id, key = await _ingest_photo(client, token, event_id)
    poll = (await client.get(f"/v1/leads/{lead_id}/extraction", headers=auth(token))).json()
    job_id = poll["job_id"]

    async with SessionLocal() as s:
        await s.execute(
            text(
                "UPDATE extraction_job SET state='running', "
                "started_at = now() - interval '10 minutes' WHERE id = :id"
            ),
            {"id": job_id},
        )
        await s.commit()

    state = await extract_vision({}, job_id=job_id, lead_id=lead_id, object_key=key)
    assert state == "done"  # reclaimed and processed
    assert deleted == [key]


async def test_fresh_running_job_is_not_reclaimed(client, monkeypatch):
    # The atomic-claim guarantee: a job that is FRESHLY running (within the stale window) must
    # NOT be re-claimed by a redelivery, so there's no double-processing.
    from sqlalchemy import text

    from app.database import SessionLocal
    from app.worker import extract_vision

    _use_stub(monkeypatch)
    deleted = _patch_storage(monkeypatch, b"\xff\xd8canned")
    token, event_id = await _setup(client)
    lead_id, key = await _ingest_photo(client, token, event_id)
    poll = (await client.get(f"/v1/leads/{lead_id}/extraction", headers=auth(token))).json()
    job_id = poll["job_id"]

    async with SessionLocal() as s:
        await s.execute(
            text("UPDATE extraction_job SET state='running', started_at = now() WHERE id = :id"),
            {"id": job_id},
        )
        await s.commit()

    state = await extract_vision({}, job_id=job_id, lead_id=lead_id, object_key=key)
    assert state == "running"  # claim predicate did not match a fresh running job
    assert deleted == []  # not processed, image untouched


async def test_provider_exception_is_terminal_failed(client, monkeypatch):
    # A provider that raises retries as a transient error and, once tries are exhausted, must
    # leave the job terminal-failed (never stuck 'running') and keep the image for a re-trigger.
    _use_stub(monkeypatch)
    deleted = _patch_storage(monkeypatch, b"\xff\xd8canned")

    class _Boom:
        name = "boom"

        def extract(self, image_bytes, *, media_type="image/jpeg"):
            raise RuntimeError("kaboom")

    # Patch the name bound inside the worker module (it imported the symbol directly).
    monkeypatch.setattr("app.worker.get_extraction_provider", lambda: _Boom())

    token, event_id = await _setup(client)
    lead_id, key = await _ingest_photo(client, token, event_id)

    poll = await _run_worker(client, token, lead_id, key)
    assert poll["job_state"] == "failed"
    assert poll["extraction_state"] == "failed"
    assert "extraction_failed" in (poll["error"] or "")
    assert deleted == []  # transient failure -> image retained for retry


async def test_no_provider_degrades_to_needs_review(client, monkeypatch):
    # Self-host without an API key: extraction disabled, lead still syncs -> manual review.
    _use_stub(monkeypatch, provider="disabled")
    deleted = _patch_storage(monkeypatch, b"unused")
    token, event_id = await _setup(client)
    lead_id, key = await _ingest_photo(client, token, event_id)

    poll = await _run_worker(client, token, lead_id, key)
    assert poll["extraction_state"] == "needs_review"
    assert poll["job_state"] == "failed"
    assert poll["error"] == "extraction_provider_unavailable"
    # ELEVATION_PLAN C1: a missing key is a config error, not a terminal extraction — KEEP the
    # image (job state 'failed' is re-claimable) so extraction completes once a key is added.
    # Purging here would silently destroy the only copy of the capture.
    assert deleted == []
