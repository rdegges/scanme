"""Administration activity (spec AUDIT-1, PR 2) — the cases the first pass left open.

Multi-effect requests, zero/empty counts, photo deletion, a non-admin actor, the read side's
authentication negatives, paging across a deleted or expired cursor row, retention's blast
radius, the (occurred_at, id) tie one transaction creates, the table's shape, and migration
0012's round trip.
"""

import base64
import importlib
import os
import uuid
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app.config import settings
from app.core import activity
from app.core.security import now
from app.database import SessionLocal
from app.models import AdminActivity
from tests.helpers import auth, create_event, otp_login
from tests.test_admin_activity import _dump, _ingest, _lead, _rows
from tests.test_web_auth import ORIGIN, signed_out, web_login

# --- fixtures / helpers -------------------------------------------------------- #


@pytest.fixture
async def portal(monkeypatch):
    """A browser client against the management portal (needed to create web_session rows)."""
    from app.main import app

    monkeypatch.setattr(settings, "admin_portal_enabled", True)
    monkeypatch.setattr(settings, "admin_base_url", ORIGIN)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as c:
        yield c


async def _me(client, token) -> str:
    return (await client.get("/v1/me", headers=auth(token))).json()["id"]


async def _owner_and_event(client, name="RSAC 2026"):
    owner = await otp_login(client, "owner@example.com")
    return owner, await create_event(client, owner["access_token"], name)


async def _ingest_photo(client, token, event_id):
    """Photo leads own a capture_image row; the key must be namespaced under the caller."""
    key = f"{await _me(client, token)}/{uuid.uuid4()}.jpg"
    body = {
        "client_uuid": str(uuid.uuid4()),
        "captured_at": "2026-05-04T10:15:00-07:00",
        "source_type": "photo",
        "image_object_key": key,
    }
    r = await client.post(
        f"/v1/events/{event_id}/leads",
        json=body,
        headers={**auth(token), "Idempotency-Key": body["client_uuid"]},
    )
    assert r.status_code == 201, r.text
    return r.json()["id"], key


def _add_row(session, *, occurred_at, action="event.updated"):
    row = AdminActivity(
        occurred_at=occurred_at,
        actor_id=None,
        action=action,
        target_type="event",
        target_id=uuid.uuid4(),
        request_id=None,
        changed_fields=[],
        outcome="succeeded",
        counts={},
    )
    session.add(row)
    return row


def _cursor(stamp, ident) -> str:
    raw = f"{stamp}|{ident}".encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


# --- one request, several effects ------------------------------------------------ #


