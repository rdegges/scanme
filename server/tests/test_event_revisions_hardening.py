"""Event configuration revisions and duplication under pressure (spec EVT-2/EVT-3, PR 6).

`test_event_revisions.py` covers the happy paths and the single-conflict case. This file covers
what happens when many admins write at one revision, when a legacy phone writes under an open
portal form, when a write is refused for a reason other than the precondition, when duplication
races an edit, what duplication copies for every field type, and what the schema itself
guarantees for events that existed before migration 0015.
"""

import asyncio
import importlib
import os
import uuid

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app.database import SessionLocal
from app.models import AdminActivity, Event, EventCustomField
from tests.helpers import auth, create_event, otp_login

# The five supported question types plus the unused `event` scope (FORM-1), so duplication is
# proven for every definition shape the database can hold, not only the two the happy path uses.
FIELD_SPECS = [
    {"key": "notes_extra", "label": "Extra notes", "field_type": "text", "sort_order": 0},
    {
        "key": "seats",
        "label": "Seat count",
        "field_type": "number",
        "sort_order": 1,
        "required": True,
    },
    {
        "key": "interest",
        "label": "Café ☕ — 関心",
        "field_type": "single_select",
        "options": ["A", "B", "C"],
        "required": True,
        "sort_order": 2,
    },
    {
        "key": "stack",
        "label": "Stack",
        "field_type": "multi_select",
        "options": ["Go", "Rust", "Python"],
        "sort_order": 3,
    },
    {"key": "demo_done", "label": "Saw the demo", "field_type": "boolean", "sort_order": 4},
    {
        "key": "booth_wifi",
        "label": "Booth wifi",
        "field_type": "text",
        "scope": "event",
        "sort_order": 5,
    },
]
COMPARED = ("key", "label", "field_type", "options", "required", "scope", "sort_order")


async def _owner(client):
    return auth((await otp_login(client, "owner@example.com"))["access_token"])


async def _owner_event(client):
    o = await _owner(client)
    return o, await create_event(client, o["Authorization"].removeprefix("Bearer "))


async def _add_field(client, o, event_id, **body):
    body = {"label": body.get("key", "x").title(), "field_type": "text", **body}
    r = await client.post(f"/v1/events/{event_id}/custom-fields", json=body, headers=o)
    assert r.status_code == 201, r.text
    return r.json()


async def _detail(client, o, event_id):
    r = await client.get(f"/v1/events/{event_id}", headers=o)
    assert r.status_code == 200, r.text
    return r.json()


async def _snapshot(client, o, event_id):
    """What a portal form would show: the metadata under test plus the active question keys."""
    d = await _detail(client, o, event_id)
    return {
        "name": d["name"],
        "location": d["location"],
        "revision": d["configuration_revision"],
        "keys": sorted(f["key"] for f in d["custom_fields"]),
    }


async def _activity_actions():
    async with SessionLocal() as db:
        rows = (await db.execute(select(AdminActivity))).scalars().all()
    return sorted(r.action for r in rows)


# --- many writers at one revision ------------------------------------------------------ #


