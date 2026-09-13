"""Event configuration revisions and atomic duplication (spec EVT-2/EVT-3, PR 6)."""

import asyncio
import uuid

from sqlalchemy import func, select

from app.core import events as configuration
from app.database import SessionLocal
from app.models import AdminActivity, Event, EventCustomField, Lead
from tests.helpers import auth, create_event, otp_login


async def _owner_event(client):
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    ev = await create_event(client, tok)
    return auth(tok), tok, ev


async def _field(client, o, event_id, key, **over):
    body = {"key": key, "label": key.title(), "field_type": "text", **over}
    r = await client.post(f"/v1/events/{event_id}/custom-fields", json=body, headers=o)
    assert r.status_code == 201, r.text
    return r.json()


async def test_every_configuration_write_moves_the_revision(client):
    o, _, ev = await _owner_event(client)
    assert ev["configuration_revision"] == 1
    r = await client.patch(f"/v1/events/{ev['id']}", json={"name": "Renamed"}, headers=o)
    assert r.status_code == 200 and r.json()["configuration_revision"] == 2
    # A legacy caller without a precondition still moves it.
    field = await _field(client, o, ev["id"], "budget")
    assert (await client.get(f"/v1/events/{ev['id']}", headers=o)).json()[
        "configuration_revision"
    ] == 3
    r = await client.delete(f"/v1/events/{ev['id']}/custom-fields/{field['id']}", headers=o)
    assert r.status_code == 204
    assert (await client.get(f"/v1/events/{ev['id']}", headers=o)).json()[
        "configuration_revision"
    ] == 4
    # Restoring the retired field is a write too.
    await _field(client, o, ev["id"], "budget")
    assert (await client.get(f"/v1/events/{ev['id']}", headers=o)).json()[
        "configuration_revision"
    ] == 5
    # An empty PATCH changes nothing and moves nothing.
    r = await client.patch(f"/v1/events/{ev['id']}", json={}, headers=o)
    assert r.status_code == 200 and r.json()["configuration_revision"] == 5


async def test_a_stale_precondition_is_a_409_that_changes_nothing(client):
    o, _, ev = await _owner_event(client)
    r = await client.patch(
        f"/v1/events/{ev['id']}", json={"name": "Colleague", "expected_revision": 1}, headers=o
    )
    assert r.status_code == 200 and r.json()["configuration_revision"] == 2
    stale = await client.patch(
        f"/v1/events/{ev['id']}",
        json={"name": "Mine", "location": "X", "expected_revision": 1},
        headers=o,
    )
    assert stale.status_code == 409
    assert stale.json() == {"detail": "configuration_changed", "current_revision": 2}
    current = (await client.get(f"/v1/events/{ev['id']}", headers=o)).json()
    assert current["name"] == "Colleague" and current["location"] is None
    assert current["configuration_revision"] == 2
    # Field writes honor the same precondition, in body and query form.
    r = await client.post(
        f"/v1/events/{ev['id']}/custom-fields",
        json={"key": "k", "label": "K", "field_type": "text", "expected_revision": 1},
        headers=o,
    )
    assert r.status_code == 409 and r.json()["current_revision"] == 2
    field = await _field(client, o, ev["id"], "k", expected_revision=2)
    r = await client.delete(
        f"/v1/events/{ev['id']}/custom-fields/{field['id']}?expected_revision=2", headers=o
    )
    assert r.status_code == 409 and r.json()["current_revision"] == 3
    r = await client.delete(
        f"/v1/events/{ev['id']}/custom-fields/{field['id']}?expected_revision=3", headers=o
    )
    assert r.status_code == 204
    async with SessionLocal() as db:
        fields = (await db.execute(select(func.count()).select_from(EventCustomField))).scalar_one()
    assert fields == 1
    # No activity row for any refused write.
    async with SessionLocal() as db:
        actions = [r.action for r in (await db.execute(select(AdminActivity))).scalars().all()]
    assert actions.count("event.updated") == 1 and actions.count("custom_field.created") == 1


