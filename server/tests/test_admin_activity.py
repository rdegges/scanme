"""Administration activity (spec AUDIT-1, PR 2): every admin mutation leaves one sanitized row
that commits or rolls back with it; the read side pages by cursor; the worker expires by age."""

import json
import os
import uuid
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import event, func, select, text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from app.core import activity
from app.core.security import now
from app.database import SessionLocal
from app.models import AdminActivity, Event
from tests.helpers import auth, create_event, otp_login

LEAD_EMAIL = "grace.hopper@example.com"
LEAD_NOTES = "PRIVATE conversation about the Mark I budget"


def _lead(**over):
    body = {
        "client_uuid": str(uuid.uuid4()),
        "captured_at": "2026-05-04T10:15:00-07:00",
        "source_type": "manual",
        "email": LEAD_EMAIL,
        "first_name": "Grace",
        "last_name": "Hopper",
        "company": "US Navy",
        "notes": LEAD_NOTES,
    }
    body.update(over)
    return body


async def _ingest(client, token, event_id, body):
    r = await client.post(
        f"/v1/events/{event_id}/leads",
        json=body,
        headers={**auth(token), "Idempotency-Key": body["client_uuid"]},
    )
    assert r.status_code == 201, r.text
    return r.json()


async def _rows(action: str | None = None) -> list[AdminActivity]:
    async with SessionLocal() as db:
        q = select(AdminActivity).order_by(AdminActivity.occurred_at, AdminActivity.id)
        if action:
            q = q.where(AdminActivity.action == action)
        return list((await db.execute(q)).scalars().all())


def _dump(row: AdminActivity) -> str:
    return json.dumps(
        {c.name: getattr(row, c.name) for c in AdminActivity.__table__.columns}, default=str
    )


async def _event_name(db, event_id: str) -> str:
    return (
        await db.execute(select(Event.name).where(Event.id == uuid.UUID(event_id)))
    ).scalar_one()


async def _owner_and_event(client):
    owner = await otp_login(client, "owner@example.com")
    ev = await create_event(client, owner["access_token"])
    return owner, ev


# --- what gets recorded -------------------------------------------------------- #


async def test_event_mutations_record_names_not_values(client):
    owner, ev = await _owner_and_event(client)
    tok = auth(owner["access_token"])
    r = await client.patch(
        f"/v1/events/{ev['id']}",
        json={"name": "PRIVATE renamed", "location": "PRIVATE hall 7"},
        headers={**tok, "X-Request-ID": "req-abc.123"},
    )
    assert r.status_code == 200, r.text
    field = await client.post(
        f"/v1/events/{ev['id']}/custom-fields",
        json={"key": "budget", "label": "PRIVATE budget label", "field_type": "text"},
        headers=tok,
    )
    assert field.status_code == 201, field.text
    retire = await client.delete(
        f"/v1/events/{ev['id']}/custom-fields/{field.json()['id']}", headers=tok
    )
    assert retire.status_code == 204
    restored = await client.post(
        f"/v1/events/{ev['id']}/custom-fields",
        json={"key": "budget", "label": "again", "field_type": "text"},
        headers=tok,
    )
    assert restored.status_code == 201, restored.text

    rows = await _rows()
    me = (await client.get("/v1/me", headers=tok)).json()["id"]
    assert [r.action for r in rows] == [
        "event.created",
        "event.updated",
        "custom_field.created",
        "custom_field.retired",
        "custom_field.restored",
    ]
    created, updated, added, retired, back = rows
    assert created.target_type == "event" and str(created.target_id) == ev["id"]
    assert created.changed_fields == ["ends_at", "name", "starts_at", "timezone"]
    assert updated.changed_fields == ["location", "name"]
    assert updated.request_id == "req-abc.123"
    assert added.target_type == "custom_field" and str(added.target_id) == field.json()["id"]
    assert added.changed_fields == ["field_type", "key", "label"]
    assert retired.changed_fields == ["deleted_at"]
    assert back.target_id == added.target_id
    for row in rows:
        assert str(row.actor_id) == me and row.outcome == "succeeded"
        assert "PRIVATE" not in _dump(row)


