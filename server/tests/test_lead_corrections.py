"""Lead corrections with a precondition (spec LEAD-1, scenario 12): `expected_updated_at` is
compared under the row lock at full precision, every material change moves `updated_at` to a
strictly later instant (answer-only edits and worker writebacks included), and a stale save
returns `409 lead_changed` with the current value instead of overwriting."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.core import leads as corrections
from app.database import SessionLocal
from app.deps import CurrentUser
from app.models import Lead, LeadCustomValue
from tests.helpers import auth, create_event, otp_login


async def _setup(client):
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    o = auth(tok)
    ev = (await create_event(client, tok))["id"]
    return o, ev


async def _field(client, o, ev, key, **over):
    body = {"key": key, "label": key.title(), "field_type": "text", **over}
    r = await client.post(f"/v1/events/{ev}/custom-fields", json=body, headers=o)
    assert r.status_code == 201, r.text
    return r.json()


async def _ingest(client, o, ev, **fields):
    key = str(uuid.uuid4())
    body = {
        "client_uuid": key,
        "captured_at": "2027-05-03T10:15:00-07:00",
        "source_type": "manual",
        **fields,
    }
    r = await client.post(
        f"/v1/events/{ev}/leads", json=body, headers={**o, "Idempotency-Key": key}
    )
    assert r.status_code == 201, r.text
    return r.json()


async def test_a_stale_precondition_is_a_conflict_with_the_current_value(client):
    o, ev = await _setup(client)
    lead = await _ingest(client, o, ev, email="ada@example.com", last_name="Lovelace")
    first = lead["updated_at"]
    # Colleague saves (no precondition, like a phone).
    r = await client.patch(f"/v1/leads/{lead['id']}", json={"company": "Analytical"}, headers=o)
    assert r.status_code == 200 and r.json()["updated_at"] > first
    # The stale save is refused and names the current value; nothing changed.
    r = await client.patch(
        f"/v1/leads/{lead['id']}",
        json={"company": "Mine", "expected_updated_at": first},
        headers=o,
    )
    assert r.status_code == 409, r.text
    body = r.json()
    assert body["detail"] == "lead_changed"
    current = (await client.get(f"/v1/leads/{lead['id']}", headers=o)).json()
    assert body["current_updated_at"] == current["updated_at"]
    assert current["company"] == "Analytical"
    # The fresh precondition passes.
    r = await client.patch(
        f"/v1/leads/{lead['id']}",
        json={"company": "Mine", "expected_updated_at": current["updated_at"]},
        headers=o,
    )
    assert r.status_code == 200 and r.json()["company"] == "Mine", r.text


async def test_the_precondition_keeps_full_timestamp_precision(client):
    """A value rounded to seconds or milliseconds is not the row's value: refuse it, so a client
    that truncates cannot slip a stale save through."""
    o, ev = await _setup(client)
    lead = await _ingest(client, o, ev, email="ada@example.com")
    exact = datetime.fromisoformat(lead["updated_at"])
    for rounded in (
        exact.replace(microsecond=0),
        exact.replace(microsecond=exact.microsecond // 1000 * 1000),
    ):
        if rounded == exact:
            continue
        r = await client.patch(
            f"/v1/leads/{lead['id']}",
            json={"notes": "x", "expected_updated_at": rounded.isoformat()},
            headers=o,
        )
        assert r.status_code == 409, (rounded, r.text)
    r = await client.patch(
        f"/v1/leads/{lead['id']}",
        json={"notes": "x", "expected_updated_at": exact.isoformat()},
        headers=o,
    )
    assert r.status_code == 200, r.text


async def test_an_answer_only_edit_by_the_same_editor_moves_updated_at(client):
    """Two answer-only edits by one admin: the second must carry the first's result, or the
    first's stale form (same editor, same clock) would silently replace the second's answers."""
    o, ev = await _setup(client)
    f = await _field(client, o, ev, "interest")
    lead = await _ingest(client, o, ev, email="ada@example.com")
    t0 = lead["updated_at"]
    r = await client.patch(
        f"/v1/leads/{lead['id']}",
        json={
            "custom_values": [{"field_id": f["id"], "key": f["key"], "value": "Platform"}],
            "expected_updated_at": t0,
        },
        headers=o,
    )
    assert r.status_code == 200, r.text
    t1 = r.json()["updated_at"]
    assert t1 > t0
    # The same admin, from the form built at t0, tries an answer-only change: refused.
    r = await client.patch(
        f"/v1/leads/{lead['id']}",
        json={
            "custom_values": [{"field_id": f["id"], "key": f["key"], "value": "Pricing"}],
            "expected_updated_at": t0,
        },
        headers=o,
    )
    assert r.status_code == 409, r.text
    values = (await client.get(f"/v1/leads/{lead['id']}", headers=o)).json()["custom_values"]
    assert [cv["value"] for cv in values] == ["Platform"]


async def test_touch_advances_at_least_a_microsecond_when_clocks_agree(client):
    """Equal clock values are handled by advancing at least one microsecond (spec LEAD-1)."""
    o, ev = await _setup(client)
    lead = await _ingest(client, o, ev, email="ada@example.com")
    future = datetime.now(UTC) + timedelta(days=1)
    async with SessionLocal() as db, db.begin():
        row = (await db.execute(select(Lead).where(Lead.id == uuid.UUID(lead["id"])))).scalar_one()
        row.updated_at = future  # a row stamped by a fast clock
        await db.flush()
        await corrections.touch(db, row)
        assert row.updated_at == future + timedelta(microseconds=1)
        await corrections.touch(db, row)
        assert row.updated_at == future + timedelta(microseconds=2)


async def test_worker_writeback_moves_updated_at(client, monkeypatch):
    """A worker writeback is a material change: an admin's form read before it must conflict."""
    from app.core.extraction import ExtractionResult
    from app.worker import _apply_result

    o, ev = await _setup(client)
    lead = await _ingest(client, o, ev, email="ada@example.com", last_name="Lovelace")
    before = lead["updated_at"]
    async with SessionLocal() as db, db.begin():
        from sqlalchemy import update as sa_update

        from app.models import ExtractionJob

        # The writeback belongs to the photo the lead still references (spec STORE-2 fence).
        await db.execute(
            sa_update(Lead)
            .where(Lead.id == uuid.UUID(lead["id"]))
            .values(image_object_key="owner/none.jpg")
        )
        job = ExtractionJob(
            lead_id=uuid.UUID(lead["id"]),
            image_object_key="owner/none.jpg",
            state="running",
            attempts=1,
        )
        db.add(job)
        await db.flush()
        job_id = job.id
    result = ExtractionResult(
        first_name="Ada",
        company="Analytical",
        overall_confidence=0.99,
        per_field_confidence={"first_name": 0.99, "company": 0.98},
        model_used="stub",
    )
    state = await _apply_result(job_id, uuid.UUID(lead["id"]), result)
    assert state in ("done", "needs_review")
    after = (await client.get(f"/v1/leads/{lead['id']}", headers=o)).json()
    assert after["updated_at"] > before
    r = await client.patch(
        f"/v1/leads/{lead['id']}",
        json={"notes": "stale form", "expected_updated_at": before},
        headers=o,
    )
    assert r.status_code == 409, r.text


