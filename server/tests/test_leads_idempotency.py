import uuid

from tests.helpers import auth, create_event, otp_login


async def _setup(client):
    owner = await otp_login(client, "owner@example.com")  # first user -> owner
    token = owner["access_token"]
    event = await create_event(client, token)
    return token, event["id"]


def _lead_body(**over):
    body = {
        "client_uuid": str(uuid.uuid4()),
        "captured_at": "2026-05-04T10:15:00-07:00",
        "source_type": "manual",
        "email": "lead@example.com",
        "first_name": "Ada",
        "last_name": "Lovelace",
        "company": "Analytical Engines",
        "hot_flag": True,
    }
    body.update(over)
    return body


async def test_ingest_then_idempotent_replay(client):
    token, event_id = await _setup(client)
    body = _lead_body()
    key = body["client_uuid"]
    headers = {**auth(token), "Idempotency-Key": key}

    r1 = await client.post(f"/v1/events/{event_id}/leads", json=body, headers=headers)
    assert r1.status_code == 201, r1.text
    lead_id = r1.json()["id"]
    assert r1.json()["scorable"] is True
    assert r1.json()["hot_flag"] is True

    # Replay: same key + same body -> the original cached response, no new row.
    r2 = await client.post(f"/v1/events/{event_id}/leads", json=body, headers=headers)
    assert r2.status_code == 201  # idempotent replay returns the original response verbatim
    assert r2.json()["id"] == lead_id

    r = await client.get(f"/v1/events/{event_id}/leads", headers=auth(token))
    assert r.json()["count"] == 1


async def test_same_key_different_body_is_422(client):
    token, event_id = await _setup(client)
    body = _lead_body()
    headers = {**auth(token), "Idempotency-Key": body["client_uuid"]}
    r1 = await client.post(f"/v1/events/{event_id}/leads", json=body, headers=headers)
    assert r1.status_code == 201
    r2 = await client.post(
        f"/v1/events/{event_id}/leads",
        json=_lead_body(client_uuid=body["client_uuid"], notes="changed"),
        headers=headers,
    )
    assert r2.status_code == 422


async def test_missing_idempotency_key_is_400(client):
    token, event_id = await _setup(client)
    r = await client.post(f"/v1/events/{event_id}/leads", json=_lead_body(), headers=auth(token))
    assert r.status_code == 400


async def test_business_dedup_same_email_counts_once(client):
    token, event_id = await _setup(client)
    a = _lead_body(email="dupe@example.com")
    b = _lead_body(email="dupe@example.com")  # different client_uuid, same email
    r1 = await client.post(
        f"/v1/events/{event_id}/leads",
        json=a,
        headers={**auth(token), "Idempotency-Key": a["client_uuid"]},
    )
    assert r1.status_code == 201
    r2 = await client.post(
        f"/v1/events/{event_id}/leads",
        json=b,
        headers={**auth(token), "Idempotency-Key": b["client_uuid"]},
    )
    assert r2.status_code == 200
    assert r2.json()["id"] == r1.json()["id"]  # deduped to the primary

    r = await client.get(f"/v1/events/{event_id}/leads", headers=auth(token))
    assert r.json()["count"] == 1


async def test_emailless_lead_still_scorable_with_name_and_company(client):
    token, event_id = await _setup(client)
    body = _lead_body(email=None, first_name="Grace", last_name="Hopper", company="USN")
    r = await client.post(
        f"/v1/events/{event_id}/leads",
        json=body,
        headers={**auth(token), "Idempotency-Key": body["client_uuid"]},
    )
    assert r.status_code == 201
    assert r.json()["scorable"] is True


async def test_batch_ingest(client):
    token, event_id = await _setup(client)
    items = [_lead_body(email=f"b{i}@ex.com") for i in range(3)]
    r = await client.post(f"/v1/events/{event_id}/leads:batch", json=items, headers=auth(token))
    assert r.status_code == 200, r.text
    assert len(r.json()["results"]) == 3
    r = await client.get(f"/v1/events/{event_id}/leads", headers=auth(token))
    assert r.json()["count"] == 3


async def test_patch_lead_edits_fields_and_clears_needs_review(client):
    # A rep reviewing an extracted lead can correct fields and clear needs_review server-side.
    token, event_id = await _setup(client)
    body = _lead_body()
    headers = {**auth(token), "Idempotency-Key": body["client_uuid"]}
    r = await client.post(f"/v1/events/{event_id}/leads", json=body, headers=headers)
    assert r.status_code == 201
    lead_id = r.json()["id"]

    p = await client.patch(
        f"/v1/leads/{lead_id}",
        json={"job_title": "VP Engineering", "needs_review": False},
        headers=auth(token),
    )
    assert p.status_code == 200, p.text
    assert p.json()["job_title"] == "VP Engineering"
    assert p.json()["needs_review"] is False