async def test_one_patch_that_promotes_and_deactivates_records_both_effects(client):
    """A single PATCH can carry two independent effects; AUDIT-1 wants one row per effect,
    each with its own counts, and neither may swallow the other."""
    owner = await otp_login(client, "owner@example.com")
    alice = await otp_login(client, "alice@example.com")
    o = auth(owner["access_token"])
    alice_id = await _me(client, alice["access_token"])

    r = await client.patch(
        f"/v1/users/{alice_id}",
        json={"role": "admin", "disabled": True},
        headers={**o, "X-Request-ID": "combo-1"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["role"] == "admin" and r.json()["disabled_at"] is not None

    rows = await _rows()
    by_action = {row.action: row for row in rows}
    assert sorted(by_action) == ["user.deactivated", "user.role_changed"]
    assert len(rows) == 2  # exactly two: no duplicate, no swallowed effect
    for row in rows:
        assert str(row.target_id) == alice_id and row.target_type == "user"
        assert row.request_id == "combo-1" and row.outcome == "succeeded"
    assert by_action["user.role_changed"].changed_fields == ["role"]
    assert by_action["user.role_changed"].counts == {}
    assert by_action["user.deactivated"].changed_fields == ["disabled_at"]
    assert by_action["user.deactivated"].counts == {
        "web_sessions_revoked": 0,
        "refresh_tokens_revoked": 1,
    }
    # The promoted-then-deactivated account really is locked out (the record is not a fiction).
    assert (
        await client.get("/v1/me", headers=auth(alice["access_token"]))
    ).status_code == 401


async def test_rows_written_by_one_request_order_by_statement_time(client):
    """`occurred_at` is the database's statement clock, so two rows from one request are
    stamped in the order the code recorded them (role first, then deactivation) and the
    newest-first page shows the deactivation first."""
    owner = await otp_login(client, "owner@example.com")
    alice = await otp_login(client, "alice@example.com")
    o = auth(owner["access_token"])
    alice_id = await _me(client, alice["access_token"])
    assert (
        await client.patch(
            f"/v1/users/{alice_id}", json={"role": "admin", "disabled": True}, headers=o
        )
    ).status_code == 200

    page = (await client.get("/v1/admin-activity", params={"limit": 10}, headers=o)).json()
    assert len(page["items"]) == 2
    first, second = page["items"]
    assert (first["action"], second["action"]) == ("user.deactivated", "user.role_changed")
    assert first["occurred_at"] > second["occurred_at"]


async def test_deactivation_counts_the_sessions_and_tokens_it_actually_revoked(client, portal):
    """The existing suite only ever observes `web_sessions_revoked: 0`; this drives a real
    browser session first so a hard-coded zero would fail."""
    owner = await otp_login(client, "owner@example.com")
    alice = await otp_login(client, "alice@example.com")
    o = auth(owner["access_token"])
    alice_id = await _me(client, alice["access_token"])
    assert (
        await client.patch(f"/v1/users/{alice_id}", json={"role": "admin"}, headers=o)
    ).status_code == 200
    assert (await web_login(portal, "alice@example.com")).status_code == 303
    assert (await portal.get("/admin/")).status_code == 200

    assert (
        await client.patch(f"/v1/users/{alice_id}", json={"disabled": True}, headers=o)
    ).status_code == 200
    row = (await _rows("user.deactivated"))[0]
    assert row.counts == {"web_sessions_revoked": 1, "refresh_tokens_revoked": 1}
    # The count describes something that happened: the browser session is really gone.
    assert signed_out(await portal.get("/admin/"))


async def test_ownership_transfer_is_recorded_once_against_the_new_owner(client):
    """A transfer changes two users' roles. AUDIT-1 wants it as one transfer row naming the new
    owner, not a pair of role changes and not a row about the demoted actor."""
    owner = await otp_login(client, "owner@example.com")
    alice = await otp_login(client, "alice@example.com")
    o = auth(owner["access_token"])
    owner_id = await _me(client, owner["access_token"])
    alice_id = await _me(client, alice["access_token"])

    assert (
        await client.patch(f"/v1/users/{alice_id}", json={"role": "owner"}, headers=o)
    ).status_code == 200
    rows = await _rows()
    assert [r.action for r in rows] == ["user.ownership_transferred"]
    assert str(rows[0].target_id) == alice_id
    assert rows[0].changed_fields == ["role"] and rows[0].counts == {}
    assert str(rows[0].actor_id) == owner_id
    # The demotion of the previous owner leaves no separate row of its own.
    assert not [r for r in rows if str(r.target_id) == owner_id]


# --- counts at their boundaries --------------------------------------------------- #


async def test_export_of_an_event_with_no_leads_records_zero_counts(client):
    owner, ev = await _owner_and_event(client)
    tok = auth(owner["access_token"])
    assert (
        await client.get(f"/v1/events/{ev['id']}/export?format=csv", headers=tok)
    ).status_code == 200
    assert (
        await client.get(f"/v1/events/{ev['id']}/export?format=json", headers=tok)
    ).status_code == 200
    assert (await _rows("export.csv_generated"))[0].counts == {"leads": 0, "rows": 0}
    assert (await _rows("export.json_generated"))[0].counts == {"leads": 0}


async def test_export_row_count_tracks_the_email_gate_not_the_lead_count(client):
    """`rows` is the Marketo CSV's exportable subset; with no e-mailed lead it must be 0 while
    `leads` stays 2 (a count that just echoed `leads` would pass the existing suite)."""
    owner, ev = await _owner_and_event(client)
    tok = owner["access_token"]
    await _ingest(client, tok, ev["id"], _lead(email=None, first_name="A", last_name="One"))
    await _ingest(client, tok, ev["id"], _lead(email=None, first_name="B", last_name="Two"))
    assert (
        await client.get(f"/v1/events/{ev['id']}/export?format=csv", headers=auth(tok))
    ).status_code == 200
    assert (await _rows("export.csv_generated"))[0].counts == {"leads": 2, "rows": 0}


async def test_patch_lead_with_only_custom_values_records_the_count(client):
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
            "custom_values": [
                {"field_id": field.json()["id"], "key": "interest", "value": "PRIVATE answer"}
            ]
        },
        headers=tok,
    )
    assert r.status_code == 200, r.text
    row = (await _rows("lead.corrected"))[0]
    assert row.changed_fields == ["custom_values"]
    assert row.counts == {"custom_values": 1}
    assert "PRIVATE" not in _dump(row)


async def test_patch_lead_with_an_empty_custom_values_list_records_zero(client):
    """Clearing every answer is a real correction: the row says so with a zero count, not by
    omitting the field. Sending an empty list to a lead that has no answers changes nothing and
    records nothing."""
    owner, ev = await _owner_and_event(client)
    tok = auth(owner["access_token"])
    lead = await _ingest(client, owner["access_token"], ev["id"], _lead())
    r = await client.patch(f"/v1/leads/{lead['id']}", json={"custom_values": []}, headers=tok)
    assert r.status_code == 200, r.text
    assert await _rows("lead.corrected") == []
    field = await client.post(
        f"/v1/events/{ev['id']}/custom-fields",
        json={"key": "interest", "label": "Interest", "field_type": "text"},
        headers=tok,
    )
    r = await client.patch(
        f"/v1/leads/{lead['id']}",
        json={"custom_values": [{"field_id": field.json()["id"], "key": "interest", "value": "x"}]},
        headers=tok,
    )
    assert r.status_code == 200, r.text
    r = await client.patch(f"/v1/leads/{lead['id']}", json={"custom_values": []}, headers=tok)
    assert r.status_code == 200, r.text
    row = (await _rows("lead.corrected"))[-1]
    assert row.changed_fields == ["custom_values"]
    assert row.counts == {"custom_values": 0}


