"""Owner/admin event management: edit, archive, status filter, and custom-field removal."""

import uuid

import pytest

from tests.helpers import auth, create_event, otp_login


async def _setup(client):
    owner = (await otp_login(client, "owner@example.com"))["access_token"]
    member = (await otp_login(client, "rep@example.com"))["access_token"]
    event = await create_event(client, owner)
    return owner, member, event


async def test_member_cannot_edit_event(client):
    _, member, event = await _setup(client)
    r = await client.patch(f"/v1/events/{event['id']}", json={"name": "X"}, headers=auth(member))
    assert r.status_code == 403


async def test_owner_edits_fields_and_validation(client):
    owner, _, event = await _setup(client)
    h = auth(owner)
    r = await client.patch(
        f"/v1/events/{event['id']}",
        json={"name": "RSAC 2026 (Booth 4)", "location": "Moscone", "leaderboard_enabled": False},
        headers=h,
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["name"] == "RSAC 2026 (Booth 4)"
    assert body["location"] == "Moscone"
    assert body["leaderboard_enabled"] is False
    assert body["timezone"] == "America/Los_Angeles"  # untouched
    fetched = (await client.get(f"/v1/events/{event['id']}", headers=h)).json()
    assert fetched["leaderboard_enabled"] is False
    bad_status = await client.patch(
        f"/v1/events/{event['id']}", json={"status": "bogus"}, headers=h
    )
    assert bad_status.status_code == 422
    bad_tz = await client.patch(
        f"/v1/events/{event['id']}", json={"timezone": "Mars/Olympus"}, headers=h
    )
    assert bad_tz.status_code == 422
    backwards = await client.patch(
        f"/v1/events/{event['id']}", json={"ends_at": "2026-05-01T09:00:00-07:00"}, headers=h
    )
    assert backwards.status_code == 422
    assert (
        await client.patch(f"/v1/events/{uuid.uuid4()}", json={"name": "x"}, headers=h)
    ).status_code == 404


async def test_patch_rejects_null_for_required_columns_and_naive_dates(client):
    owner, _, event = await _setup(client)
    h = auth(owner)
    for field in ("name", "timezone", "starts_at", "status", "leaderboard_enabled"):
        r = await client.patch(f"/v1/events/{event['id']}", json={field: None}, headers=h)
        assert r.status_code == 422, (field, r.text)
    naive = await client.patch(
        f"/v1/events/{event['id']}", json={"starts_at": "2026-05-04T09:00:00"}, headers=h
    )
    assert naive.status_code == 422
    # Nullable columns can be cleared.
    r = await client.patch(f"/v1/events/{event['id']}", json={"location": None}, headers=h)
    assert r.status_code == 200 and r.json()["location"] is None
    too_long = await client.patch(
        f"/v1/events/{event['id']}", json={"location": "x" * 201}, headers=h
    )
    assert too_long.status_code == 422


async def test_re_adding_a_removed_field_key_restores_it(client):
    owner, _, event = await _setup(client)
    h = auth(owner)
    url = f"/v1/events/{event['id']}/custom-fields"
    first = (
        await client.post(url, json={"key": "k", "label": "K", "field_type": "text"}, headers=h)
    ).json()
    dup = await client.post(url, json={"key": "k", "label": "K2", "field_type": "text"}, headers=h)
    assert dup.status_code == 409
    assert (await client.delete(f"{url}/{first['id']}", headers=h)).status_code == 204
    again = await client.post(
        url, json={"key": "k", "label": "K again", "field_type": "text"}, headers=h
    )
    assert again.status_code == 201, again.text
    assert again.json()["id"] == first["id"]  # same row, restored
    assert again.json()["label"] == "K again"
    detail = (await client.get(f"/v1/events/{event['id']}", headers=h)).json()
    assert [f["key"] for f in detail["custom_fields"]] == ["k"]


@pytest.mark.parametrize(
    "changes",
    [
        {"field_type": "text"},
        {"scope": "event"},
        {"options": ["New choice"]},
    ],
)
async def test_restoring_field_cannot_reinterpret_historical_answers(client, changes):
    owner, _, event = await _setup(client)
    h = auth(owner)
    url = f"/v1/events/{event['id']}/custom-fields"
    definition = {
        "key": "interest",
        "label": "Interest",
        "field_type": "single_select",
        "scope": "lead",
        "options": ["Platform"],
    }
    first = await client.post(url, json=definition, headers=h)
    assert first.status_code == 201, first.text
    assert (await client.delete(f"{url}/{first.json()['id']}", headers=h)).status_code == 204
    changed = await client.post(url, json={**definition, **changes}, headers=h)
    assert changed.status_code == 409, changed.text
    assert (await client.get(url, headers=h)).json() == []
    restored = await client.post(
        url, json={**definition, "options": ["Platform", "New choice"]}, headers=h
    )
    assert restored.status_code == 201, restored.text
    assert restored.json()["id"] == first.json()["id"]


async def test_concurrent_custom_field_creation_returns_conflict(client):
    import asyncio

    owner, _, event = await _setup(client)
    url = f"/v1/events/{event['id']}/custom-fields"
    definition = {"key": "interest", "label": "Interest", "field_type": "text"}
    responses = await asyncio.gather(
        client.post(url, json=definition, headers=auth(owner)),
        client.post(url, json=definition, headers=auth(owner)),
    )
    assert sorted(r.status_code for r in responses) == [201, 409]


async def test_lead_patch_keeps_values_of_removed_fields(client):
    owner, member, event = await _setup(client)
    h = auth(owner)
    url = f"/v1/events/{event['id']}/custom-fields"
    keep = (
        await client.post(url, json={"key": "old", "label": "Old", "field_type": "text"}, headers=h)
    ).json()
    live = (
        await client.post(url, json={"key": "new", "label": "New", "field_type": "text"}, headers=h)
    ).json()
    body = {
        "client_uuid": str(uuid.uuid4()),
        "captured_at": "2026-05-04T10:15:00-07:00",
        "source_type": "manual",
        "email": "lead@example.com",
        "last_name": "Lovelace",
        "company": "Analytical Engines",
        "custom_values": [{"field_id": keep["id"], "key": "old", "value": "history"}],
    }
    r = await client.post(
        f"/v1/events/{event['id']}/leads",
        json=body,
        headers={**auth(member), "Idempotency-Key": body["client_uuid"]},
    )
    lead_id = r.json()["id"]
    assert (await client.delete(f"{url}/{keep['id']}", headers=h)).status_code == 204
    r = await client.patch(
        f"/v1/leads/{lead_id}",
        json={"custom_values": [{"field_id": live["id"], "key": "new", "value": "fresh"}]},
        headers=auth(member),
    )
    assert r.status_code == 200, r.text
    values = {cv["key"]: cv["value"] for cv in r.json()["custom_values"]}
    assert values == {"old": "history", "new": "fresh"}


async def test_create_rejects_end_before_start(client):
    owner, _, _ = await _setup(client)
    r = await client.post(
        "/v1/events",
        json={
            "name": "Backwards",
            "timezone": "UTC",
            "starts_at": "2026-05-04T09:00:00Z",
            "ends_at": "2026-05-03T09:00:00Z",
        },
        headers=auth(owner),
    )
    assert r.status_code == 422


async def test_archive_and_status_filter(client):
    owner, member, event = await _setup(client)
    h = auth(owner)
    other = await create_event(client, owner, name="KubeCon 2026")
    r = await client.patch(f"/v1/events/{event['id']}", json={"status": "archived"}, headers=h)
    assert r.json()["status"] == "archived"
    active = (await client.get("/v1/events?status=active", headers=auth(member))).json()
    assert [e["id"] for e in active] == [other["id"]]
    archived = (await client.get("/v1/events?status=archived", headers=auth(member))).json()
    assert [e["id"] for e in archived] == [event["id"]]
    everything = (await client.get("/v1/events", headers=auth(member))).json()
    assert len(everything) == 2
    assert (await client.get("/v1/events?status=bogus", headers=h)).status_code == 422
    # Un-archive.
    r = await client.patch(f"/v1/events/{event['id']}", json={"status": "active"}, headers=h)
    assert r.json()["status"] == "active"


async def test_soft_deleted_field_leaves_form_but_offline_captures_still_sync(client):
    owner, member, event = await _setup(client)
    h = auth(owner)
    f = await client.post(
        f"/v1/events/{event['id']}/custom-fields",
        json={"key": "interest", "label": "Interest", "field_type": "text"},
        headers=h,
    )
    fid = f.json()["id"]
    member_delete = await client.delete(
        f"/v1/events/{event['id']}/custom-fields/{fid}", headers=auth(member)
    )
    assert member_delete.status_code == 403
    r = await client.delete(f"/v1/events/{event['id']}/custom-fields/{fid}", headers=h)
    assert r.status_code == 204
    detail = (await client.get(f"/v1/events/{event['id']}", headers=h)).json()
    assert detail["custom_fields"] == []
    # Second delete: already gone.
    again = await client.delete(f"/v1/events/{event['id']}/custom-fields/{fid}", headers=h)
    assert again.status_code == 404

    # A lead captured offline before the deletion still carries a value: it must sync, and the
    # value stays visible and exported (the field row and its history are kept).
    body = {
        "client_uuid": str(uuid.uuid4()),
        "captured_at": "2026-05-04T10:15:00-07:00",
        "source_type": "manual",
        "email": "lead@example.com",
        "last_name": "Lovelace",
        "company": "Analytical Engines",
        "custom_values": [{"field_id": fid, "key": "interest", "value": "Platform"}],
    }
    r = await client.post(
        f"/v1/events/{event['id']}/leads",
        json=body,
        headers={**auth(member), "Idempotency-Key": body["client_uuid"]},
    )
    assert r.status_code == 201, r.text
    lead_id = r.json()["id"]
    got = (await client.get(f"/v1/leads/{lead_id}", headers=auth(member))).json()
    assert got["custom_values"] == [{"field_id": fid, "key": "interest", "value": "Platform"}]
    exported = (await client.get(f"/v1/events/{event['id']}/export?format=json", headers=h)).json()
    assert exported["leads"][0]["custom_fields"] == {"interest": "Platform"}

    # A queued edit that still carries the removed field updates that answer (spec FORM-2):
    # the phone may still show the question until it refreshes, and the edit must not be lost.
    r = await client.patch(
        f"/v1/leads/{lead_id}",
        json={"custom_values": [{"field_id": fid, "key": "interest", "value": "x"}]},
        headers=auth(member),
    )
    assert r.status_code == 200, r.text
    assert r.json()["custom_values"] == [{"field_id": fid, "key": "interest", "value": "x"}]

    # A field id that never belonged to the event is still rejected on ingest.
    body["client_uuid"] = str(uuid.uuid4())
    body["email"] = "other@example.com"
    body["custom_values"] = [{"field_id": str(uuid.uuid4()), "key": "x", "value": "x"}]
    r = await client.post(
        f"/v1/events/{event['id']}/leads",
        json=body,
        headers={**auth(member), "Idempotency-Key": body["client_uuid"]},
    )
    assert r.status_code == 422