async def test_user_mutations_record_each_effect_with_counts(client):
    owner = await otp_login(client, "owner@example.com")
    alice = await otp_login(client, "alice@example.com")
    o = auth(owner["access_token"])
    alice_id = (await client.get("/v1/me", headers=auth(alice["access_token"]))).json()["id"]

    assert (
        await client.patch(f"/v1/users/{alice_id}", json={"role": "admin"}, headers=o)
    ).status_code == 200
    assert (
        await client.patch(f"/v1/users/{alice_id}", json={"disabled": True}, headers=o)
    ).status_code == 200
    assert (
        await client.patch(f"/v1/users/{alice_id}", json={"disabled": False}, headers=o)
    ).status_code == 200
    # Reactivating an active account is a no-op and must not fabricate a record.
    assert (
        await client.patch(f"/v1/users/{alice_id}", json={"disabled": False}, headers=o)
    ).status_code == 200
    assert (
        await client.patch(f"/v1/users/{alice_id}", json={"role": "owner"}, headers=o)
    ).status_code == 200

    rows = await _rows()
    assert [r.action for r in rows] == [
        "user.role_changed",
        "user.deactivated",
        "user.reactivated",
        "user.ownership_transferred",
    ]
    assert all(str(r.target_id) == alice_id and r.target_type == "user" for r in rows)
    assert rows[0].changed_fields == ["role"]
    # Alice held exactly one refresh token (her sign-in) and no browser session.
    assert rows[1].counts == {"web_sessions_revoked": 0, "refresh_tokens_revoked": 1}
    assert rows[1].changed_fields == ["disabled_at"]
    for row in rows:
        assert "alice@example.com" not in _dump(row)


async def test_empty_patch_and_rep_edits_are_not_administration(client):
    owner, ev = await _owner_and_event(client)
    o = auth(owner["access_token"])
    rep = await otp_login(client, "rep@example.com")
    r_tok = auth(rep["access_token"])
    assert (await client.patch(f"/v1/events/{ev['id']}", json={}, headers=o)).status_code == 200
    lead = await _ingest(client, rep["access_token"], ev["id"], _lead())
    # An administrator's empty PATCH changes nothing and records nothing either.
    assert (await client.patch(f"/v1/leads/{lead['id']}", json={}, headers=o)).status_code == 200
    # A rep's booth edit and a rep deleting their own capture are capture, not administration.
    r = await client.patch(f"/v1/leads/{lead['id']}", json={"hot_flag": True}, headers=r_tok)
    assert r.status_code == 200, r.text
    assert (await client.delete(f"/v1/leads/{lead['id']}", headers=r_tok)).status_code == 204
    assert [row.action for row in await _rows()] == ["event.created"]
    # The same edit by an administrator is recorded, with the administrator as actor.
    lead = await _ingest(client, rep["access_token"], ev["id"], _lead())
    r = await client.patch(f"/v1/leads/{lead['id']}", json={"hot_flag": True}, headers=o)
    assert r.status_code == 200, r.text
    row = (await _rows("lead.corrected"))[0]
    owner_id = (await client.get("/v1/me", headers=o)).json()["id"]
    assert str(row.actor_id) == owner_id and str(row.target_id) == lead["id"]


async def test_rejected_user_change_leaves_no_record(client):
    owner = await otp_login(client, "owner@example.com")
    owner_id = (await client.get("/v1/me", headers=auth(owner["access_token"]))).json()["id"]
    r = await client.patch(
        f"/v1/users/{owner_id}", json={"disabled": True}, headers=auth(owner["access_token"])
    )
    assert r.status_code == 400
    assert await _rows() == []


async def test_lead_correction_and_deletion_record_no_attendee_data(client):
    owner, ev = await _owner_and_event(client)
    tok = auth(owner["access_token"])
    field = await client.post(
        f"/v1/events/{ev['id']}/custom-fields",
        json={"key": "interest", "label": "Interest", "field_type": "text"},
        headers=tok,
    )
    assert field.status_code == 201, field.text
    lead = await _ingest(client, owner["access_token"], ev["id"], _lead())
    r = await client.patch(
        f"/v1/leads/{lead['id']}",
        json={
            "email": "PRIVATE.new@example.com",
            "notes": "PRIVATE new notes",
            "hot_flag": True,
            "custom_values": [
                {"field_id": field.json()["id"], "key": "interest", "value": "PRIVATE answer"}
            ],
        },
        headers=tok,
    )
    assert r.status_code == 200, r.text
    assert (await client.delete(f"/v1/leads/{lead['id']}", headers=tok)).status_code == 204

    corrected = (await _rows("lead.corrected"))[0]
    assert str(corrected.target_id) == lead["id"] and corrected.target_type == "lead"
    assert corrected.changed_fields == ["custom_values", "email", "hot_flag", "notes"]
    assert corrected.counts == {"custom_values": 1}
    deleted = (await _rows("lead.deleted"))[0]
    assert str(deleted.target_id) == lead["id"]
    assert deleted.counts == {"photos_scheduled_for_deletion": 0}
    for row in (corrected, deleted):
        dump = _dump(row)
        assert "PRIVATE" not in dump and LEAD_EMAIL not in dump and "Hopper" not in dump
    # Ingest is capture, not administration: no row for it. Asserted against the whole log,
    # because a filter on `lead.*` actions the writer does not allow could never fail.
    assert [r.action for r in await _rows()] == [
        "event.created",
        "custom_field.created",
        "lead.corrected",
        "lead.deleted",
    ]


