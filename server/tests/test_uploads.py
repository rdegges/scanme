"""Upload presign + image-key ownership hardening (B1, B5)."""

import uuid

from tests.helpers import auth, create_event, otp_login


async def _setup(client):
    owner = await otp_login(client, "owner@example.com")
    token = owner["access_token"]
    me = (await client.get("/v1/me", headers=auth(token))).json()
    event = await create_event(client, token)
    return token, me["id"], event["id"]


def _photo_body(key: str) -> dict:
    return {
        "client_uuid": str(uuid.uuid4()),
        "captured_at": "2026-05-04T10:15:00-07:00",
        "source_type": "photo",
        "image_object_key": key,
    }


async def test_presigned_key_is_namespaced_by_user(client):
    token, user_id, _ = await _setup(client)
    r = await client.post("/v1/uploads", json={"content_type": "image/jpeg"}, headers=auth(token))
    assert r.status_code == 200, r.text
    # The key is server-minted as '<user_id>/<uuid>.<ext>' (B1) — the client never picks the path.
    assert r.json()["object_key"].startswith(f"{user_id}/")


async def test_minted_key_ingests_end_to_end(client, monkeypatch):
    # A normally-minted (owned) key is accepted on ingest and flows into the extraction pipeline.
    from app.config import settings

    monkeypatch.setattr(settings, "extraction_provider", "stub")
    token, user_id, event_id = await _setup(client)
    key = (
        await client.post("/v1/uploads", json={"content_type": "image/jpeg"}, headers=auth(token))
    ).json()["object_key"]

    body = _photo_body(key)
    r = await client.post(
        f"/v1/events/{event_id}/leads",
        json=body,
        headers={**auth(token), "Idempotency-Key": body["client_uuid"]},
    )
    assert r.status_code == 201, r.text
    assert r.json()["extraction_state"] == "pending"


async def test_cannot_attach_another_users_key(client):
    # A key namespaced to a DIFFERENT user must be rejected so a lead can't reference (and later
    # trigger read/delete of) someone else's uploaded image (B1).
    token, user_id, event_id = await _setup(client)
    foreign_key = f"{uuid.uuid4()}/{uuid.uuid4()}.jpg"  # first segment != caller's user id
    body = _photo_body(foreign_key)
    r = await client.post(
        f"/v1/events/{event_id}/leads",
        json=body,
        headers={**auth(token), "Idempotency-Key": body["client_uuid"]},
    )
    assert r.status_code == 422, r.text


async def test_non_image_content_type_rejected(client):
    # B5: only image/* content types may be presigned.
    token, _, _ = await _setup(client)
    r = await client.post(
        "/v1/uploads", json={"content_type": "application/zip", "ext": "zip"}, headers=auth(token)
    )
    assert r.status_code == 422, r.text


async def test_hostile_ext_rejected(client):
    # B5: ext is bounded + alphanumeric so it can't inject '/' into the key path or overflow the
    # image_object_key column (which would 500 a later ingest).
    token, _, _ = await _setup(client)
    for bad_ext in ("a" * 400, "jpg/../x", "../../etc"):
        r = await client.post(
            "/v1/uploads", json={"content_type": "image/jpeg", "ext": bad_ext}, headers=auth(token)
        )
        assert r.status_code == 422, f"{bad_ext!r} -> {r.status_code}"


def test_get_object_size_guard(monkeypatch):
    # B5: get_object streams with a hard cap so a huge object can't OOM the worker.
    import pytest

    from app.core import storage

    class _Body:
        def __init__(self, data: bytes):
            self._data = data
            self._pos = 0

        def read(self, n: int) -> bytes:
            chunk = self._data[self._pos : self._pos + n]
            self._pos += len(chunk)
            return chunk

        def close(self):
            pass

    class _Client:
        # No ContentLength: exercises the streamed read guard (not the header fast-path).
        def get_object(self, Bucket, Key):  # noqa: N803 — boto3 kwarg names
            return {"Body": _Body(b"x" * 100)}

    monkeypatch.setattr(storage, "_client", lambda endpoint: _Client())
    # Under the cap: returned intact.
    assert storage.get_object("k", max_bytes=100) == b"x" * 100
    # Over the cap: refused.
    with pytest.raises(storage.ObjectTooLarge):
        storage.get_object("k", max_bytes=50)
