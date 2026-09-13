"""What function-scoped `get_db` must NOT have broken, and the ordering it fixes.

`Depends(get_db, scope="function")` closes the request session before the response is built,
so anything that reads the database late — a streamed export body, an ORM object handed to a
`response_model`, a binary photo — now runs against a closed session. `_enqueue_extraction`
registers a post-commit hook (app.database.after_commit), so the worker is told about a job
only after its row is committed. These tests pin both sides: the reads that must keep
working, and the after-commit enqueue order.
"""

import asyncio
import csv
import io
import uuid

import httpx
import pytest
from sqlalchemy import func, select

from app.database import SessionLocal
from app.models import AdminActivity, ExtractionJob, Lead
from tests.helpers import assert_opaque_500, auth, commit_fails, create_event, otp_login


@pytest.fixture
async def quiet_client():
    from app.main import app

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


def _lead_body(**over) -> dict:
    body = {
        "client_uuid": str(uuid.uuid4()),
        "captured_at": "2026-05-04T10:15:00-07:00",
        "source_type": "manual",
        "email": f"{uuid.uuid4().hex}@example.com",
        "first_name": "Ada",
        "last_name": "Lovelace",
        "company": "Analytical Engines",
    }
    body.update(over)
    return body


async def _post_lead(client, token, event_id, **over) -> dict:
    body = _lead_body(**over)
    r = await client.post(
        f"/v1/events/{event_id}/leads",
        json=body,
        headers={**auth(token), "Idempotency-Key": body["client_uuid"]},
    )
    assert r.status_code == 201, r.text
    return r.json()


# --- late reads: the response is built after the session is gone ------------ #


async def test_export_csv_streams_the_whole_body_after_the_session_closed(quiet_client):
    """The CSV is materialized in the handler, but the response is sent after the commit
    closed the session. Every captured row must still be in the body, not a truncated file."""
    token = (await otp_login(quiet_client, "owner@example.com"))["access_token"]
    event = await create_event(quiet_client, token)
    emails = [f"rep{i}@example.com" for i in range(25)]
    for address in emails:
        await _post_lead(quiet_client, token, event["id"], email=address)

    r = await quiet_client.get(f"/v1/events/{event['id']}/export?format=csv", headers=auth(token))
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("text/csv")
    rows = list(csv.DictReader(io.StringIO(r.text)))
    assert [row["Email"] for row in rows] == emails  # full body, capture order preserved
    assert int(r.headers["content-length"]) == len(r.content)
    # The export's own audit row is committed by the time the caller holds the file.
    async with SessionLocal() as db:
        actions = (
            (await db.execute(select(AdminActivity.action).order_by(AdminActivity.occurred_at)))
            .scalars()
            .all()
        )
    assert "export.csv_generated" in actions


async def test_export_commit_failure_yields_no_file_and_no_audit_row(quiet_client):
    """An export is a bulk PII extract with an audit row. If the audit cannot commit, the
    caller must not receive the file either."""
    token = (await otp_login(quiet_client, "owner@example.com"))["access_token"]
    event = await create_event(quiet_client, token)
    await _post_lead(quiet_client, token, event["id"], email="jane@acme.com")
    before = await _activity_count()

    with commit_fails():
        r = await quiet_client.get(
            f"/v1/events/{event['id']}/export?format=csv", headers=auth(token)
        )
    assert_opaque_500(r)
    assert "jane@acme.com" not in r.text  # no half-delivered PII in the error body
    assert await _activity_count() == before


async def _activity_count() -> int:
    async with SessionLocal() as db:
        return (await db.execute(select(func.count()).select_from(AdminActivity))).scalar_one()


async def test_orm_rows_returned_to_a_response_model_still_serialize(quiet_client):
    """`list_custom_fields` returns ORM instances; FastAPI serializes them AFTER the endpoint
    returns — i.e. after the function-scoped session committed and closed. This works only
    because the sessionmaker sets expire_on_commit=False. Pin it: flipping that setting, or
    adding a lazy-loaded relationship to CustomFieldOut, would 500 this route."""
    token = (await otp_login(quiet_client, "owner@example.com"))["access_token"]
    event = await create_event(quiet_client, token)
    created = await quiet_client.post(
        f"/v1/events/{event['id']}/custom-fields",
        json={"key": "budget", "label": "Budget", "field_type": "single_select",
              "options": ["now", "later"], "required": True},
        headers=auth(token),
    )
    assert created.status_code == 201, created.text

    r = await quiet_client.get(f"/v1/events/{event['id']}/custom-fields", headers=auth(token))
    assert r.status_code == 200, r.text
    (field,) = r.json()
    # Every column of the detached row, not just the ones the handler happened to touch.
    assert field["key"] == "budget" and field["label"] == "Budget"
    assert field["field_type"] == "single_select" and field["options"] == ["now", "later"]
    assert field["required"] is True and field["sort_order"] == 0 and field["scope"]


