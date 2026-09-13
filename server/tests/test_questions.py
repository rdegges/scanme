"""Question editing, ordering, and offline compatibility (spec FORM-1/FORM-2, PR 8)."""

import uuid

from sqlalchemy import select

from app.database import SessionLocal
from app.models import AdminActivity
from tests.helpers import auth, create_event, otp_login


async def _setup(client):
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    ev = await create_event(client, tok)
    return auth(tok), tok, ev["id"]


async def _field(client, o, event_id, key, **over):
    body = {"key": key, "label": key.title(), "field_type": "text", **over}
    r = await client.post(f"/v1/events/{event_id}/custom-fields", json=body, headers=o)
    assert r.status_code == 201, r.text
    return r.json()


def _lead(**over):
    body = {
        "client_uuid": str(uuid.uuid4()),
        "captured_at": "2026-05-04T10:15:00-07:00",
        "source_type": "manual",
        "email": "ada@example.com",
        "first_name": "Ada",
        "last_name": "Lovelace",
        "company": "Analytical Engines",
    }
    body.update(over)
    return body


async def _ingest(client, tok, event_id, body):
    r = await client.post(
        f"/v1/events/{event_id}/leads",
        json=body,
        headers={**auth(tok), "Idempotency-Key": body["client_uuid"]},
    )
    assert r.status_code == 201, r.text
    return r.json()