async def test_deleting_a_lead_with_a_photo_schedules_one_photo(client):
    owner, ev = await _owner_and_event(client)
    tok = auth(owner["access_token"])
    lead_id, key = await _ingest_photo(client, owner["access_token"], ev["id"])
    assert (await client.delete(f"/v1/leads/{lead_id}", headers=tok)).status_code == 204
    row = (await _rows("lead.deleted"))[0]
    assert row.counts == {"photos_scheduled_for_deletion": 1}
    assert str(row.target_id) == lead_id
    # The raw image key is never in the record (AUDIT-1), even though the delete used it.
    assert key not in _dump(row) and key.split("/")[-1] not in _dump(row)
    # And the photo really was fenced for deletion, so the count is not decoration.
    async with SessionLocal() as db:
        fenced = (
            await db.execute(
                text("SELECT delete_after FROM capture_image WHERE object_key = :k"), {"k": key}
            )
        ).scalar_one()
    assert fenced is not None


# --- the read side ----------------------------------------------------------------- #


async def test_reading_the_log_is_not_itself_recorded(client):
    owner, _ = await _owner_and_event(client)
    o = auth(owner["access_token"])
    before = len(await _rows())
    for _ in range(3):
        assert (await client.get("/v1/admin-activity", headers=o)).status_code == 200
    assert len(await _rows()) == before


async def test_listing_refuses_a_deactivated_admin_and_an_anonymous_caller(client):
    owner = await otp_login(client, "owner@example.com")
    alice = await otp_login(client, "alice@example.com")
    o = auth(owner["access_token"])
    alice_id = await _me(client, alice["access_token"])
    assert (
        await client.patch(f"/v1/users/{alice_id}", json={"role": "admin"}, headers=o)
    ).status_code == 200
    assert (
        await client.get("/v1/admin-activity", headers=auth(alice["access_token"]))
    ).status_code == 200
    assert (
        await client.patch(f"/v1/users/{alice_id}", json={"disabled": True}, headers=o)
    ).status_code == 200

    revoked = await client.get("/v1/admin-activity", headers=auth(alice["access_token"]))
    assert revoked.status_code == 401
    assert revoked.json()["detail"] == "account_disabled"
    anonymous = await client.get("/v1/admin-activity")
    assert anonymous.status_code in {401, 403}
    assert "items" not in anonymous.text
    garbage = await client.get("/v1/admin-activity", headers={"Authorization": "Bearer nope"})
    assert garbage.status_code == 401


async def test_paging_continues_when_the_cursor_row_was_deleted(db_session):
    """The cursor is a position, not a row reference: losing the row it names must not skip or
    repeat what is behind it."""
    base = now() - timedelta(hours=1)
    async with db_session.begin():
        rows = [_add_row(db_session, occurred_at=base + timedelta(minutes=i)) for i in range(5)]
    newest_first = [r.id for r in reversed(rows)]

    async with SessionLocal() as db:
        page, cursor = await activity.list_activity(db, limit=2)
    assert [r.id for r in page] == newest_first[:2] and cursor is not None

    async with SessionLocal.begin() as db:  # the row the cursor names disappears
        await db.execute(text("DELETE FROM admin_activity WHERE id = :i"), {"i": page[1].id})

    async with SessionLocal() as db:
        rest, cursor2 = await activity.list_activity(db, limit=2, cursor=cursor)
        assert [r.id for r in rest] == newest_first[2:4]
        tail, cursor3 = await activity.list_activity(db, limit=2, cursor=cursor2)
    assert [r.id for r in tail] == newest_first[4:] and cursor3 is None


async def test_cursor_survives_retention_deleting_everything_behind_it(db_session):
    async with db_session.begin():
        for days in (1, 2, 3, 91, 92, 93):
            _add_row(db_session, occurred_at=now() - timedelta(days=days))

    async with SessionLocal() as db:
        page, cursor = await activity.list_activity(db, limit=4)
    assert len(page) == 4 and cursor is not None

    async with SessionLocal.begin() as db:
        assert await activity.expire_activity(db, retention_days=90) == 3
    async with SessionLocal() as db:  # the cursor row itself was expired
        rest, cursor2 = await activity.list_activity(db, limit=4, cursor=cursor)
    assert rest == [] and cursor2 is None