async def test_n_concurrent_writers_at_one_revision_leave_exactly_one_winner(client):
    """EVT-3's core promise, at N > 2 and across all three writer shapes.

    Six admins submit forms built from the same revision: two metadata edits, two question
    additions, two question retirements. Exactly one may take effect; the other five must be
    told the revision moved, and the event must end one revision ahead with exactly one of the
    six changes applied — never two, never a merge of parts."""
    o, ev = await _owner_event(client)
    event_id = ev["id"]
    doomed = [await _add_field(client, o, event_id, key=f"old{i}", sort_order=i) for i in (1, 2)]
    before = await _snapshot(client, o, event_id)
    rev = before["revision"]

    submissions = [
        client.patch(
            f"/v1/events/{event_id}", json={"name": "A", "expected_revision": rev}, headers=o
        ),
        client.patch(
            f"/v1/events/{event_id}", json={"location": "B", "expected_revision": rev}, headers=o
        ),
        client.post(
            f"/v1/events/{event_id}/custom-fields",
            json={"key": "new1", "label": "New 1", "field_type": "text", "expected_revision": rev},
            headers=o,
        ),
        client.post(
            f"/v1/events/{event_id}/custom-fields",
            json={"key": "new2", "label": "New 2", "field_type": "text", "expected_revision": rev},
            headers=o,
        ),
        client.delete(
            f"/v1/events/{event_id}/custom-fields/{doomed[0]['id']}?expected_revision={rev}",
            headers=o,
        ),
        client.delete(
            f"/v1/events/{event_id}/custom-fields/{doomed[1]['id']}?expected_revision={rev}",
            headers=o,
        ),
    ]
    results = await asyncio.gather(*submissions)

    winners = [i for i, r in enumerate(results) if r.status_code in (200, 201, 204)]
    assert len(winners) == 1, [(r.status_code, r.text) for r in results]
    for i, r in enumerate(results):
        if i not in winners:
            assert r.status_code == 409, (i, r.status_code, r.text)
            assert r.json() == {"detail": "configuration_changed", "current_revision": rev + 1}

    expected = dict(before, revision=rev + 1)
    effect = {
        0: lambda s: s.update(name="A"),
        1: lambda s: s.update(location="B"),
        2: lambda s: s.update(keys=sorted([*s["keys"], "new1"])),
        3: lambda s: s.update(keys=sorted([*s["keys"], "new2"])),
        4: lambda s: s.update(keys=[k for k in s["keys"] if k != "old1"]),
        5: lambda s: s.update(keys=[k for k in s["keys"] if k != "old2"]),
    }[winners[0]]
    effect(expected)
    assert await _snapshot(client, o, event_id) == expected
    # Exactly one administration record for the six submissions (plus the setup writes).
    actions = await _activity_actions()
    assert len([a for a in actions if a != "event.created"]) == 3  # 2 setup adds + 1 winner


async def test_a_legacy_write_invalidates_an_open_portal_form(client):
    """Acceptance scenario 4: a phone that sends no precondition still moves the revision, so the
    portal form opened before it is refused rather than silently overwriting the phone's edit."""
    o, ev = await _owner_event(client)
    event_id = ev["id"]
    opened_at = ev["configuration_revision"]

    legacy = await client.patch(
        f"/v1/events/{event_id}",
        json={"location": "Hall B", "description": "from the phone"},
        headers=o,
    )
    assert legacy.status_code == 200, legacy.text
    assert legacy.json()["configuration_revision"] == opened_at + 1

    portal = await client.patch(
        f"/v1/events/{event_id}",
        json={"name": "Portal name", "location": "Hall A", "expected_revision": opened_at},
        headers=o,
    )
    assert portal.status_code == 409
    assert portal.json() == {"detail": "configuration_changed", "current_revision": opened_at + 1}
    after = await _detail(client, o, event_id)
    assert after["location"] == "Hall B" and after["description"] == "from the phone"
    assert after["name"] == ev["name"] and after["configuration_revision"] == opened_at + 1
    # Reloading the form and resubmitting at the revision the phone left succeeds.
    retry = await client.patch(
        f"/v1/events/{event_id}",
        json={"name": "Portal name", "expected_revision": opened_at + 1},
        headers=o,
    )
    assert retry.status_code == 200 and retry.json()["name"] == "Portal name"
    assert retry.json()["configuration_revision"] == opened_at + 2


async def test_ios_shaped_patch_bodies_without_a_precondition_still_succeed(client):
    """Bodies encoded exactly as `ScanmeKit.EventPatch` writes them (snake_case, only the keys
    the user set, explicit null for a cleared value, no `expected_revision`). A shipped build
    must keep working after PR 6, and the additive response key must not break its decoder."""
    o, ev = await _owner_event(client)
    event_id = ev["id"]
    bodies = [
        {"name": "Renamed on device"},
        {"campaign_name": "RSAC-26"},
        {"ends_at": None},  # Patch.set(nil) clears the end date
        {"location": None},
        {"starts_at": "2026-05-05T09:00:00-07:00", "timezone": "America/New_York"},
        {"status": "archived"},
        {"status": "active"},
    ]
    revision = ev["configuration_revision"]
    for body in bodies:
        r = await client.patch(f"/v1/events/{event_id}", json=body, headers=o)
        assert r.status_code == 200, (body, r.text)
        revision += 1
        assert r.json()["configuration_revision"] == revision, body
    final = await _detail(client, o, event_id)
    assert final["ends_at"] is None and final["location"] is None
    assert final["campaign_name"] == "RSAC-26" and final["status"] == "active"
    # Changing zone moves reporting boundaries, not the stored day the phone sent (EVT-1).
    assert final["timezone"] == "America/New_York" and final["starts_at"] == "2026-05-05"
    # An unchanged resubmission of the same body is still a write and still moves the revision;
    # only a body with no keys at all is a no-op.
    r = await client.patch(f"/v1/events/{event_id}", json={"name": "Renamed on device"}, headers=o)
    assert r.status_code == 200 and r.json()["configuration_revision"] == revision + 1
    r = await client.patch(f"/v1/events/{event_id}", json={}, headers=o)
    assert r.status_code == 200 and r.json()["configuration_revision"] == revision + 1