async def test_edit_label_required_and_options_within_the_rules(client):
    o, _, ev = await _setup(client)
    f = await _field(client, o, ev, "interest", field_type="single_select", options=["A", "B"])
    rev = (await client.get(f"/v1/events/{ev}", headers=o)).json()["configuration_revision"]
    r = await client.patch(
        f"/v1/events/{ev}/custom-fields/{f['id']}",
        json={
            "label": "  Product interest ",
            "required": True,
            "options": ["B", "A", "C"],
            "expected_revision": rev,
        },
        headers={**o, "X-Request-ID": "edit-q"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["label"] == "Product interest" and body["required"] is True
    assert body["options"] == ["B", "A", "C"] and body["key"] == "interest"
    assert (await client.get(f"/v1/events/{ev}", headers=o)).json()[
        "configuration_revision"
    ] == rev + 1
    async with SessionLocal() as db:
        row = (
            await db.execute(
                select(AdminActivity).where(AdminActivity.action == "custom_field.updated")
            )
        ).scalar_one()
    assert row.changed_fields == ["label", "options", "required"] and row.request_id == "edit-q"
    assert "Product" not in str(row.__dict__)
    # Immutable-definition rules.
    for bad in (
        {"options": ["A", "B"]},  # removing C
        {"options": ["A", "B", "c"]},  # renaming C
        {"options": ["A", "B", "C", ""]},
        {"options": ["A", "B", "C", "C"]},
        {"label": ""},
        {"label": "x" * 121},
    ):
        r = await client.patch(f"/v1/events/{ev}/custom-fields/{f['id']}", json=bad, headers=o)
        assert r.status_code == 422, (bad, r.text)
    text_field = await _field(client, o, ev, "notes2")
    r = await client.patch(
        f"/v1/events/{ev}/custom-fields/{text_field['id']}", json={"options": ["x"]}, headers=o
    )
    assert r.status_code == 422
    multi = await _field(client, o, ev, "tags", field_type="multi_select", options=["x"])
    r = await client.patch(
        f"/v1/events/{ev}/custom-fields/{multi['id']}", json={"options": ["x", "a,b"]}, headers=o
    )
    assert r.status_code == 422 and "comma" in r.json()["detail"]
    # A no-op edit changes nothing and moves nothing.
    rev = (await client.get(f"/v1/events/{ev}", headers=o)).json()["configuration_revision"]
    r = await client.patch(
        f"/v1/events/{ev}/custom-fields/{f['id']}", json={"label": "Product interest"}, headers=o
    )
    assert r.status_code == 200
    assert (await client.get(f"/v1/events/{ev}", headers=o)).json()["configuration_revision"] == rev
    # Stale precondition and permissions.
    r = await client.patch(
        f"/v1/events/{ev}/custom-fields/{f['id']}",
        json={"label": "Z", "expected_revision": 1},
        headers=o,
    )
    assert r.status_code == 409 and r.json()["detail"] == "configuration_changed"
    member = auth((await otp_login(client, "rep@example.com"))["access_token"])
    assert (
        await client.patch(
            f"/v1/events/{ev}/custom-fields/{f['id']}", json={"label": "Z"}, headers=member
        )
    ).status_code == 403
    assert (
        await client.patch(
            f"/v1/events/{ev}/custom-fields/{uuid.uuid4()}", json={"label": "Z"}, headers=o
        )
    ).status_code == 404


async def test_order_is_saved_atomically_for_the_complete_active_set(client):
    o, _, ev = await _setup(client)
    a = await _field(client, o, ev, "a", sort_order=0)
    b = await _field(client, o, ev, "b", sort_order=1)
    c = await _field(client, o, ev, "c", sort_order=2)
    retired = await _field(client, o, ev, "old", sort_order=3)
    assert (
        await client.delete(f"/v1/events/{ev}/custom-fields/{retired['id']}", headers=o)
    ).status_code == 204
    rev = (await client.get(f"/v1/events/{ev}", headers=o)).json()["configuration_revision"]
    r = await client.put(
        f"/v1/events/{ev}/custom-fields/order",
        json={"expected_revision": rev, "field_ids": [c["id"], a["id"], b["id"]]},
        headers=o,
    )
    assert r.status_code == 200, r.text
    assert [f["key"] for f in r.json()] == ["c", "a", "b"]
    assert [f["sort_order"] for f in r.json()] == [0, 1, 2]
    listed = (await client.get(f"/v1/events/{ev}/custom-fields", headers=o)).json()
    assert [f["key"] for f in listed] == ["c", "a", "b"]
    assert (await client.get(f"/v1/events/{ev}", headers=o)).json()[
        "configuration_revision"
    ] == rev + 1
    for bad in (
        {"expected_revision": rev + 1, "field_ids": [a["id"], b["id"]]},  # incomplete
        {
            "expected_revision": rev + 1,
            "field_ids": [a["id"], b["id"], c["id"], retired["id"]],
        },  # retired
        {"expected_revision": rev + 1, "field_ids": [a["id"], a["id"], b["id"]]},  # duplicate
        {
            "expected_revision": rev + 1,
            "field_ids": [a["id"], b["id"], str(uuid.uuid4())],
        },  # foreign
        {"field_ids": [a["id"], b["id"], c["id"]]},  # precondition required
    ):
        r = await client.put(f"/v1/events/{ev}/custom-fields/order", json=bad, headers=o)
        assert r.status_code == 422, (bad, r.text)
    r = await client.put(
        f"/v1/events/{ev}/custom-fields/order",
        json={"expected_revision": rev, "field_ids": [a["id"], b["id"], c["id"]]},
        headers=o,
    )
    assert r.status_code == 409
    async with SessionLocal() as db:
        row = (
            await db.execute(
                select(AdminActivity).where(AdminActivity.action == "custom_field.reordered")
            )
        ).scalar_one()
    assert row.counts == {"custom_fields": 3}


async def test_admins_can_list_retired_questions(client):
    o, tok, ev = await _setup(client)
    await _field(client, o, ev, "live")
    old = await _field(client, o, ev, "old")
    assert (
        await client.delete(f"/v1/events/{ev}/custom-fields/{old['id']}", headers=o)
    ).status_code == 204
    default = (await client.get(f"/v1/events/{ev}/custom-fields", headers=o)).json()
    assert [f["key"] for f in default] == ["live"] and default[0]["deleted_at"] is None
    everything = (
        await client.get(f"/v1/events/{ev}/custom-fields?include_retired=true", headers=o)
    ).json()
    assert sorted(f["key"] for f in everything) == ["live", "old"]
    assert next(f for f in everything if f["key"] == "old")["deleted_at"] is not None
    member = auth((await otp_login(client, "rep@example.com"))["access_token"])
    assert (
        await client.get(f"/v1/events/{ev}/custom-fields?include_retired=true", headers=member)
    ).status_code == 403
    assert [
        f["key"]
        for f in (await client.get(f"/v1/events/{ev}/custom-fields", headers=member)).json()
    ] == ["live"]
    assert (await client.get(f"/v1/events/{ev}", headers=member)).json()["custom_fields"][0][
        "key"
    ] == "live"


async def test_queued_edits_may_update_retired_answers_and_keep_omitted_ones(client):
    o, tok, ev = await _setup(client)
    keep = await _field(client, o, ev, "interest")
    gone = await _field(client, o, ev, "budget")
    lead = await _ingest(
        client,
        tok,
        ev,
        _lead(
            custom_values=[
                {"field_id": keep["id"], "key": "interest", "value": "Platform"},
                {"field_id": gone["id"], "key": "budget", "value": "10k"},
            ]
        ),
    )
    assert (
        await client.delete(f"/v1/events/{ev}/custom-fields/{gone['id']}", headers=o)
    ).status_code == 204
    # A queued edit that only touches the active set leaves the retired answer alone.
    r = await client.patch(
        f"/v1/leads/{lead['id']}",
        json={"custom_values": [{"field_id": keep["id"], "key": "interest", "value": "Pricing"}]},
        headers=o,
    )
    assert r.status_code == 200, r.text
    values = {cv["key"]: cv["value"] for cv in r.json()["custom_values"]}
    assert values == {"interest": "Pricing", "budget": "10k"}
    # A queued edit that explicitly carries the retired answer may update it.
    r = await client.patch(
        f"/v1/leads/{lead['id']}",
        json={
            "custom_values": [
                {"field_id": keep["id"], "key": "interest", "value": "Support"},
                {"field_id": gone["id"], "key": "budget", "value": "25k"},
            ]
        },
        headers=o,
    )
    assert r.status_code == 200, r.text
    values = {cv["key"]: cv["value"] for cv in r.json()["custom_values"]}
    assert values == {"interest": "Support", "budget": "25k"}
    # Unknown and cross-event ids still fail.
    other = (
        await client.post(
            "/v1/events",
            json={"name": "Other", "timezone": "UTC", "starts_at": "2027-01-01"},
            headers=o,
        )
    ).json()
    foreign = await _field(client, o, other["id"], "foreign")
    for fid in (str(uuid.uuid4()), foreign["id"]):
        r = await client.patch(
            f"/v1/leads/{lead['id']}",
            json={"custom_values": [{"field_id": fid, "key": "x", "value": "x"}]},
            headers=o,
        )
        assert r.status_code == 422, r.text
    # The export still carries the retired answer under its stable key.
    exported = (await client.get(f"/v1/events/{ev}/export?format=json", headers=o)).json()
    assert exported["leads"][0]["custom_fields"] == {"interest": "Support", "budget": "25k"}


async def test_clearing_review_with_missing_required_answers_saves_but_keeps_review(client):
    o, tok, ev = await _setup(client)
    lead = await _ingest(client, tok, ev, _lead())
    assert lead["needs_review"] is False
    req = await _field(client, o, ev, "follow_up", field_type="boolean", required=True)
    # A queued PATCH clearing review without the newly required answer: the other edits save,
    # review stays on, and the caller sees the actual lead rather than a terminal 422.
    r = await client.patch(
        f"/v1/leads/{lead['id']}", json={"needs_review": False, "notes": "met at booth"}, headers=o
    )
    assert r.status_code == 200, r.text
    assert r.json()["needs_review"] is True and r.json()["notes"] == "met at booth"
    # Answering (False is an answer) completes review.
    r = await client.patch(
        f"/v1/leads/{lead['id']}",
        json={
            "needs_review": False,
            "custom_values": [{"field_id": req["id"], "key": "follow_up", "value": False}],
        },
        headers=o,
    )
    assert r.status_code == 200 and r.json()["needs_review"] is False


async def test_create_and_restore_obey_the_same_option_and_label_rules(client):
    """Create and restore write to the same definition PATCH edits, so they must refuse what
    PATCH refuses: commas in multi-select options, blank or duplicate options, control characters
    in labels. A retired question is not editable until it is restored."""
    o, _, ev = await _setup(client)
    for body in (
        {"key": "tags", "label": "Tags", "field_type": "multi_select", "options": ["a,b"]},
        {"key": "pick", "label": "Pick", "field_type": "single_select", "options": ["", "A"]},
        {"key": "pick", "label": "Pick", "field_type": "single_select", "options": ["A", "A"]},
        {"key": "nul", "label": "a\u0000b", "field_type": "text"},
    ):
        r = await client.post(f"/v1/events/{ev}/custom-fields", json=body, headers=o)
        assert r.status_code == 422, (body, r.status_code, r.text)
    f = await _field(client, o, ev, "pick", field_type="single_select", options=[" A ", "B"])
    assert f["options"] == ["A", "B"]  # stored trimmed
    assert (
        await client.delete(f"/v1/events/{ev}/custom-fields/{f['id']}", headers=o)
    ).status_code == 204
    # A retired question cannot be edited; restore first.
    r = await client.patch(
        f"/v1/events/{ev}/custom-fields/{f['id']}", json={"label": "Z"}, headers=o
    )
    assert r.status_code == 404
    # A restore may append options but not drop or rename them, comparing trimmed values.
    r = await client.post(
        f"/v1/events/{ev}/custom-fields",
        json={
            "key": "pick",
            "label": "Pick again",
            "field_type": "single_select",
            "options": ["B", "A ", "C"],
        },
        headers=o,
    )
    assert (
        r.status_code == 201
        and r.json()["id"] == f["id"]
        and r.json()["options"] == ["B", "A", "C"]
    )
    r = await client.post(
        f"/v1/events/{ev}/custom-fields",
        json={"key": "pick", "label": "Pick", "field_type": "single_select", "options": ["A", "C"]},
        headers=o,
    )
    assert r.status_code == 409
    # A NUL byte in a PATCH label is a 422, not a 500, and an honest message names a missing option.
    r = await client.patch(
        f"/v1/events/{ev}/custom-fields/{f['id']}", json={"label": "a\u0000b"}, headers=o
    )
    assert r.status_code == 422
    r = await client.patch(
        f"/v1/events/{ev}/custom-fields/{f['id']}", json={"options": ["B", "C"]}, headers=o
    )
    assert r.status_code == 422 and "'A'" in r.json()["detail"]


def test_slug_matches_the_phone_rule():
    """`SLUG_EXAMPLES` is the same table the ScanmeKit checks assert against `CustomFieldKey.slug`,
    so the portal and the phone derive one key from one label (spec FORM-1 "mobile-compatible
    slug convention"). Export columns and the leaderboard read this key."""
    from app.core.events import MAX_KEY, SLUG_EXAMPLES, slug

    for label, expected in SLUG_EXAMPLES:
        assert slug(label) == expected, label
    assert slug("２ wide ① one") == "wide_one"  # full-width and circled forms are separators
    assert slug("---") == "" and slug("") == ""
    assert len(slug("word " * 40)) == MAX_KEY