async def test_hostile_and_extreme_cursors_never_crash_the_endpoint(client):
    owner, _ = await _owner_and_event(client)
    o = auth(owner["access_token"])
    bad = [
        "",
        "=",
        "!!!!",
        _cursor("2026-01-01T00:00:00+00:00", "not-a-uuid"),
        _cursor("not-a-time", uuid.uuid4()),
        _cursor("2026-01-01T00:00:00+00:00", ""),
        base64.urlsafe_b64encode(b"\xff\xfe|x").decode().rstrip("="),
        base64.urlsafe_b64encode(b"2026-01-01T00:00:00+00:00").decode().rstrip("="),
        "A" * 256,
    ]
    for cursor in bad:
        r = await client.get("/v1/admin-activity", params={"cursor": cursor}, headers=o)
        assert r.status_code == 422, (cursor, r.status_code, r.text)
    assert (
        await client.get("/v1/admin-activity", params={"cursor": "A" * 257}, headers=o)
    ).status_code == 422
    # A well-formed cursor from the far future is a legal position, not an error.
    future = await client.get(
        "/v1/admin-activity",
        params={"cursor": _cursor("9999-12-31T23:59:59+00:00", uuid.uuid4())},
        headers=o,
    )
    assert future.status_code == 200, future.text
    assert len(future.json()["items"]) == 1  # the event creation


# --- retention blast radius --------------------------------------------------------- #


_OTHER_TABLES = (
    "lead_custom_value",
    "lead",
    "event_custom_field",
    "event",
    "idempotency_key",
    "extraction_job",
    "capture_image",
    "refresh_token",
    "auth_request",
    "web_session",
    "app_user",
)


async def test_expiry_touches_no_other_table(client, portal):
    """AUDIT-1: image tombstones and cleanup records have their own lifecycle and must not
    expire with the activity history. Every neighbour table is populated first, so an
    over-broad delete cannot pass unnoticed."""
    owner, ev = await _owner_and_event(client)
    o = auth(owner["access_token"])
    alice = await otp_login(client, "alice@example.com")
    alice_id = await _me(client, alice["access_token"])
    assert (
        await client.patch(f"/v1/users/{alice_id}", json={"role": "admin"}, headers=o)
    ).status_code == 200
    assert (await web_login(portal, "alice@example.com")).status_code == 303
    field = await client.post(
        f"/v1/events/{ev['id']}/custom-fields",
        json={"key": "interest", "label": "Interest", "field_type": "text"},
        headers=o,
    )
    assert field.status_code == 201, field.text
    lead_id, key = await _ingest_photo(client, owner["access_token"], ev["id"])
    assert (
        await client.patch(
            f"/v1/leads/{lead_id}",
            json={
                "custom_values": [
                    {"field_id": field.json()["id"], "key": "interest", "value": "x"}
                ]
            },
            headers=o,
        )
    ).status_code == 200

    async def snapshot():
        async with SessionLocal() as db:
            return {
                t: (await db.execute(text(f"SELECT count(*) FROM {t}"))).scalar_one()
                for t in _OTHER_TABLES
            }

    before = await snapshot()
    assert all(before[t] > 0 for t in _OTHER_TABLES), before  # no vacuous pass

    async with SessionLocal.begin() as db:  # age every activity row past the window
        await db.execute(text("UPDATE admin_activity SET occurred_at = now() - interval '91 days'"))
    from app.worker import sweep_admin_activity

    swept = await sweep_admin_activity({})
    assert swept > 0 and await _rows() == []
    assert await snapshot() == before
    # The photo fence in particular is still there for the cleanup worker.
    async with SessionLocal() as db:
        assert (
            await db.execute(
                text("SELECT count(*) FROM capture_image WHERE object_key = :k"), {"k": key}
            )
        ).scalar_one() == 1


# --- the writer's remaining shapes --------------------------------------------------- #


async def test_writer_accepts_the_documented_optional_shapes(db_session):
    async with db_session.begin():
        row = await activity.record(
            db_session,
            actor_id=None,
            action="export.csv_generated",
            target_type="event",
            target_id=None,
            request_id=None,
            outcome="failed",
        )
        assert row.request_id is None and row.target_id is None
        assert row.changed_fields == [] and row.counts == {}
        assert row.outcome == "failed"  # the database CHECK allows the reserved outcomes
        rejected = await activity.record(
            db_session,
            actor_id=None,
            action="lead.deleted",
            target_type="lead",
            target_id=uuid.uuid4(),
            request_id="a" * 64,
            counts={"photos_scheduled_for_deletion": 0},
            outcome="rejected",
        )
        assert rejected.counts == {"photos_scheduled_for_deletion": 0}
    assert {r.outcome for r in await _rows()} == {"failed", "rejected"}


@pytest.mark.parametrize(
    "kwargs",
    [
        pytest.param({"changed_fields": ["Email"]}, id="uppercase-field"),
        pytest.param({"changed_fields": [""]}, id="empty-field"),
        pytest.param({"changed_fields": ["a" * 65]}, id="overlong-field"),
        pytest.param({"changed_fields": ["notes-2"]}, id="punctuated-field"),
        pytest.param({"changed_fields": ["9lives"]}, id="digit-led-field"),
        pytest.param({"counts": {"n": 1.5}}, id="float-count"),
        pytest.param({"counts": {"Rows": 1}}, id="uppercase-count-key"),
        pytest.param(
            {"counts": {f"k{i}": 1 for i in range(activity.MAX_COUNTS + 1)}}, id="too-many-counts"
        ),
        pytest.param({"request_id": "a" * 65}, id="overlong-request-id"),
        pytest.param({"request_id": ""}, id="empty-request-id"),
        pytest.param({"request_id": "has space"}, id="spaced-request-id"),
        pytest.param({"outcome": ""}, id="empty-outcome"),
        pytest.param({"action": "user.deleted"}, id="unknown-action"),
        pytest.param({"action": ""}, id="empty-action"),
        pytest.param({"target_type": ""}, id="empty-target-type"),
    ],
)
async def test_writer_rejects_every_shape_that_could_carry_content(db_session, kwargs):
    base = dict(
        actor_id=None,
        action="lead.corrected",
        target_type="lead",
        target_id=uuid.uuid4(),
        request_id="r1",
    )
    async with db_session.begin():
        with pytest.raises(ValueError):
            await activity.record(db_session, **{**base, **kwargs})
        assert not db_session.new  # nothing was staged for the transaction