async def test_a_refused_write_never_moves_the_revision(client):
    """The revision must mean "the configuration changed", not "somebody tried". Every rejection
    path — validation, duplicate key, unknown field, wrong role, malformed precondition — must
    leave the revision, the data, and the activity log exactly as they were."""
    o, ev = await _owner_event(client)
    event_id = ev["id"]
    field = await _add_field(
        client, o, event_id, key="interest", field_type="single_select", options=["A"], sort_order=1
    )
    before = await _snapshot(client, o, event_id)
    actions_before = await _activity_actions()
    member = auth((await otp_login(client, "rep@example.com"))["access_token"])

    refusals = [
        # end before start, in the event's own zone
        (422, client.patch, f"/v1/events/{event_id}", {"json": {"ends_at": "2026-05-01"}}),
        (422, client.patch, f"/v1/events/{event_id}", {"json": {"timezone": "Mars/Olympus"}}),
        (
            422,
            client.patch,
            f"/v1/events/{event_id}",
            {"json": {"name": "N", "expected_revision": 0}},
        ),
        (403, client.patch, f"/v1/events/{event_id}", {"json": {"name": "N"}, "headers": member}),
        # a key that already exists is a conflict, not a restore and not a bump
        (
            409,
            client.post,
            f"/v1/events/{event_id}/custom-fields",
            {
                "json": {
                    "key": "interest",
                    "label": "Dupe",
                    "field_type": "single_select",
                    "options": ["A"],
                }
            },
        ),
        (
            422,
            client.post,
            f"/v1/events/{event_id}/custom-fields",
            {"json": {"key": "sel", "label": "Sel", "field_type": "single_select"}},
        ),
        (
            422,
            client.post,
            f"/v1/events/{event_id}/custom-fields",
            {"json": {"key": "bad", "label": "Bad", "field_type": "colour"}},
        ),
        (
            422,
            client.post,
            f"/v1/events/{event_id}/custom-fields",
            {"json": {"key": "bad", "label": "Bad", "field_type": "text", "scope": "booth"}},
        ),
        (
            403,
            client.post,
            f"/v1/events/{event_id}/custom-fields",
            {"json": {"key": "ok", "label": "Ok", "field_type": "text"}, "headers": member},
        ),
        (404, client.delete, f"/v1/events/{event_id}/custom-fields/{uuid.uuid4()}", {}),
        (
            422,
            client.delete,
            f"/v1/events/{event_id}/custom-fields/{field['id']}?expected_revision=0",
            {},
        ),
        (
            403,
            client.delete,
            f"/v1/events/{event_id}/custom-fields/{field['id']}",
            {"headers": member},
        ),
    ]
    for expected_code, method, url, kwargs in refusals:
        kwargs.setdefault("headers", o)
        r = await method(url, **kwargs)
        assert r.status_code == expected_code, (url, kwargs.get("json"), r.status_code, r.text)
        assert await _snapshot(client, o, event_id) == before, (url, kwargs.get("json"))

    assert await _activity_actions() == actions_before

    # An unknown event is 404 before the precondition is consulted, and a field belonging to
    # another event is not reachable through this event's URL (nor does the attempt bump it).
    other = (
        await client.post(
            "/v1/events",
            json={"name": "Other", "timezone": "UTC", "starts_at": "2026-05-04"},
            headers=o,
        )
    ).json()
    missing = uuid.uuid4()
    assert (await client.get(f"/v1/events/{missing}", headers=o)).status_code == 404
    assert (await client.get(f"/v1/events/{missing}/custom-fields", headers=o)).status_code == 404
    assert (
        await client.patch(
            f"/v1/events/{missing}", json={"name": "N", "expected_revision": 99}, headers=o
        )
    ).status_code == 404
    assert (
        await client.post(
            f"/v1/events/{missing}/custom-fields",
            json={"key": "k", "label": "K", "field_type": "text", "expected_revision": 99},
            headers=o,
        )
    ).status_code == 404
    assert (
        await client.delete(f"/v1/events/{missing}/custom-fields/{field['id']}", headers=o)
    ).status_code == 404
    assert (
        await client.delete(f"/v1/events/{other['id']}/custom-fields/{field['id']}", headers=o)
    ).status_code == 404
    assert await _snapshot(client, o, event_id) == before
    assert (await _detail(client, o, other["id"]))["configuration_revision"] == 1

    # A retired key is still taken: restoring it is the only way back, and it is a real write.
    assert (
        await client.delete(f"/v1/events/{event_id}/custom-fields/{field['id']}", headers=o)
    ).status_code == 204
    restored = await _add_field(
        client,
        o,
        event_id,
        key="interest",
        field_type="single_select",
        options=["A", "B"],
        sort_order=1,
    )
    assert restored["id"] == field["id"]
    assert (await _snapshot(client, o, event_id))["revision"] == before["revision"] + 2


