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
    key = f"{uuid.uuid4()}.jpg"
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
    from app.worker import extract_vision

    poll = (await client.get(f"/v1/leads/{lead_id}/extraction", headers=auth(token))).json()
    assert poll["job_state"] == "queued"
    await extract_vision({}, job_id=poll["job_id"], lead_id=lead_id, object_key=key)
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


async def test_provider_exception_is_terminal_failed(client, monkeypatch):
    # A provider that raises must leave the job terminal-failed, never stuck 'running',
    # and must keep the image for a possible retry.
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
    # Extraction is permanently off here, so the orphan server image is purged (PII default).
    assert deleted == [key]