async def test_explicit_clears_and_retired_answers_survive_a_correction(client):
    o, ev = await _setup(client)
    keep = await _field(client, o, ev, "keep")
    old = await _field(client, o, ev, "old")
    lead = await _ingest(
        client,
        o,
        ev,
        email="ada@example.com",
        company="Analytical",
        notes="call back",
        custom_values=[
            {"field_id": keep["id"], "key": "keep", "value": "yes"},
            {"field_id": old["id"], "key": "old", "value": "legacy"},
        ],
    )
    assert (
        await client.delete(f"/v1/events/{ev}/custom-fields/{old['id']}", headers=o)
    ).status_code == 204
    current = (await client.get(f"/v1/leads/{lead['id']}", headers=o)).json()
    r = await client.patch(
        f"/v1/leads/{lead['id']}",
        json={
            "notes": None,  # explicit clear
            "custom_values": [{"field_id": keep["id"], "key": "keep", "value": "changed"}],
            "expected_updated_at": current["updated_at"],
        },
        headers=o,
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["notes"] is None and body["company"] == "Analytical"
    assert {cv["key"]: cv["value"] for cv in body["custom_values"]} == {
        "keep": "changed",
        "old": "legacy",  # the retired answer was not supplied, so it stays
    }


async def test_corrections_refuse_over_long_values_on_both_transports(client):
    o, ev = await _setup(client)
    lead = await _ingest(client, o, ev, email="ada@example.com")
    r = await client.patch(f"/v1/leads/{lead['id']}", json={"company": "x" * 201}, headers=o)
    assert r.status_code == 422 and "at most 200 characters" in r.json()["detail"], r.text
    async with SessionLocal() as db, db.begin():
        owner = next(
            u["id"]
            for u in (await client.get("/v1/users", headers=o)).json()
            if u["role"] == "owner"
        )
        with pytest.raises(corrections.LeadInvalid):
            await corrections.correct(
                db,
                actor=CurrentUser(id=uuid.UUID(owner), role="owner"),
                request_id="t",
                lead_id=uuid.UUID(lead["id"]),
                expected_updated_at=None,
                changes={"first_name": "y" * 121},
                custom_values=None,
            )


async def test_correct_locks_the_current_row_not_a_preloaded_copy(client):
    """The portal handler loads the lead for the 404 check before core locks it; the locked
    read must refresh that instance so a colleague's write in between still conflicts."""
    o, ev = await _setup(client)
    lead = await _ingest(client, o, ev, email="ada@example.com")
    stale = lead["updated_at"]
    owner = next(
        u["id"] for u in (await client.get("/v1/users", headers=o)).json() if u["role"] == "owner"
    )
    async with SessionLocal() as db, db.begin():
        preloaded = (
            await db.execute(select(Lead).where(Lead.id == uuid.UUID(lead["id"])))
        ).scalar_one()
        assert corrections.iso(preloaded.updated_at) == stale
        # Another connection saves in between.
        async with SessionLocal() as other, other.begin():
            row = (
                await other.execute(
                    select(Lead).where(Lead.id == uuid.UUID(lead["id"])).with_for_update()
                )
            ).scalar_one()
            row.company = "Elsewhere"
            await corrections.touch(other, row)
        with pytest.raises(corrections.LeadChanged):
            await corrections.correct(
                db,
                actor=CurrentUser(id=uuid.UUID(owner), role="owner"),
                request_id="t",
                lead_id=uuid.UUID(lead["id"]),
                expected_updated_at=datetime.fromisoformat(stale),
                changes={"company": "Mine"},
                custom_values=None,
            )
    after = (await client.get(f"/v1/leads/{lead['id']}", headers=o)).json()
    assert after["company"] == "Elsewhere"
    async with SessionLocal() as db:
        count = len((await db.execute(select(LeadCustomValue))).scalars().all())
        assert count == 0