async def test_ends_at_is_compared_in_the_zone_the_same_patch_sets(client):
    """EVT-1: a datetime is resolved to a calendar day in the event's zone before the range is
    checked, and the zone a PATCH sets is the zone that applies to that PATCH's own dates."""
    o = await _owner(client)
    tok = o["Authorization"].removeprefix("Bearer ")
    r = await client.post(
        "/v1/events",
        json={
            "name": "Zone",
            "timezone": "Pacific/Kiritimati",  # UTC+14
            "starts_at": "2026-03-02",
            "ends_at": "2026-03-04",
        },
        headers=o,
    )
    assert r.status_code == 201, r.text
    ev = r.json()
    assert ev["starts_at"] == "2026-03-02" and ev["ends_at"] == "2026-03-04"
    rev = ev["configuration_revision"]

    # 2026-03-01T12:00-11:00 is 2026-03-02 in Kiritimati (+14) but 2026-03-01 in Honolulu (-10):
    # the same instant is legal under one zone and an inverted range under the other.
    instant = "2026-03-01T12:00:00-11:00"
    bad = await client.patch(
        f"/v1/events/{ev['id']}",
        json={"ends_at": instant, "timezone": "Pacific/Honolulu"},
        headers=o,
    )
    assert bad.status_code == 422, bad.text
    assert (await _detail(client, o, ev["id"]))["configuration_revision"] == rev

    ok = await client.patch(f"/v1/events/{ev['id']}", json={"ends_at": instant}, headers=o)
    assert ok.status_code == 200, ok.text
    assert ok.json()["ends_at"] == "2026-03-02" and ok.json()["timezone"] == "Pacific/Kiritimati"
    assert ok.json()["configuration_revision"] == rev + 1
    # Moving only the zone afterwards keeps the stored days, even though they would now
    # resolve differently: reporting boundaries move, recorded days do not.
    moved = await client.patch(
        f"/v1/events/{ev['id']}", json={"timezone": "Pacific/Honolulu"}, headers=o
    )
    assert moved.status_code == 200
    assert moved.json()["starts_at"] == "2026-03-02" and moved.json()["ends_at"] == "2026-03-02"
    assert tok  # token reused above; keeps the helper contract explicit


# --- duplication ----------------------------------------------------------------------- #


async def _source_with_every_field_type(client, o):
    ev = await create_event(client, o["Authorization"].removeprefix("Bearer "))
    await client.patch(
        f"/v1/events/{ev['id']}",
        json={
            "location": "Moscone West",
            "description": "Booth 4 — ☕",
            "campaign_name": "RSAC-26",
            "leaderboard_enabled": False,
        },
        headers=o,
    )
    for spec in FIELD_SPECS:
        await _add_field(client, o, ev["id"], **spec)
    retired = await _add_field(client, o, ev["id"], key="dropped", sort_order=9)
    assert (
        await client.delete(f"/v1/events/{ev['id']}/custom-fields/{retired['id']}", headers=o)
    ).status_code == 204
    return await _detail(client, o, ev["id"])