async def test_export_records_counts_only(client):
    owner, ev = await _owner_and_event(client)
    tok = owner["access_token"]
    await _ingest(client, tok, ev["id"], _lead())
    await _ingest(client, tok, ev["id"], _lead(email=None, first_name="No", last_name="Email"))
    assert (
        await client.get(f"/v1/events/{ev['id']}/export?format=csv", headers=auth(tok))
    ).status_code == 200
    assert (
        await client.get(f"/v1/events/{ev['id']}/export?format=json", headers=auth(tok))
    ).status_code == 200
    csv_row = (await _rows("export.csv_generated"))[0]
    json_row = (await _rows("export.json_generated"))[0]
    assert csv_row.counts == {"leads": 2, "rows": 1}
    assert json_row.counts == {"leads": 2}
    assert str(csv_row.target_id) == ev["id"] and csv_row.changed_fields == []
    assert LEAD_EMAIL not in _dump(csv_row) + _dump(json_row)


# --- atomicity ------------------------------------------------------------------ #


@pytest.fixture
async def quiet_client():
    """Like `client`, but unhandled exceptions surface as a 500 instead of re-raising."""
    from app.main import app

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


async def _admin_engine():
    return create_async_engine(
        os.environ["ADMIN_DATABASE_URL"], poolclass=NullPool,
        connect_args={"statement_cache_size": 0},
    )


async def test_activity_insert_failure_rolls_back_the_mutation(quiet_client):
    """The audit row is written by the same transaction as the change: if the database refuses
    the row, the change must not survive either (AUDIT-1 'a failed audit insert fails that
    mutation'). Simulated with a real privilege failure on the app role."""
    owner, ev = await _owner_and_event(quiet_client)
    tok = auth(owner["access_token"])
    admin = await _admin_engine()
    try:
        async with admin.begin() as conn:
            await conn.execute(text("REVOKE INSERT ON admin_activity FROM scanme_app"))
        r = await quiet_client.patch(
            f"/v1/events/{ev['id']}", json={"name": "should not stick"}, headers=tok
        )
        assert r.status_code == 500
        assert "permission" not in r.text.lower()
        # Operators line this exact response up with a log line, so the ID must be on it.
        assert len(r.headers["x-request-id"]) == 32
        assert r.headers["cache-control"] == "no-store"
    finally:
        async with admin.begin() as conn:
            await conn.execute(text("GRANT INSERT ON admin_activity TO scanme_app"))
        await admin.dispose()
    async with SessionLocal() as db:
        assert await _event_name(db, ev["id"]) == ev["name"]
        total = (await db.execute(select(func.count()).select_from(AdminActivity))).scalar_one()
        assert total == 1
    # The one row is the event creation; the failed rename left neither change nor record.
    assert [r.action for r in await _rows()] == ["event.created"]
    # And the API keeps working once the fault clears.
    r = await quiet_client.patch(f"/v1/events/{ev['id']}", json={"name": "sticks"}, headers=tok)
    assert r.status_code == 200 and r.json()["name"] == "sticks"


async def test_commit_failure_after_recording_drops_both(quiet_client):
    """A commit that fails after the activity row was flushed loses the row *and* the change
    together, and the client is told so: the request transaction commits before the response
    is sent, so a commit-time failure is a 500, never a 200 for a change that did not happen."""
    owner, ev = await _owner_and_event(quiet_client)
    tok = auth(owner["access_token"])

    def fail_commit(session):
        raise RuntimeError("PRIVATE simulated database failure")

    event.listen(Session, "before_commit", fail_commit)
    try:
        r = await quiet_client.patch(f"/v1/events/{ev['id']}", json={"name": "lost"}, headers=tok)
    finally:
        event.remove(Session, "before_commit", fail_commit)
    assert r.status_code == 500 and "PRIVATE" not in r.text
    assert r.headers["cache-control"] == "no-store" and len(r.headers["x-request-id"]) == 32
    async with SessionLocal() as db:
        assert await _event_name(db, ev["id"]) == ev["name"]
    assert [r.action for r in await _rows()] == ["event.created"]


# --- the writer refuses anything that could carry content ------------------------ #