async def test_the_table_has_no_free_text_column():
    """AUDIT-1 enforces content exclusion by shape: every column is an id, a timestamp, a
    bounded varchar, or JSONB the writer validates. A TEXT column would break that promise."""
    async with SessionLocal() as db:
        columns = {
            name: (dtype, length)
            for name, dtype, length in (
                await db.execute(
                    text(
                        "SELECT column_name, data_type, character_maximum_length "
                        "FROM information_schema.columns WHERE table_name = 'admin_activity'"
                    )
                )
            ).all()
        }
    assert set(columns) == {
        "id",
        "occurred_at",
        "actor_id",
        "action",
        "target_type",
        "target_id",
        "request_id",
        "changed_fields",
        "outcome",
        "counts",
    }
    assert not [n for n, (dtype, _) in columns.items() if dtype == "text"]
    assert columns["action"] == ("character varying", 64)
    assert columns["target_type"] == ("character varying", 32)
    assert columns["request_id"] == ("character varying", 64)
    assert columns["outcome"] == ("character varying", 16)


# --- request ids on the browser surface ---------------------------------------------- #


async def test_admin_pages_echo_a_request_id(portal):
    """The portal is mounted inside the same app, so it shares the middleware."""
    supplied = await portal.get("/admin/auth/sign-in", headers={"X-Request-ID": "portal.1"})
    assert supplied.status_code == 200
    assert supplied.headers["x-request-id"] == "portal.1"
    generated = await portal.get("/admin/auth/sign-in")
    assert len(generated.headers["x-request-id"]) == 32
    unsafe = await portal.get("/admin/auth/sign-in", headers={"X-Request-ID": "PRIVATE note!"})
    assert unsafe.headers["x-request-id"] != "PRIVATE note!"
    assert "PRIVATE" not in str(unsafe.headers)


async def test_the_disabled_portal_404_still_carries_a_request_id(client):
    """The boundary that hides the portal answers from inside the middleware, so an operator
    can still correlate the refusal."""
    disabled = await client.get("/admin/auth/sign-in", headers={"X-Request-ID": "probe.1"})
    assert disabled.status_code == 404
    assert disabled.headers["x-request-id"] == "probe.1"


# --- migration 0012 ------------------------------------------------------------------- #


async def test_migration_0012_round_trip_recreates_the_table_with_its_guards(client):
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    from tests.conftest import _TEST_DB

    owner, _ = await _owner_and_event(client)  # one real row to lose and get back
    assert [r.action for r in await _rows()] == ["event.created"]

    url = os.environ["ADMIN_DATABASE_URL"]
    assert url.endswith("/" + _TEST_DB)  # DDL only against the suite's disposable database
    engine = create_async_engine(url, poolclass=NullPool, connect_args={"statement_cache_size": 0})
    module = importlib.import_module("migrations.versions.0012_admin_activity")

    def migrate(connection, action):
        with Operations.context(MigrationContext.configure(connection)):
            action()

    async def regclass(conn):
        return (await conn.execute(text("SELECT to_regclass('admin_activity')"))).scalar_one()

    try:
        async with engine.connect() as conn:
            transaction = await conn.begin()
            try:
                await conn.run_sync(lambda c: migrate(c, module.downgrade))
                assert await regclass(conn) is None
                await conn.run_sync(lambda c: migrate(c, module.upgrade))
                assert await regclass(conn) is not None
                indexes = {
                    r[0]
                    for r in (
                        await conn.execute(
                            text(
                                "SELECT indexname FROM pg_indexes "
                                "WHERE tablename = 'admin_activity'"
                            )
                        )
                    ).all()
                }
                assert {"admin_activity_page", "admin_activity_target"} <= indexes
                # The history does not survive a downgrade; the table comes back empty.
                assert (
                    await conn.execute(text("SELECT count(*) FROM admin_activity"))
                ).scalar_one() == 0
                # The least-privilege app role can still write it (default privileges).
                for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                    assert (
                        await conn.execute(
                            text(
                                "SELECT has_table_privilege('scanme_app', 'admin_activity', :p)"
                            ),
                            {"p": privilege},
                        )
                    ).scalar_one() is True
                # Column defaults let a minimal insert stand on its own.
                await conn.execute(
                    text(
                        "INSERT INTO admin_activity (id, action, target_type, outcome) "
                        "VALUES (gen_random_uuid(), 'event.created', 'event', 'succeeded')"
                    )
                )
                stored = (
                    await conn.execute(
                        text("SELECT occurred_at, changed_fields, counts FROM admin_activity")
                    )
                ).one()
                assert stored.occurred_at is not None
                assert stored.changed_fields == [] and stored.counts == {}
                # And the database refuses an outcome the writer would have refused too.
                nested = await conn.begin_nested()
                with pytest.raises(Exception) as refused:
                    await conn.execute(
                        text(
                            "INSERT INTO admin_activity (id, action, target_type, outcome) "
                            "VALUES (gen_random_uuid(), 'event.created', 'event', 'leaked')"
                        )
                    )
                await nested.rollback()
                assert "check" in str(refused.value).lower()
            finally:
                await transaction.rollback()  # restores the original schema and data
    finally:
        await engine.dispose()

    assert [r.action for r in await _rows()] == ["event.created"]
    async with SessionLocal() as db:
        assert (
            await db.execute(select(func.count()).select_from(AdminActivity))
        ).scalar_one() == 1