async def test_duplicate_copies_every_field_type_exactly_and_in_order(client):
    """EVT-2: the copy is the source's setup, not an approximation of it. Every type, option
    list, required flag, scope, order, and unicode label must survive; only the identities
    change. A retired question must not come back to life in the copy."""
    o = await _owner(client)
    source = await _source_with_every_field_type(client, o)
    assert [f["key"] for f in source["custom_fields"]] == [s["key"] for s in FIELD_SPECS]

    r = await client.post(
        f"/v1/events/{source['id']}/duplicate",
        json={
            "source_revision": source["configuration_revision"],
            "name": "RSAC 2027",
            "starts_at": "2027-05-03",
            "ends_at": "2027-05-05",
        },
        headers=o,
    )
    assert r.status_code == 201, r.text
    copy = r.json()

    assert [{k: f[k] for k in COMPARED} for f in copy["custom_fields"]] == [
        {k: f[k] for k in COMPARED} for f in source["custom_fields"]
    ]
    assert "dropped" not in {f["key"] for f in copy["custom_fields"]}
    source_ids = {f["id"] for f in source["custom_fields"]}
    assert source_ids.isdisjoint({f["id"] for f in copy["custom_fields"]})
    assert copy["id"] != source["id"] and copy["configuration_revision"] == 1

    # The copy read back through the normal read path agrees with what the create returned.
    reread = await _detail(client, o, copy["id"])
    assert {f["key"]: {k: f[k] for k in COMPARED} for f in reread["custom_fields"]} == {
        f["key"]: {k: f[k] for k in COMPARED} for f in copy["custom_fields"]
    }
    # Retiring a question on the copy leaves the source's identically-keyed question alone.
    doomed = next(f for f in reread["custom_fields"] if f["key"] == "interest")
    assert (
        await client.delete(f"/v1/events/{copy['id']}/custom-fields/{doomed['id']}", headers=o)
    ).status_code == 204
    still = await _detail(client, o, source["id"])
    assert "interest" in {f["key"] for f in still["custom_fields"]}


async def test_duplicating_one_source_twice_reuses_its_keys_without_collision(client):
    """Keys are unique per event, not globally (FORM-1). Two copies of one source must both
    succeed with the same key set, and neither may disturb the source or each other."""
    o = await _owner(client)
    source = await _source_with_every_field_type(client, o)
    body = {"source_revision": source["configuration_revision"], "starts_at": "2027-05-03"}

    first = await client.post(
        f"/v1/events/{source['id']}/duplicate", json={**body, "name": "Copy one"}, headers=o
    )
    second = await client.post(
        f"/v1/events/{source['id']}/duplicate", json={**body, "name": "Copy two"}, headers=o
    )
    assert first.status_code == 201 and second.status_code == 201, (first.text, second.text)
    keys = [s["key"] for s in FIELD_SPECS]
    for r in (first, second):
        assert [f["key"] for f in r.json()["custom_fields"]] == keys
    assert first.json()["id"] != second.json()["id"]
    assert {f["id"] for f in first.json()["custom_fields"]}.isdisjoint(
        {f["id"] for f in second.json()["custom_fields"]}
    )

    after = await _detail(client, o, source["id"])
    assert after["configuration_revision"] == source["configuration_revision"]
    assert [f["id"] for f in after["custom_fields"]] == [f["id"] for f in source["custom_fields"]]
    async with SessionLocal() as db:
        assert (await db.execute(select(func.count()).select_from(Event))).scalar_one() == 3
        assert (
            await db.execute(select(func.count()).select_from(EventCustomField))
        ).scalar_one() == len(keys) * 3 + 1  # +1 retired on the source


async def test_duplicate_takes_consent_settings_from_the_server_not_the_source(client):
    """EVT-2 is explicit: never silently copy potentially old notice settings. A source carrying
    a non-default basis and notice version must not push them onto a new event."""
    o = await _owner(client)
    r = await client.post(
        "/v1/events",
        json={
            "name": "Old notice",
            "timezone": "America/Los_Angeles",
            "starts_at": "2026-05-04",
            "consent_basis": "consent",
            "notice_version": "v0-2019",
        },
        headers=o,
    )
    assert r.status_code == 201, r.text
    source = r.json()
    assert source["consent_basis"] == "consent" and source["notice_version"] == "v0-2019"

    dup = await client.post(
        f"/v1/events/{source['id']}/duplicate",
        json={
            "source_revision": source["configuration_revision"],
            "name": "New notice",
            "starts_at": "2027-05-03",
        },
        headers=o,
    )
    assert dup.status_code == 201, dup.text
    assert dup.json()["consent_basis"] == "legitimate_interest"
    assert dup.json()["notice_version"] == "v1"
    # A source with no questions duplicates to an event with no questions, not to an error.
    assert dup.json()["custom_fields"] == []
    async with SessionLocal() as db:
        row = (
            await db.execute(
                select(AdminActivity).where(AdminActivity.action == "event.duplicated")
            )
        ).scalar_one()
    assert row.counts == {"custom_fields": 0}
    # The source's own records are untouched.
    again = await _detail(client, o, source["id"])
    assert again["consent_basis"] == "consent" and again["notice_version"] == "v0-2019"