async def test_a_read_route_commits_before_it_serializes(quiet_client):
    """Ordering proof for the detached-serialization case above: if the (empty) COMMIT of a
    read transaction fails, the caller gets the 500 — the body is never produced first."""
    token = (await otp_login(quiet_client, "owner@example.com"))["access_token"]
    event = await create_event(quiet_client, token)

    with commit_fails() as intercepted:
        r = await quiet_client.get(
            f"/v1/events/{event['id']}/custom-fields", headers=auth(token)
        )
    assert len(intercepted) == 1
    assert_opaque_500(r)


async def test_lead_image_is_still_served_with_a_function_scoped_session(
    quiet_client, monkeypatch
):
    """The photo is fetched from object storage inside the handler and returned as bytes;
    the response is written after the session closed."""
    from app.core import storage

    token = (await otp_login(quiet_client, "owner@example.com"))["access_token"]
    event = await create_event(quiet_client, token)
    key = (await quiet_client.post("/v1/uploads", json={}, headers=auth(token))).json()[
        "object_key"
    ]
    lead = await _post_lead(
        quiet_client, token, event["id"], source_type="photo", image_object_key=key, email=None
    )
    payload = b"\xff\xd8\xff" + b"badge-bytes" * 1000
    monkeypatch.setattr(
        storage, "get_object", lambda object_key: payload if object_key == key else b"wrong"
    )

    r = await quiet_client.get(f"/v1/leads/{lead['id']}/image", headers=auth(token))
    assert r.status_code == 200 and r.content == payload
    assert "no-store" in r.headers["cache-control"]
    assert r.headers["x-content-type-options"] == "nosniff"


# --- concurrency: one session per request, not one shared one --------------- #


async def test_two_overlapping_patches_to_different_leads_both_commit(quiet_client, monkeypatch):
    """Hold both handlers open inside their transactions at the same time, then let them
    finish. Each request must own its session/connection: a shared one would interleave the
    two transactions and lose (or deadlock) a write."""
    from app.api import leads as leads_api

    token = (await otp_login(quiet_client, "owner@example.com"))["access_token"]
    event = await create_event(quiet_client, token)
    first = await _post_lead(quiet_client, token, event["id"])
    second = await _post_lead(quiet_client, token, event["id"])

    barrier = asyncio.Barrier(2)
    original = leads_api.lead_out
    inside: set[uuid.UUID] = set()

    async def rendezvous(db, lead):
        inside.add(lead.id)
        # Both transactions are open here; a timeout means they were serialized.
        await asyncio.wait_for(barrier.wait(), timeout=15)
        return await original(db, lead)

    monkeypatch.setattr(leads_api, "lead_out", rendezvous)
    responses = await asyncio.gather(
        quiet_client.patch(
            f"/v1/leads/{first['id']}", json={"notes": "alpha"}, headers=auth(token)
        ),
        quiet_client.patch(
            f"/v1/leads/{second['id']}", json={"notes": "beta"}, headers=auth(token)
        ),
    )
    assert [r.status_code for r in responses] == [200, 200], [r.text for r in responses]
    assert len(inside) == 2  # genuinely overlapping, not run one after the other
    async with SessionLocal() as db:
        notes = dict(
            (await db.execute(select(Lead.id, Lead.notes))).all()
        )
    assert notes[uuid.UUID(first["id"])] == "alpha"
    assert notes[uuid.UUID(second["id"])] == "beta"


# --- extraction enqueue vs. commit ------------------------------------------ #