# --- paging contract at its edges ------------------------------------------------------ #


async def test_an_empty_log_is_an_empty_page_not_an_error(client):
    owner = await otp_login(client, "owner@example.com")
    r = await client.get("/v1/admin-activity", headers=auth(owner["access_token"]))
    assert r.status_code == 200
    assert r.json() == {"items": [], "next_cursor": None}


async def test_a_row_count_that_is_an_exact_multiple_of_limit_has_no_trailing_page(db_session):
    """The classic keyset off-by-one: `limit + 1` probing must not hand out a cursor that
    leads to an empty page."""
    base = now() - timedelta(hours=1)
    async with db_session.begin():
        for i in range(6):
            _add_row(db_session, occurred_at=base + timedelta(minutes=i))

    seen: list[uuid.UUID] = []
    cursor, pages = None, 0
    async with SessionLocal() as db:
        while True:
            rows, cursor = await activity.list_activity(db, limit=3, cursor=cursor)
            assert rows, "a cursor was issued for a page with nothing on it"
            seen += [r.id for r in rows]
            pages += 1
            if cursor is None:
                break
    assert pages == 2 and len(set(seen)) == 6


async def test_limit_one_and_limit_one_hundred_are_both_accepted(client, db_session):
    owner = await otp_login(client, "owner@example.com")
    o = auth(owner["access_token"])
    base = now() - timedelta(hours=1)
    async with db_session.begin():
        for i in range(3):
            _add_row(db_session, occurred_at=base + timedelta(minutes=i))
    one = await client.get("/v1/admin-activity", params={"limit": 1}, headers=o)
    assert one.status_code == 200 and len(one.json()["items"]) == 1
    assert one.json()["next_cursor"] is not None
    hundred = await client.get("/v1/admin-activity", params={"limit": 100}, headers=o)
    assert hundred.status_code == 200 and len(hundred.json()["items"]) == 3
    assert hundred.json()["next_cursor"] is None


async def test_rows_added_after_the_first_page_do_not_duplicate_or_hide_older_rows(db_session):
    """Newest-first keyset paging must be stable against concurrent writes: a walk started
    before the new rows landed still sees each older row exactly once."""
    base = now() - timedelta(hours=1)
    async with db_session.begin():
        old = [_add_row(db_session, occurred_at=base + timedelta(minutes=i)) for i in range(4)]
    oldest_ids = {r.id for r in old}

    async with SessionLocal() as db:
        page, cursor = await activity.list_activity(db, limit=2)
    async with SessionLocal.begin() as db:
        for i in range(3):  # three newer rows arrive mid-walk
            _add_row(db, occurred_at=now() + timedelta(minutes=i))

    seen = [r.id for r in page]
    async with SessionLocal() as db:
        while cursor is not None:
            rows, cursor = await activity.list_activity(db, limit=2, cursor=cursor)
            seen += [r.id for r in rows]
    assert len(seen) == len(set(seen)) == 4  # no repeats, no phantom rows
    assert set(seen) == oldest_ids  # and nothing older was hidden


# --- capture is not administration ------------------------------------------------------ #


async def test_batch_capture_records_nothing(client):
    """The existing suite's "no row for ingest" check could not fail (it filtered on actions
    the writer does not allow). Proven here against the total row count instead."""
    owner, ev = await _owner_and_event(client)
    tok = owner["access_token"]
    before = {r.id for r in await _rows()}
    body = [_lead(email=f"batch{i}@example.com", client_uuid=str(uuid.uuid4())) for i in range(3)]
    r = await client.post(f"/v1/events/{ev['id']}/leads:batch", json=body, headers=auth(tok))
    assert r.status_code in {200, 201}, r.text
    single = await _ingest(client, tok, ev["id"], _lead(email="single@example.com"))
    assert single["id"]
    assert (
        await client.get(f"/v1/leads/{single['id']}/extraction", headers=auth(tok))
    ).status_code == 200
    assert {r.id for r in await _rows()} == before  # capture and reads add nothing