async def test_concurrent_writers_at_one_revision_leave_one_winner(client):
    o, _, ev = await _owner_event(client)
    results = await asyncio.gather(
        client.patch(
            f"/v1/events/{ev['id']}", json={"name": "A", "expected_revision": 1}, headers=o
        ),
        client.patch(
            f"/v1/events/{ev['id']}", json={"location": "B", "expected_revision": 1}, headers=o
        ),
        client.post(
            f"/v1/events/{ev['id']}/custom-fields",
            json={"key": "c", "label": "C", "field_type": "text", "expected_revision": 1},
            headers=o,
        ),
    )
    codes = sorted(r.status_code for r in results)
    assert codes == [200, 409, 409] or codes == [201, 409, 409], codes
    current = (await client.get(f"/v1/events/{ev['id']}", headers=o)).json()
    assert current["configuration_revision"] == 2
    for r in results:
        if r.status_code == 409:
            assert r.json()["current_revision"] == 2


async def test_duplicate_copies_setup_only_with_new_ids(client):
    o, tok, ev = await _owner_event(client)
    r = await client.patch(
        f"/v1/events/{ev['id']}",
        json={
            "location": "Moscone",
            "description": "Booth 4",
            "campaign_name": "RSAC-26",
            "leaderboard_enabled": False,
        },
        headers=o,
    )
    assert r.status_code == 200
    kept = await _field(
        client,
        o,
        ev["id"],
        "interest",
        field_type="single_select",
        options=["A", "B"],
        required=True,
        sort_order=2,
    )
    retired = await _field(client, o, ev["id"], "old", sort_order=1)
    assert (
        await client.delete(f"/v1/events/{ev['id']}/custom-fields/{retired['id']}", headers=o)
    ).status_code == 204
    # A lead exists on the source; it must not travel.
    body = {
        "client_uuid": str(uuid.uuid4()),
        "captured_at": "2026-05-04T10:15:00-07:00",
        "source_type": "manual",
        "email": "ada@example.com",
    }
    r = await client.post(
        f"/v1/events/{ev['id']}/leads",
        json=body,
        headers={**o, "Idempotency-Key": body["client_uuid"]},
    )
    assert r.status_code == 201
    source = (await client.get(f"/v1/events/{ev['id']}", headers=o)).json()
    assert source["configuration_revision"] == 5

    r = await client.post(
        f"/v1/events/{ev['id']}/duplicate",
        json={
            "source_revision": 5,
            "name": "RSAC 2027",
            "starts_at": "2027-05-03",
            "ends_at": "2027-05-05",
        },
        headers={**o, "X-Request-ID": "dup-1"},
    )
    assert r.status_code == 201, r.text
    copy = r.json()
    assert copy["id"] != ev["id"] and copy["name"] == "RSAC 2027"
    assert copy["starts_at"] == "2027-05-03" and copy["ends_at"] == "2027-05-05"
    assert copy["timezone"] == source["timezone"] and copy["location"] == "Moscone"
    assert copy["description"] == "Booth 4" and copy["leaderboard_enabled"] is False
    assert copy["campaign_name"] is None  # cleared by default
    assert copy["status"] == "active" and copy["configuration_revision"] == 1
    assert [f["key"] for f in copy["custom_fields"]] == ["interest"]  # retired field not copied
    field = copy["custom_fields"][0]
    assert (
        field["id"] != kept["id"] and field["options"] == ["A", "B"] and field["required"] is True
    )
    assert field["sort_order"] == 2 and field["field_type"] == "single_select"
    async with SessionLocal() as db:
        leads = (
            await db.execute(
                select(func.count()).select_from(Lead).where(Lead.event_id == uuid.UUID(copy["id"]))
            )
        ).scalar_one()
        new = (
            await db.execute(select(Event).where(Event.id == uuid.UUID(copy["id"])))
        ).scalar_one()
        row = (
            await db.execute(
                select(AdminActivity).where(AdminActivity.action == "event.duplicated")
            )
        ).scalar_one()
    assert leads == 0
    me = (await client.get("/v1/me", headers=o)).json()["id"]
    assert str(new.created_by) == me and new.consent_basis == "legitimate_interest"
    assert str(row.target_id) == copy["id"] and row.counts == {"custom_fields": 1}
    assert row.request_id == "dup-1"
    # The source is untouched, including its revision.
    again = (await client.get(f"/v1/events/{ev['id']}", headers=o)).json()
    assert again["configuration_revision"] == 5 and again["campaign_name"] == "RSAC-26"
    # A supplied campaign name and time zone are honored; a stale source revision is refused.
    r = await client.post(
        f"/v1/events/{ev['id']}/duplicate",
        json={
            "source_revision": 5,
            "name": "Tokyo",
            "starts_at": "2027-06-01",
            "timezone": "Asia/Tokyo",
            "campaign_name": "TKO",
        },
        headers=o,
    )
    assert (
        r.status_code == 201
        and r.json()["timezone"] == "Asia/Tokyo"
        and r.json()["campaign_name"] == "TKO"
    )
    r = await client.post(
        f"/v1/events/{ev['id']}/duplicate",
        json={"source_revision": 4, "name": "Stale", "starts_at": "2027-06-01"},
        headers=o,
    )
    assert r.status_code == 409 and r.json()["current_revision"] == 5
    async with SessionLocal() as db:
        count = (await db.execute(select(func.count()).select_from(Event))).scalar_one()
    assert count == 3