async def test_duplicate_does_not_copy_attendee_consent_mode_or_notices(client):
    """EVT-2 ruling: a copy takes the server consent defaults. An attendee-opt-in source with an
    assigned notice duplicates to an event-default copy with no notices, and the source keeps
    its own mode and notices."""
    from app.core import consent
    from app.deps import CurrentUser
    from app.models import EventConsentNotice

    o, source = await _owner_event(client)
    me = (await client.get("/v1/me", headers=o)).json()["id"]
    async with SessionLocal() as db, db.begin():
        notice = await consent.create_notice(
            db, actor=CurrentUser(id=uuid.UUID(me), role="owner"), request_id="t",
            region_key="eu", title="Fictional booth notice",
            body="Made-up wording for automated tests. Not legal text.", agree_label="Okay",
            privacy_url="https://privacy.example.test/fictional", version="dup-1",
            privacy_notice_version="pn-dup-1",
        )
    r = await client.patch(
        f"/v1/events/{source['id']}",
        json={"consent_mode": "attendee_opt_in", "consent_notice_ids": [str(notice.id)]},
        headers=o,
    )
    assert r.status_code == 200, r.text
    before = await _detail(client, o, source["id"])
    dup = await client.post(
        f"/v1/events/{source['id']}/duplicate",
        json={"source_revision": before["configuration_revision"], "name": "Copy",
              "starts_at": "2027-05-03"},
        headers=o,
    )
    assert dup.status_code == 201, dup.text
    copy = await _detail(client, o, dup.json()["id"])
    assert copy["consent_mode"] == "event_default"
    assert copy["consent_notices"] == []
    async with SessionLocal() as db:
        rows = (
            await db.execute(
                select(func.count()).select_from(EventConsentNotice)
                .where(EventConsentNotice.event_id == uuid.UUID(copy["id"]))
            )
        ).scalar_one()
    assert rows == 0
    after = await _detail(client, o, source["id"])
    assert after["consent_mode"] == "attendee_opt_in"
    assert after["consent_notices"] == before["consent_notices"]
    assert [n["id"] for n in after["consent_notices"]] == [str(notice.id)]


async def test_duplicating_an_archived_source_is_allowed_and_the_copy_starts_active(client):
    """EVT-2 says an archived event is not sealed and that status is not copied. Duplicating
    last year's archived event is the workflow this feature exists for; pinned so that a future
    guard cannot quietly remove it."""
    o = await _owner(client)
    source = await _source_with_every_field_type(client, o)
    r = await client.patch(f"/v1/events/{source['id']}", json={"status": "archived"}, headers=o)
    assert r.status_code == 200 and r.json()["status"] == "archived"
    revision = r.json()["configuration_revision"]

    dup = await client.post(
        f"/v1/events/{source['id']}/duplicate",
        json={"source_revision": revision, "name": "Next year", "starts_at": "2027-05-03"},
        headers=o,
    )
    assert dup.status_code == 201, dup.text
    assert dup.json()["status"] == "active"
    assert [f["key"] for f in dup.json()["custom_fields"]] == [s["key"] for s in FIELD_SPECS]
    assert (await _detail(client, o, source["id"]))["status"] == "archived"
    # The copy is in the booth list; the source stays out of it.
    active = (await client.get("/v1/events?status=active", headers=o)).json()
    assert [e["id"] for e in active] == [dup.json()["id"]]


async def test_duplicate_racing_an_edit_never_produces_a_half_copied_event(client):
    """The copy must be the setup the admin reviewed, whole. Whichever order the lock is granted
    in, the copy either predates the concurrent question or the duplicate is refused; a copy
    containing part of the edit would mean the snapshot was not taken under the lock."""
    o = await _owner(client)
    source = await _source_with_every_field_type(client, o)
    revision = source["configuration_revision"]
    before = [s["key"] for s in FIELD_SPECS]

    dup, edit = await asyncio.gather(
        client.post(
            f"/v1/events/{source['id']}/duplicate",
            json={"source_revision": revision, "name": "Raced", "starts_at": "2027-05-03"},
            headers=o,
        ),
        client.post(
            f"/v1/events/{source['id']}/custom-fields",
            json={
                "key": "late",
                "label": "Late",
                "field_type": "text",
                "sort_order": 8,
                "expected_revision": revision,
            },
            headers=o,
        ),
    )
    assert edit.status_code == 201, edit.text  # duplication does not move the source's revision
    assert dup.status_code in (201, 409), dup.text
    if dup.status_code == 201:
        assert [f["key"] for f in dup.json()["custom_fields"]] == before
    else:
        assert dup.json() == {"detail": "configuration_changed", "current_revision": revision + 1}
        async with SessionLocal() as db:
            assert (await db.execute(select(func.count()).select_from(Event))).scalar_one() == 1
    assert (await _detail(client, o, source["id"]))["configuration_revision"] == revision + 1