# --- concurrent retention --------------------------------------------------------------- #


async def test_two_overlapping_sweeps_delete_each_row_once(db_session):
    """The hourly worker can overlap itself (a slow run plus the next tick). `SKIP LOCKED`
    must give the two batches disjoint rows instead of deadlocking or double-counting."""
    import asyncio

    async with db_session.begin():
        for i in range(6):
            _add_row(db_session, occurred_at=now() - timedelta(days=91, minutes=i))

    async def sweep():
        async with SessionLocal.begin() as db:
            return await activity.expire_activity(db, retention_days=90, batch_size=3)

    deleted = await asyncio.wait_for(asyncio.gather(sweep(), sweep()), timeout=20)
    assert sum(deleted) == 6, deleted  # every row removed exactly once
    assert await _rows() == []


# --- the request id on an unhandled failure ---------------------------------------------- #


@pytest.fixture
async def quiet():
    from app.main import app

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


async def test_an_unhandled_500_response_carries_the_request_id(quiet):
    """The framework's own 500 is produced outside the request-ID middleware, so an
    application-level handler re-applies the ID (and no-store) exactly where an operator
    needs the correlation most."""
    owner, ev = await _owner_and_event(quiet)
    tok = auth(owner["access_token"])
    admin = create_async_engine(
        os.environ["ADMIN_DATABASE_URL"],
        poolclass=NullPool,
        connect_args={"statement_cache_size": 0},
    )
    try:
        async with admin.begin() as conn:
            await conn.execute(text("REVOKE INSERT ON admin_activity FROM scanme_app"))
        r = await quiet.patch(
            f"/v1/events/{ev['id']}",
            json={"name": "nope"},
            headers={**tok, "X-Request-ID": "trace-me"},
        )
    finally:
        async with admin.begin() as conn:
            await conn.execute(text("GRANT INSERT ON admin_activity TO scanme_app"))
        await admin.dispose()
    assert r.status_code == 500
    assert "permission" not in r.text.lower() and "admin_activity" not in r.text
    assert r.headers["x-request-id"] == "trace-me"
    assert r.headers["cache-control"] == "no-store"
    ok = await quiet.get("/health", headers={"X-Request-ID": "trace-me"})
    assert ok.headers["x-request-id"] == "trace-me"


# --- refusals on the write side leave no trace ------------------------------------------- #


async def test_refused_user_changes_leave_no_record(client):
    """Every refusal `patch_user` can reach: a missing target, an admin reaching for the owner,
    and an actor reaching for themselves. AUDIT-1 records effects, never attempts."""
    owner = await otp_login(client, "owner@example.com")
    alice = await otp_login(client, "alice@example.com")
    o = auth(owner["access_token"])
    a = auth(alice["access_token"])
    owner_id = await _me(client, owner["access_token"])
    alice_id = await _me(client, alice["access_token"])
    assert (
        await client.patch(f"/v1/users/{alice_id}", json={"role": "admin"}, headers=o)
    ).status_code == 200
    baseline = [r.action for r in await _rows()]
    assert baseline == ["user.role_changed"]

    refusals = [
        (await client.patch(f"/v1/users/{uuid.uuid4()}", json={"role": "admin"}, headers=o), 404),
        (await client.patch(f"/v1/users/{owner_id}", json={"role": "member"}, headers=a), 403),
        (await client.patch(f"/v1/users/{owner_id}", json={"disabled": True}, headers=a), 403),
        (await client.patch(f"/v1/users/{alice_id}", json={"role": "member"}, headers=a), 400),
    ]
    for response, expected in refusals:
        assert response.status_code == expected, response.text
    assert [r.action for r in await _rows()] == baseline


async def test_a_refused_second_effect_rolls_back_the_first_and_its_record(client):
    """`{role: owner, disabled: true}` transfers and then hits "the owner cannot be
    deactivated". Section 12's PR 2 rule is all-or-nothing: no transfer, no deactivation, and
    no activity row for the half that had already been applied in the transaction."""
    owner = await otp_login(client, "owner@example.com")
    alice = await otp_login(client, "alice@example.com")
    o = auth(owner["access_token"])
    owner_id = await _me(client, owner["access_token"])
    alice_id = await _me(client, alice["access_token"])

    r = await client.patch(
        f"/v1/users/{alice_id}", json={"role": "owner", "disabled": True}, headers=o
    )
    assert r.status_code == 400, r.text
    assert await _rows() == []
    async with SessionLocal() as db:
        roles = dict(
            (str(i), role)
            for i, role in (
                await db.execute(text("SELECT id, role FROM app_user"))
            ).all()
        )
    assert roles[owner_id] == "owner" and roles[alice_id] == "member"
    # The owner's own token still works, so nothing about the actor was half-applied either.
    assert (await client.get("/v1/users", headers=o)).status_code == 200


