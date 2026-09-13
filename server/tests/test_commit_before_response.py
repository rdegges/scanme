"""The native request transaction commits before the response is sent (spec §14, PR 2 gap).

A phone treats a 200 on a queued lead edit as "synced". If the commit ran after the response,
a commit-time failure would silently drop the edit while the phone deleted its copy."""

import uuid

import httpx
import pytest
from sqlalchemy import event, select
from sqlalchemy.orm import Session

from app.database import SessionLocal
from app.models import Lead
from tests.helpers import auth, create_event, otp_login


@pytest.fixture
async def quiet_client():
    from app.main import app

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


def _lead():
    return {
        "client_uuid": str(uuid.uuid4()),
        "captured_at": "2026-05-04T10:15:00-07:00",
        "source_type": "manual",
        "email": "ada@example.com",
        "first_name": "Ada",
        "last_name": "Lovelace",
        "company": "Analytical Engines",
    }


async def test_a_failed_commit_on_a_lead_edit_is_a_500_and_changes_nothing(quiet_client):
    owner = await otp_login(quiet_client, "owner@example.com")
    tok = auth(owner["access_token"])
    ev = await create_event(quiet_client, owner["access_token"])
    body = _lead()
    r = await quiet_client.post(
        f"/v1/events/{ev['id']}/leads", json=body,
        headers={**tok, "Idempotency-Key": body["client_uuid"]},
    )
    assert r.status_code == 201, r.text
    lead_id = r.json()["id"]

    def fail_commit(session):
        raise RuntimeError("PRIVATE simulated commit failure")

    event.listen(Session, "before_commit", fail_commit)
    try:
        r = await quiet_client.patch(f"/v1/leads/{lead_id}", json={"notes": "lost"}, headers=tok)
    finally:
        event.remove(Session, "before_commit", fail_commit)
    assert r.status_code == 500, r.text
    assert "PRIVATE" not in r.text and r.json() == {"detail": "internal server error"}
    async with SessionLocal() as db:
        lead = (await db.execute(select(Lead).where(Lead.id == uuid.UUID(lead_id)))).scalar_one()
    assert lead.notes is None
    # The connection is healthy afterwards and the same edit then succeeds.
    r = await quiet_client.patch(f"/v1/leads/{lead_id}", json={"notes": "kept"}, headers=tok)
    assert r.status_code == 200 and r.json()["notes"] == "kept"


def test_every_native_database_dependency_is_function_scoped():
    """Guard the convention in every spelling: any `Depends(... get_db ...)` anywhere under
    app/ must carry scope="function" and must not opt out of the per-request cache (which
    would open a second session that commits on its own)."""
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parents[1] / "app"
    offenders = []
    for path in root.rglob("*.py"):
        text = path.read_text()
        for m in re.finditer(r"Depends\(\s*(?:dependency\s*=\s*)?get_db\b([^)]*)\)", text, re.S):
            args = m.group(1)
            if 'scope="function"' not in args or "use_cache" in args:
                line = text.count("\n", 0, m.start()) + 1
                offenders.append(f"{path.relative_to(root)}:{line}")
    assert offenders == []


class _RecordingPool:
    def __init__(self):
        self.jobs: list[dict] = []

    async def enqueue_job(self, name, **kwargs):
        self.jobs.append({"name": name, **kwargs})


async def _photo_ingest(client, tok_headers, event_id, me_id):
    body = {**_lead(), "source_type": "photo", "image_object_key": f"{me_id}/{uuid.uuid4()}.jpg"}
    body.pop("email"), body.pop("first_name"), body.pop("last_name"), body.pop("company")
    return await client.post(
        f"/v1/events/{event_id}/leads", json=body,
        headers={**tok_headers, "Idempotency-Key": body["client_uuid"]},
    )


async def test_extraction_is_enqueued_only_after_a_successful_commit(quiet_client, monkeypatch):
    """A worker told about an uncommitted job row spins on Retry; one told about a rolled-back
    row chases a ghost. The hand-off therefore happens after the commit, and never on failure."""
    from app.main import app

    pool = _RecordingPool()
    monkeypatch.setattr(app.state, "arq_pool", pool, raising=False)
    owner = await otp_login(quiet_client, "owner@example.com")
    tok = auth(owner["access_token"])
    ev = await create_event(quiet_client, owner["access_token"])
    me_id = (await quiet_client.get("/v1/me", headers=tok)).json()["id"]

    r = await _photo_ingest(quiet_client, tok, ev["id"], me_id)
    assert r.status_code == 201, r.text
    assert len(pool.jobs) == 1 and pool.jobs[0]["name"] == "extract_vision"
    assert str(pool.jobs[0]["lead_id"]) == r.json()["id"]

    def fail_commit(session):
        raise RuntimeError("PRIVATE simulated commit failure")

    event.listen(Session, "before_commit", fail_commit)
    try:
        r = await _photo_ingest(quiet_client, tok, ev["id"], me_id)
    finally:
        event.remove(Session, "before_commit", fail_commit)
    assert r.status_code == 500
    assert len(pool.jobs) == 1  # nothing enqueued for the lead that never existed


async def test_a_failing_post_commit_hook_does_not_fail_the_request(quiet_client, monkeypatch):
    from app.main import app

    class BrokenPool:
        async def enqueue_job(self, *a, **k):
            raise ConnectionError("PRIVATE redis down")

    monkeypatch.setattr(app.state, "arq_pool", BrokenPool(), raising=False)
    owner = await otp_login(quiet_client, "owner@example.com")
    ev = await create_event(quiet_client, owner["access_token"])
    tok = auth(owner["access_token"])
    me_id = (await quiet_client.get("/v1/me", headers=tok)).json()["id"]
    r = await _photo_ingest(quiet_client, tok, ev["id"], me_id)
    assert r.status_code == 201, r.text  # the job row is durable; the sweep will enqueue it