async def test_duplicate_is_all_or_nothing_and_validates_its_inputs(client, monkeypatch):
    o, _, ev = await _owner_event(client)
    await _field(client, o, ev["id"], "one")
    await _field(client, o, ev["id"], "two")
    # A failure while copying the second field rolls the new event back completely.
    original = configuration.active_fields

    async def failing(db, event_id):
        fields = await original(db, event_id)
        fields[1].label = (
            "x" * 500
        )  # exceeds the column: the flush fails after the event row exists
        return fields

    monkeypatch.setattr(configuration, "active_fields", failing)
    import httpx

    from app.main import app

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test"
    ) as quiet:
        r = await quiet.post(
            f"/v1/events/{ev['id']}/duplicate",
            json={"source_revision": 3, "name": "Broken", "starts_at": "2027-01-01"},
            headers=o,
        )
    assert r.status_code == 500
    monkeypatch.undo()
    async with SessionLocal() as db:
        count = (await db.execute(select(func.count()).select_from(Event))).scalar_one()
        fields = (await db.execute(select(func.count()).select_from(EventCustomField))).scalar_one()
    assert count == 1 and fields == 2
    # Validation: dates and name are required and reviewed; the end cannot precede the start.
    for body in (
        {"source_revision": 3, "starts_at": "2027-01-01"},
        {"source_revision": 3, "name": "N"},
        {"source_revision": 3, "name": "N", "starts_at": "2027-01-05", "ends_at": "2027-01-01"},
        {"source_revision": 3, "name": "N", "starts_at": "2027-01-01", "timezone": "Mars/Olympus"},
        {"source_revision": 0, "name": "N", "starts_at": "2027-01-01"},
    ):
        r = await client.post(f"/v1/events/{ev['id']}/duplicate", json=body, headers=o)
        assert r.status_code == 422, (body, r.text)
    member = auth((await otp_login(client, "rep@example.com"))["access_token"])
    r = await client.post(
        f"/v1/events/{ev['id']}/duplicate",
        json={"source_revision": 3, "name": "N", "starts_at": "2027-01-01"},
        headers=member,
    )
    assert r.status_code == 403
    r = await client.post(
        f"/v1/events/{uuid.uuid4()}/duplicate",
        json={"source_revision": 1, "name": "N", "starts_at": "2027-01-01"},
        headers=o,
    )
    assert r.status_code == 404