async def test_writer_rejects_values_disguised_as_metadata(db_session):
    async with db_session.begin():
        base = dict(
            actor_id=None, target_type="lead", target_id=uuid.uuid4(), request_id="r1",
        )
        with pytest.raises(ValueError):
            await activity.record(db_session, action="lead.exfiltrated", **base)
        with pytest.raises(ValueError):
            await activity.record(
                db_session, action="lead.corrected", **{**base, "target_type": "attendee"}
            )
        with pytest.raises(ValueError):  # a value smuggled as a "field name"
            await activity.record(
                db_session, action="lead.corrected", changed_fields=["grace@example.com"], **base
            )
        with pytest.raises(ValueError):  # a value smuggled as a count
            await activity.record(
                db_session, action="lead.corrected", counts={"email": "grace@example.com"}, **base
            )
        with pytest.raises(ValueError):  # booleans and negatives are not counts
            await activity.record(db_session, action="lead.corrected", counts={"hot": True}, **base)
        with pytest.raises(ValueError):
            await activity.record(db_session, action="lead.corrected", counts={"n": -1}, **base)
        with pytest.raises(ValueError):  # free text is not a request id
            await activity.record(
                db_session, action="lead.corrected", **{**base, "request_id": "notes: PRIVATE"}
            )
        with pytest.raises(ValueError):
            await activity.record(
                db_session, action="lead.corrected", outcome="PRIVATE details", **base
            )
        with pytest.raises(ValueError):
            await activity.record(
                db_session, action="lead.corrected",
                changed_fields=[f"f{i}" for i in range(activity.MAX_CHANGED_FIELDS + 1)], **base,
            )
        row = await activity.record(
            db_session, action="lead.corrected", changed_fields=["notes", "email", "notes"],
            counts={"custom_values": 2}, **base,
        )
        assert row.changed_fields == ["email", "notes"] and row.counts == {"custom_values": 2}


# --- request ids ------------------------------------------------------------------ #


async def test_request_id_is_echoed_and_unsafe_values_are_replaced(client):
    r = await client.get("/health", headers={"X-Request-ID": "proxy-7f3a.01"})
    assert r.headers["x-request-id"] == "proxy-7f3a.01"
    r = await client.get("/health", headers={"X-Request-ID": "PRIVATE notes; drop table"})
    generated = r.headers["x-request-id"]
    assert generated != "PRIVATE notes; drop table" and len(generated) == 32
    r = await client.get("/health", headers={"X-Request-ID": "x" * 65})
    assert len(r.headers["x-request-id"]) == 32
    assert len((await client.get("/health")).headers["x-request-id"]) == 32


async def test_generated_request_id_lands_on_the_record(client):
    owner = await otp_login(client, "owner@example.com")
    r = await client.post(
        "/v1/events",
        json={"name": "E", "timezone": "UTC", "starts_at": "2026-05-04T09:00:00+00:00"},
        headers=auth(owner["access_token"]),
    )
    assert r.status_code == 201
    row = (await _rows("event.created"))[0]
    assert row.request_id == r.headers["x-request-id"]


# --- reading ----------------------------------------------------------------------- #


async def test_listing_is_admin_only_and_pages_without_gaps_or_repeats(client):
    owner, ev = await _owner_and_event(client)
    o = auth(owner["access_token"])
    member = await otp_login(client, "rep@example.com")
    assert (
        await client.get("/v1/admin-activity", headers=auth(member["access_token"]))
    ).status_code == 403
    for i in range(6):
        assert (
            await client.patch(f"/v1/events/{ev['id']}", json={"name": f"n{i}"}, headers=o)
        ).status_code == 200
    # 1 creation + 6 updates = 7 rows.
    seen: list[str] = []
    cursor = None
    pages = 0
    while True:
        params = {"limit": 3, **({"cursor": cursor} if cursor else {})}
        r = await client.get("/v1/admin-activity", params=params, headers=o)
        assert r.status_code == 200, r.text
        page = r.json()
        assert len(page["items"]) <= 3
        seen += [item["id"] for item in page["items"]]
        pages += 1
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert pages == 3 and len(seen) == 7 and len(set(seen)) == 7
    newest = (await client.get("/v1/admin-activity", params={"limit": 1}, headers=o)).json()
    assert newest["items"][0]["action"] == "event.updated"
    assert newest["items"][0]["changed_fields"] == ["name"]
    assert set(newest["items"][0]) == {
        "id", "occurred_at", "actor_id", "action", "target_type", "target_id", "request_id",
        "changed_fields", "outcome", "counts",
    }