async def test_duplicate_with_an_idempotency_key_replays_instead_of_copying_twice(client):
    """A double-tapped portal form or a retried POST sends the same UUID key: the second request
    gets the first result back and no second event exists. A different body under the same key
    is refused; a non-UUID key is a 400 like lead ingest; no key means no replay protection."""
    o = await _owner(client)
    source = await _source_with_every_field_type(client, o)
    body = {
        "source_revision": source["configuration_revision"],
        "name": "Same",
        "starts_at": "2027-05-03",
    }
    key = str(uuid.uuid4())
    first = await client.post(
        f"/v1/events/{source['id']}/duplicate", json=body, headers={**o, "Idempotency-Key": key}
    )
    assert first.status_code == 201, first.text
    again = await client.post(
        f"/v1/events/{source['id']}/duplicate", json=body, headers={**o, "Idempotency-Key": key}
    )
    assert again.status_code == 201 and again.json() == first.json()
    other = await client.post(
        f"/v1/events/{source['id']}/duplicate",
        json={**body, "name": "Different"},
        headers={**o, "Idempotency-Key": key},
    )
    assert other.status_code == 422
    bad = await client.post(
        f"/v1/events/{source['id']}/duplicate",
        json=body,
        headers={**o, "Idempotency-Key": "replay-1"},
    )
    assert bad.status_code == 400
    async with SessionLocal() as db:
        assert (await db.execute(select(func.count()).select_from(Event))).scalar_one() == 2
        rows = (
            (
                await db.execute(
                    select(AdminActivity).where(AdminActivity.action == "event.duplicated")
                )
            )
            .scalars()
            .all()
        )
    assert len(rows) == 1 and rows[0].changed_fields == ["name", "starts_at"]
    # Without a key, two identical requests are two events (callers opt in to replay protection).
    for _ in range(2):
        r = await client.post(f"/v1/events/{source['id']}/duplicate", json=body, headers=o)
        assert r.status_code == 201
    async with SessionLocal() as db:
        assert (await db.execute(select(func.count()).select_from(Event))).scalar_one() == 4


# --- migration 0015 -------------------------------------------------------------------- #


async def test_migration_0015_round_trip_defaults_existing_events_to_revision_one(client):
    """EVT-3 says the revision starts at 1. The column must carry that as a database default so
    an event row written by any path — including every row that existed before the upgrade —
    reads back as 1 rather than null, and the app role must keep its access after the change."""
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    from tests.conftest import _TEST_DB

    o, ev = await _owner_event(client)
    assert (
        await client.patch(f"/v1/events/{ev['id']}", json={"name": "Bumped"}, headers=o)
    ).status_code == 200
    assert (await _detail(client, o, ev["id"]))["configuration_revision"] == 2

    url = os.environ["ADMIN_DATABASE_URL"]
    assert url.endswith("/" + _TEST_DB)  # DDL only against the suite's disposable database
    engine = create_async_engine(url, poolclass=NullPool, connect_args={"statement_cache_size": 0})
    module = importlib.import_module("migrations.versions.0015_event_configuration_revision")

    def migrate(connection, action):
        with Operations.context(MigrationContext.configure(connection)):
            action()

    async def column(conn):
        return (
            await conn.execute(
                text(
                    "SELECT is_nullable, column_default FROM information_schema.columns "
                    "WHERE table_name = 'event' AND column_name = 'configuration_revision'"
                )
            )
        ).one_or_none()

    try:
        async with engine.connect() as conn:
            transaction = await conn.begin()
            try:
                await conn.run_sync(lambda c: migrate(c, module.downgrade))
                assert await column(conn) is None
                await conn.run_sync(lambda c: migrate(c, module.upgrade))
                assert await column(conn) == ("NO", "1")
                # Every pre-existing event comes back at the documented starting revision.
                assert (
                    await conn.execute(text("SELECT DISTINCT configuration_revision FROM event"))
                ).scalars().all() == [1]
                for privilege in ("SELECT", "UPDATE"):
                    assert (
                        await conn.execute(
                            text(
                                "SELECT has_column_privilege('scanme_app', 'event', "
                                "'configuration_revision', :p)"
                            ),
                            {"p": privilege},
                        )
                    ).scalar_one(), privilege
            finally:
                await transaction.rollback()
        # Outside the rolled-back transaction the live schema and the bumped value survive.
        assert (await _detail(client, o, ev["id"]))["configuration_revision"] == 2
    finally:
        await engine.dispose()