async def test_a_lost_ownership_transfer_race_records_nothing(client):
    """Two simultaneous transfers from one owner (two devices, a double tap). Whichever way
    the refusal lands, the loser must leave neither an owner change nor an activity row, and
    the deployment must still have exactly one owner."""
    import asyncio

    owner = await otp_login(client, "owner@example.com")
    alice = await otp_login(client, "alice@example.com")
    bob = await otp_login(client, "bob@example.com")
    o = auth(owner["access_token"])
    alice_id = await _me(client, alice["access_token"])
    bob_id = await _me(client, bob["access_token"])
    for user_id in (alice_id, bob_id):
        assert (
            await client.patch(f"/v1/users/{user_id}", json={"role": "admin"}, headers=o)
        ).status_code == 200

    from app.main import app

    async def transfer(target_id):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as c:
            return await c.patch(f"/v1/users/{target_id}", json={"role": "owner"}, headers=o)

    results = dict(
        zip(
            (alice_id, bob_id),
            await asyncio.wait_for(
                asyncio.gather(transfer(alice_id), transfer(bob_id)), timeout=30
            ),
            strict=True,
        )
    )
    codes = sorted(r.status_code for r in results.values())
    assert codes[0] == 200, [(k, v.status_code, v.text) for k, v in results.items()]
    assert codes[1] in {403, 409}, results[bob_id].text  # refused, however it is detected
    winner = [uid for uid, r in results.items() if r.status_code == 200][0]

    transfers = await _rows("user.ownership_transferred")
    assert len(transfers) == 1 and str(transfers[0].target_id) == winner
    async with SessionLocal() as db:
        owners = (
            await db.execute(text("SELECT id FROM app_user WHERE role = 'owner'"))
        ).scalars().all()
    assert [str(i) for i in owners] == [winner]


# --- the dependency without its middleware ------------------------------------------------ #


def test_get_request_id_stands_alone_when_the_middleware_is_absent():
    """`get_request_id` documents that a router mounted without the middleware still works."""
    from starlette.requests import Request

    from app.core.request_id import get_request_id

    def bare(headers):
        return Request({"type": "http", "method": "GET", "path": "/", "headers": headers})

    supplied = bare([(b"x-request-id", b"solo-1")])
    assert get_request_id(supplied) == "solo-1"
    assert supplied.state.request_id == "solo-1"
    assert get_request_id(supplied) == "solo-1"  # memoized, not re-generated

    unsafe = bare([(b"x-request-id", b"PRIVATE note; drop table")])
    assert get_request_id(unsafe) not in ("", "PRIVATE note; drop table")
    assert len(get_request_id(unsafe)) == 32

    absent = bare([])
    generated = get_request_id(absent)
    assert len(generated) == 32 and get_request_id(absent) == generated


async def test_refused_custom_field_definitions_leave_no_record(client):
    """The three shape guards in `add_custom_field` sit one line from the new
    `custom_field.created` recording; a rejected definition must not reach it."""
    owner, ev = await _owner_and_event(client)
    o = auth(owner["access_token"])
    baseline = [r.action for r in await _rows()]
    assert baseline == ["event.created"]

    refusals = [
        {"key": "a", "label": "A", "field_type": "colour"},
        {"key": "b", "label": "B", "field_type": "text", "scope": "company"},
        {"key": "c", "label": "C", "field_type": "single_select"},
    ]
    for body in refusals:
        r = await client.post(f"/v1/events/{ev['id']}/custom-fields", json=body, headers=o)
        assert r.status_code == 422, (body, r.text)
    assert [r.action for r in await _rows()] == baseline
    # A valid definition right after still records, so the guard is not just breaking the route.
    ok = await client.post(
        f"/v1/events/{ev['id']}/custom-fields",
        json={"key": "d", "label": "D", "field_type": "single_select", "options": ["x"]},
        headers=o,
    )
    assert ok.status_code == 201, ok.text
    assert [r.action for r in await _rows()] == baseline + ["custom_field.created"]


@pytest.mark.filterwarnings("error::FutureWarning")
@pytest.mark.parametrize(
    "cursor", ["", "../../etc/passwd", "<script>alert(1)</script>", "abc=", "a b", "ab+/"]
)
def test_decode_cursor_refuses_characters_outside_the_url_safe_alphabet(cursor):
    with pytest.raises(ValueError, match="invalid cursor"):
        activity.decode_cursor(cursor)


def test_every_cursor_encode_cursor_emits_decodes_back_to_its_row():
    # The alphabet check runs before the decode, so it must admit every cursor encode_cursor
    # emits: any timestamp, offset, and id. Seeded, so a failure reproduces.
    import random
    from datetime import UTC, datetime, timezone

    rng = random.Random(5062)
    zones = [UTC, timezone(timedelta(hours=5, minutes=30)), timezone(timedelta(hours=-11))]
    for _ in range(2000):
        row = AdminActivity(
            occurred_at=datetime(2026, 1, 1, tzinfo=rng.choice(zones))
            + timedelta(microseconds=rng.randrange(10**15)),
            id=uuid.UUID(int=rng.getrandbits(128)),
        )
        cursor = activity.encode_cursor(row)
        decoded = activity.decode_cursor(cursor)
        assert decoded == (row.occurred_at, row.id), cursor
        assert decoded[0].utcoffset() == row.occurred_at.utcoffset(), cursor