async def test_listing_rejects_bad_paging(client):
    owner = await otp_login(client, "owner@example.com")
    o = auth(owner["access_token"])
    for limit in (101, 0):
        r = await client.get("/v1/admin-activity", params={"limit": limit}, headers=o)
        assert r.status_code == 422, (limit, r.text)
    for bad in ("nope", "PRIVATE|zzz", "MjAyNi0wMS0wMVQwMDowMDowMHxub3QtYS11dWlk"):
        r = await client.get("/v1/admin-activity", params={"cursor": bad}, headers=o)
        assert r.status_code == 422, (bad, r.text)


async def test_equal_timestamps_page_by_id(db_session):
    stamp = now()
    async with db_session.begin():
        for _ in range(5):
            db_session.add(
                AdminActivity(
                    occurred_at=stamp, actor_id=None, action="event.updated",
                    target_type="event", target_id=uuid.uuid4(), changed_fields=["name"],
                    outcome="succeeded", counts={},
                )
            )
    async with SessionLocal() as db:
        first, cursor = await activity.list_activity(db, limit=2)
        second, cursor2 = await activity.list_activity(db, limit=2, cursor=cursor)
        third, cursor3 = await activity.list_activity(db, limit=2, cursor=cursor2)
    ids = [r.id for r in first + second + third]
    assert len(ids) == 5 and len(set(ids)) == 5 and cursor3 is None
    assert ids == sorted(ids, reverse=True)


# --- retention --------------------------------------------------------------------- #


async def test_expiry_removes_old_rows_in_bounded_batches(db_session):
    old = now() - timedelta(days=91)
    async with db_session.begin():
        for age in (old, old, old, now() - timedelta(days=89)):
            db_session.add(
                AdminActivity(
                    occurred_at=age, actor_id=None, action="event.updated", target_type="event",
                    target_id=uuid.uuid4(), changed_fields=[], outcome="succeeded", counts={},
                )
            )
    async with SessionLocal.begin() as db:
        assert await activity.expire_activity(db, retention_days=90, batch_size=2) == 2
    async with SessionLocal.begin() as db:
        assert await activity.expire_activity(db, retention_days=90, batch_size=2) == 1
    async with SessionLocal.begin() as db:
        assert await activity.expire_activity(db, retention_days=90, batch_size=2) == 0
    rows = await _rows()
    assert len(rows) == 1 and rows[0].occurred_at > old


async def test_worker_sweep_drains_a_backlog_in_several_batches(db_session, monkeypatch):
    """Retention must converge: one run clears more than one batch, and stops when caught up."""
    from app import worker

    monkeypatch.setattr(worker, "ACTIVITY_EXPIRY_BATCH", 2)
    monkeypatch.setattr(worker, "ACTIVITY_EXPIRY_MAX_BATCHES", 10)
    async with db_session.begin():
        for _ in range(7):
            db_session.add(
                AdminActivity(
                    occurred_at=now() - timedelta(days=91), actor_id=None,
                    action="event.updated", target_type="event", target_id=uuid.uuid4(),
                    changed_fields=[], outcome="succeeded", counts={},
                )
            )
    assert await worker.sweep_admin_activity({}) == 7
    assert await _rows() == []
    # The per-run cap still bounds a single sweep.
    monkeypatch.setattr(worker, "ACTIVITY_EXPIRY_MAX_BATCHES", 2)
    async with db_session.begin():
        for _ in range(5):
            db_session.add(
                AdminActivity(
                    occurred_at=now() - timedelta(days=91), actor_id=None,
                    action="event.updated", target_type="event", target_id=uuid.uuid4(),
                    changed_fields=[], outcome="succeeded", counts={},
                )
            )
    assert await worker.sweep_admin_activity({}) == 4
    assert len(await _rows()) == 1


async def test_worker_sweep_uses_the_configured_retention(db_session, monkeypatch):
    from app.config import settings
    from app.worker import sweep_admin_activity

    monkeypatch.setattr(settings, "admin_activity_retention_days", 7)
    async with db_session.begin():
        for days in (8, 6):
            db_session.add(
                AdminActivity(
                    occurred_at=now() - timedelta(days=days), actor_id=None,
                    action="event.updated", target_type="event", target_id=uuid.uuid4(),
                    changed_fields=[], outcome="succeeded", counts={},
                )
            )
    assert await sweep_admin_activity({}) == 1
    assert len(await _rows()) == 1


def test_retention_must_be_positive():
    from pydantic import ValidationError

    from app.config import Settings

    with pytest.raises(ValidationError):
        Settings(_env_file=None, admin_activity_retention_days=0)
    assert (
        Settings(_env_file=None, admin_activity_retention_days=30).admin_activity_retention_days
        == 30
    )