async def test_an_event_row_written_without_the_column_reads_back_as_revision_one(client):
    """A row inserted by anything that predates PR 6 (an old deployment mid-rollout, a restored
    dump, a hand-written fixture) must still serve `configuration_revision: 1` to the portal and
    to iOS, and must accept the first precondition at 1."""
    o, ev = await _owner_event(client)
    legacy_id = uuid.uuid4()
    engine = create_async_engine(
        os.environ["ADMIN_DATABASE_URL"],
        poolclass=NullPool,
        connect_args={"statement_cache_size": 0},
    )
    try:
        async with engine.begin() as conn:
            # Copy every column EXCEPT configuration_revision; the insert only succeeds if the
            # migration left a usable default behind.
            await conn.execute(
                text(
                    "INSERT INTO event (id, name, timezone, starts_at, ends_at, location, "
                    "description, campaign_name, status, consent_basis, notice_version, "
                    "leaderboard_enabled, created_by, created_at, updated_at) "
                    "SELECT :new, 'Legacy row', timezone, starts_at, ends_at, location, "
                    "description, campaign_name, status, consent_basis, notice_version, "
                    "leaderboard_enabled, created_by, created_at, updated_at "
                    "FROM event WHERE id = :src"
                ),
                {"new": legacy_id, "src": uuid.UUID(ev["id"])},
            )
    finally:
        await engine.dispose()

    detail = await _detail(client, o, str(legacy_id))
    assert detail["configuration_revision"] == 1
    listed = {e["id"]: e for e in (await client.get("/v1/events", headers=o)).json()}
    assert listed[str(legacy_id)]["configuration_revision"] == 1

    stale = await client.patch(
        f"/v1/events/{legacy_id}", json={"name": "N", "expected_revision": 2}, headers=o
    )
    assert stale.status_code == 409 and stale.json()["current_revision"] == 1
    ok = await client.patch(
        f"/v1/events/{legacy_id}", json={"name": "Adopted", "expected_revision": 1}, headers=o
    )
    assert ok.status_code == 200 and ok.json()["configuration_revision"] == 2
    # Duplicating a legacy row works from its implicit revision too.
    dup = await client.post(
        f"/v1/events/{legacy_id}/duplicate",
        json={"source_revision": 2, "name": "From legacy", "starts_at": "2027-05-03"},
        headers=o,
    )
    assert dup.status_code == 201, dup.text
    assert dup.json()["configuration_revision"] == 1


async def test_a_refused_duplicate_does_not_burn_its_idempotency_key(client):
    """A stale source_revision is answered with a committed 409, so the claimed key must be
    released: the same request again is the same 409 (not "in flight"), and the corrected
    body under the same key creates exactly one event."""
    o = await _owner(client)
    source = await _source_with_every_field_type(client, o)
    current = source["configuration_revision"]
    key = str(uuid.uuid4())
    stale = {"source_revision": current + 5, "name": "Retry", "starts_at": "2027-05-03"}
    for _ in range(2):
        r = await client.post(
            f"/v1/events/{source['id']}/duplicate",
            json=stale,
            headers={**o, "Idempotency-Key": key},
        )
        assert r.status_code == 409 and r.json()["detail"] == "configuration_changed", r.text
    fixed = {**stale, "source_revision": current}
    r = await client.post(
        f"/v1/events/{source['id']}/duplicate", json=fixed, headers={**o, "Idempotency-Key": key}
    )
    assert r.status_code == 201, r.text
    again = await client.post(
        f"/v1/events/{source['id']}/duplicate", json=fixed, headers={**o, "Idempotency-Key": key}
    )
    assert again.status_code == 201 and again.json() == r.json()
    async with SessionLocal() as db:
        assert (await db.execute(select(func.count()).select_from(Event))).scalar_one() == 2