class _RecordingPool:
    """Stands in for the ARQ pool and reports what the database looked like at enqueue time."""

    def __init__(self):
        self.jobs: list[dict] = []
        self.lead_visible_at_enqueue: list[bool] = []

    async def enqueue_job(self, name, *, job_id, lead_id, object_key, _job_id):
        async with SessionLocal() as db:
            row = (
                await db.execute(select(Lead.id).where(Lead.id == uuid.UUID(str(lead_id))))
            ).scalar_one_or_none()
        self.lead_visible_at_enqueue.append(row is not None)
        self.jobs.append({"name": name, "job_id": job_id, "lead_id": lead_id,
                          "object_key": object_key, "arq_job_id": _job_id})


@pytest.fixture
def recording_pool(monkeypatch):
    from app.main import app

    pool = _RecordingPool()
    monkeypatch.setattr(app.state, "arq_pool", pool, raising=False)
    return pool


async def test_extraction_is_enqueued_after_the_commit_lands(quiet_client, recording_pool):
    """`_enqueue_extraction` registers a post-commit hook (app/database.py after_commit), so
    the job is published only once the lead and its job row are visible to the worker: no
    wasted first delivery, no Retry(defer) dance. This test fails if the order regresses."""
    token = (await otp_login(quiet_client, "owner@example.com"))["access_token"]
    event = await create_event(quiet_client, token)
    key = (await quiet_client.post("/v1/uploads", json={}, headers=auth(token))).json()[
        "object_key"
    ]
    lead = await _post_lead(
        quiet_client, token, event["id"], source_type="photo", image_object_key=key, email=None
    )

    assert len(recording_pool.jobs) == 1
    job = recording_pool.jobs[0]
    assert job["name"] == "extract_vision" and str(job["lead_id"]) == lead["id"]
    assert job["arq_job_id"] == f"extract:{job['job_id']}"
    # The worker is told about a row it can already read.
    assert recording_pool.lead_visible_at_enqueue == [True]
    # After the response, both the lead and its durable job row are committed.
    async with SessionLocal() as db:
        row = (await db.execute(select(ExtractionJob))).scalar_one()
    assert row.lead_id == uuid.UUID(lead["id"]) and row.state == "queued"


async def test_a_rolled_back_ingest_publishes_no_job(quiet_client, recording_pool):
    """Consequence of the order above: a commit-time failure leaves no lead, no job row, and
    no ARQ delivery for a capture that never existed."""
    token = (await otp_login(quiet_client, "owner@example.com"))["access_token"]
    event = await create_event(quiet_client, token)
    key = (await quiet_client.post("/v1/uploads", json={}, headers=auth(token))).json()[
        "object_key"
    ]
    body = _lead_body(source_type="photo", image_object_key=key, email=None)

    with commit_fails():
        r = await quiet_client.post(
            f"/v1/events/{event['id']}/leads",
            json=body,
            headers={**auth(token), "Idempotency-Key": body["client_uuid"]},
        )
    assert_opaque_500(r)
    async with SessionLocal() as db:
        assert (await db.execute(select(func.count()).select_from(Lead))).scalar_one() == 0
        assert (
            await db.execute(select(func.count()).select_from(ExtractionJob))
        ).scalar_one() == 0

    # No phantom delivery for the rolled-back capture.
    assert recording_pool.jobs == [] and recording_pool.lead_visible_at_enqueue == []


async def test_a_broker_outage_at_enqueue_does_not_fail_the_capture(quiet_client, monkeypatch):
    """Redis down at the booth must not cost a lead. `_enqueue_extraction` is best effort: the
    committed ExtractionJob row is the durable record and the worker sweep picks it up."""
    from app.main import app

    class _DeadPool:
        async def enqueue_job(self, *a, **k):
            raise ConnectionError("redis is down")

    monkeypatch.setattr(app.state, "arq_pool", _DeadPool(), raising=False)
    token = (await otp_login(quiet_client, "owner@example.com"))["access_token"]
    event = await create_event(quiet_client, token)
    key = (await quiet_client.post("/v1/uploads", json={}, headers=auth(token))).json()[
        "object_key"
    ]

    lead = await _post_lead(
        quiet_client, token, event["id"], source_type="photo", image_object_key=key, email=None
    )
    assert lead["extraction_state"] == "pending"
    async with SessionLocal() as db:
        job = (await db.execute(select(ExtractionJob))).scalar_one()
    assert job.lead_id == uuid.UUID(lead["id"]) and job.state == "queued"
    status_r = await quiet_client.get(f"/v1/leads/{lead['id']}/extraction", headers=auth(token))
    assert status_r.status_code == 200 and status_r.json()["job_state"] == "queued"
