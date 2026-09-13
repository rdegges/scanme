"""Question editing, ordering, and offline compatibility under pressure (FORM-1/FORM-2, PR 8).

`test_questions.py` covers the happy paths and the single-conflict cases. This file covers the
acceptance scenarios the happy paths do not reach: the legacy answer representations FORM-2
promises to keep supporting, what a schema edit does to answers already in the database, two
admins editing the same question at one revision, a reorder racing an addition, restoring a
retired question on top of a live sort order, and the definition changes FORM-1 calls immutable.

Several assertions here pin behavior that is *observed*, not obviously desired — each one says
so where it sits, because the value of pinning it is that a deliberate change has to edit the
pin rather than slip through.
"""

import asyncio
import uuid

import pytest
from sqlalchemy import select

from app.database import SessionLocal
from app.models import AdminActivity
from tests.helpers import auth, create_event, otp_login


async def _owner(client):
    token = (await otp_login(client, "owner@example.com"))["access_token"]
    return auth(token), token


async def _setup(client):
    o, token = await _owner(client)
    event = await create_event(client, token)
    return o, token, event["id"]


async def _member(client, email="rep@example.com"):
    token = (await otp_login(client, email))["access_token"]
    return auth(token), token


async def _field(client, o, event_id, key, **over):
    body = {"key": key, "label": key.replace("_", " ").title(), "field_type": "text", **over}
    r = await client.post(f"/v1/events/{event_id}/custom-fields", json=body, headers=o)
    assert r.status_code == 201, r.text
    return r.json()


async def _revision(client, o, event_id):
    r = await client.get(f"/v1/events/{event_id}", headers=o)
    assert r.status_code == 200, r.text
    return r.json()["configuration_revision"]


def _lead_body(**over):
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


async def _ingest(client, token, event_id, body, expect=(201,)):
    r = await client.post(
        f"/v1/events/{event_id}/leads",
        json=body,
        headers={**auth(token), "Idempotency-Key": body["client_uuid"]},
    )
    assert r.status_code in expect, r.text
    return r.json()


async def _values(client, o, lead_id):
    r = await client.get(f"/v1/leads/{lead_id}", headers=o)
    assert r.status_code == 200, r.text
    return {cv["key"]: cv["value"] for cv in r.json()["custom_values"]}


async def _activity(action=None):
    async with SessionLocal() as db:
        q = select(AdminActivity)
        if action is not None:
            q = q.where(AdminActivity.action == action)
        return list((await db.execute(q)).scalars().all())


# --- FORM-2: the answer representations that already exist in the wild ------------------- #


async def test_legacy_answer_representations_round_trip_unchanged(client):
    """FORM-2: iOS sends strings, including `"true"`/`"false"`, numeric text, and comma-joined
    multi-select. Typed clients send real booleans, numbers, and arrays. Every one of those must
    survive ingest, a later PATCH, and the export byte-for-byte — the portal must not normalize
    the stored dataset."""
    o, token, ev = await _setup(client)
    spec = {
        "yes_string": ("boolean", "true"),
        "no_string": ("boolean", "false"),
        "yes_bool": ("boolean", False),  # a real False is an answer, not a blank
        "seats_text": ("number", "0"),
        "seats_zero": ("number", 0),
        "seats_num": ("number", 42),
        "stack_joined": ("multi_select", "Go,Rust"),  # the current iOS encoding
        "stack_array": ("multi_select", ["Go", "Rust"]),
        "unicode_text": ("text", "Café ☕ — 関心‍"),
    }
    fields = {}
    for i, (key, (field_type, _)) in enumerate(spec.items()):
        extra = {"options": ["Go", "Rust"]} if field_type == "multi_select" else {}
        fields[key] = await _field(client, o, ev, key, field_type=field_type, sort_order=i, **extra)
    lead = await _ingest(
        client,
        token,
        ev,
        _lead_body(
            custom_values=[
                {"field_id": fields[k]["id"], "key": k, "value": v} for k, (_, v) in spec.items()
            ]
        ),
    )
    expected = {k: v for k, (_, v) in spec.items()}
    assert await _values(client, o, lead["id"]) == expected
    exported = (await client.get(f"/v1/events/{ev}/export?format=json", headers=o)).json()
    assert exported["leads"][0]["custom_fields"] == expected
    # None of these shapes is "missing": a lead whose every answer is one of them is complete.
    assert lead["needs_review"] is False
    # The same shapes survive a queued PATCH of the whole active set.
    r = await client.patch(
        f"/v1/leads/{lead['id']}",
        json={
            "custom_values": [
                {"field_id": fields[k]["id"], "key": k, "value": v} for k, (_, v) in spec.items()
            ]
        },
        headers=o,
    )
    assert r.status_code == 200, r.text
    assert {cv["key"]: cv["value"] for cv in r.json()["custom_values"]} == expected


async def test_only_genuinely_empty_answers_count_as_missing(client):
    """FORM-2 names "empty required answers" as a compatibility fixture. A required question is
    answered by `false`, `0`, and `"0"`; it is NOT answered by `""`, whitespace, `null`, or an
    empty container. Getting this wrong either loses the review signal or flags every lead."""
    o, token, ev = await _setup(client)
    field = await _field(client, o, ev, "follow_up", field_type="text", required=True)
    cases = [
        ("false", False),  # the iOS string
        (False, False),  # a typed boolean
        (0, False),
        ("0", False),
        ("42", False),
        ("Go,Rust", False),
        (["Go"], False),
        ("", True),
        ("   ", True),
        ("\t\n", True),
        (None, True),
        ([], True),
        ({}, True),
    ]
    for i, (value, expect_review) in enumerate(cases):
        lead = await _ingest(
            client,
            token,
            ev,
            _lead_body(
                email=f"attendee{i}@example.com",
                custom_values=[{"field_id": field["id"], "key": "follow_up", "value": value}],
            ),
        )
        assert lead["needs_review"] is expect_review, (value, lead)
        # Nothing is ever dropped, whatever the review verdict.
        assert await _values(client, o, lead["id"]) == {"follow_up": value}
    # Omitting the answer entirely is also missing, and the capture still syncs.
    lead = await _ingest(client, token, ev, _lead_body(email="nobody@example.com"))
    assert lead["needs_review"] is True and lead["email"] == "nobody@example.com"
    # Review cannot be completed by blanking the answer: an explicit "" re-flags the lead.
    answered = await _ingest(
        client,
        token,
        ev,
        _lead_body(
            email="ok@example.com",
            custom_values=[{"field_id": field["id"], "key": "follow_up", "value": "yes"}],
        ),
    )
    assert answered["needs_review"] is False
    r = await client.patch(
        f"/v1/leads/{answered['id']}",
        json={
            "needs_review": False,
            "custom_values": [{"field_id": field["id"], "key": "follow_up", "value": "  "}],
        },
        headers=o,
    )
    assert r.status_code == 200 and r.json()["needs_review"] is True


async def test_a_question_added_after_capture_flags_review_without_losing_the_lead(client):
    """Acceptance 8: a missing NEW required answer produces review, not ingest loss, and the
    rest of the queued capture is stored exactly as sent."""
    o, token, ev = await _setup(client)
    queued = _lead_body(notes="met at booth", hot_flag=True)
    # The admin adds a required question while the phone is offline.
    new_required = await _field(client, o, ev, "budget", required=True)
    lead = await _ingest(client, token, ev, queued)
    assert lead["needs_review"] is True
    assert lead["notes"] == "met at booth" and lead["hot_flag"] is True
    assert lead["email"] == "ada@example.com" and lead["company"] == "Analytical Engines"
    # A replay of the same client_uuid is still idempotent, not a second flagged lead.
    again = await _ingest(client, token, ev, queued, expect=(200, 201))
    assert again["id"] == lead["id"] and again["needs_review"] is True
    # An explicit needs_review=true from the phone sticks even once the answer arrives.
    r = await client.patch(
        f"/v1/leads/{lead['id']}",
        json={
            "needs_review": True,
            "custom_values": [{"field_id": new_required["id"], "key": "budget", "value": "10k"}],
        },
        headers=o,
    )
    assert r.status_code == 200 and r.json()["needs_review"] is True
    # And a PATCH that omits custom_values entirely reads the stored answers to decide review.
    r = await client.patch(f"/v1/leads/{lead['id']}", json={"needs_review": False}, headers=o)
    assert r.status_code == 200 and r.json()["needs_review"] is False
    assert await _values(client, o, lead["id"]) == {"budget": "10k"}


async def test_appending_and_reordering_options_never_touches_stored_answers(client):
    """Acceptance 8: append-only option changes preserve old answers. The answers are free text
    in the database, so the proof is that the values (including a retired question's answer and
    an answer that is no longer offered in the new order) come back unchanged."""
    o, token, ev = await _setup(client)
    interest = await _field(
        client, o, ev, "interest", field_type="single_select", options=["A", "B"], sort_order=0
    )
    stack = await _field(
        client, o, ev, "stack", field_type="multi_select", options=["Go", "Rust"], sort_order=1
    )
    lead = await _ingest(
        client,
        token,
        ev,
        _lead_body(
            custom_values=[
                {"field_id": interest["id"], "key": "interest", "value": "B"},
                {"field_id": stack["id"], "key": "stack", "value": "Go,Rust"},
            ]
        ),
    )
    before = await _values(client, o, lead["id"])
    # Reorder AND append in one PATCH, for both select types.
    for field, options in ((interest, ["B", "A", "C"]), (stack, ["Rust", "Go", "Elixir"])):
        r = await client.patch(
            f"/v1/events/{ev}/custom-fields/{field['id']}", json={"options": options}, headers=o
        )
        assert r.status_code == 200, r.text
        assert r.json()["options"] == options
    assert await _values(client, o, lead["id"]) == before
    exported = (await client.get(f"/v1/events/{ev}/export?format=json", headers=o)).json()
    assert exported["leads"][0]["custom_fields"] == before
    # A previously stored answer that is not in the option list at all is still not rewritten:
    # the server never validates answers against the option list, past or present.
    r = await client.patch(
        f"/v1/leads/{lead['id']}",
        json={
            "custom_values": [
                {"field_id": interest["id"], "key": "interest", "value": "Z"},
                {"field_id": stack["id"], "key": "stack", "value": "Go,Rust"},
            ]
        },
        headers=o,
    )
    assert r.status_code == 200, r.text
    assert (await _values(client, o, lead["id"]))["interest"] == "Z"


# --- FORM-1: what a definition edit may and may not change ------------------------------- #


async def test_key_type_scope_and_order_are_rejected_by_the_edit_schema(client):
    """FORM-1 calls key, type, and scope immutable and gives order its own atomic route. The
    PATCH body forbids them outright, so a portal form that ships one gets a 422 rather than a
    silently ignored field."""
    o, _, ev = await _setup(client)
    field = await _field(client, o, ev, "interest")
    for bad in (
        {"key": "interest2"},
        {"field_type": "number"},
        {"scope": "event"},
        {"sort_order": 5},
        {"deleted_at": None},
        {"id": str(uuid.uuid4())},
    ):
        r = await client.patch(
            f"/v1/events/{ev}/custom-fields/{field['id']}", json=bad, headers=o
        )
        assert r.status_code == 422, (bad, r.text)
    after = (await client.get(f"/v1/events/{ev}/custom-fields", headers=o)).json()[0]
    assert after == field


async def test_an_explicit_null_in_the_edit_body_is_refused(client):
    """Like `LeadPatch`: omitting a field means "leave it", and none of label/required/options
    can be cleared, so an explicit null is a 422 rather than a silent no-op reported as saved."""
    o, _, ev = await _setup(client)
    field = await _field(client, o, ev, "interest", required=True)
    rev = await _revision(client, o, ev)
    for body in ({"label": None}, {"required": None}, {"options": None}):
        r = await client.patch(
            f"/v1/events/{ev}/custom-fields/{field['id']}", json=body, headers=o
        )
        assert r.status_code == 422, (body, r.text)
        assert "cannot be null" in r.text
    assert await _revision(client, o, ev) == rev
    assert await _activity("custom_field.updated") == []


async def test_creation_enforces_the_same_option_rules_as_the_editor(client):
    """FORM-1: "Reject new multi-select options containing commas", and FORM-2 names the comma
    as the iOS multi-select separator. Creation is where new options come from, so it runs the
    same cleaner as PATCH: trimmed, distinct, non-empty, no commas for multi-select. That also
    keeps the question editable afterwards (a padded option would otherwise freeze the list)."""
    o, _, ev = await _setup(client)
    r = await client.post(
        f"/v1/events/{ev}/custom-fields",
        json={
            "key": "stack",
            "label": "Stack",
            "field_type": "multi_select",
            "options": ["Go", "Rust,Python"],
        },
        headers=o,
    )
    assert r.status_code == 422 and "comma" in r.json()["detail"], r.text
    for bad in ([" A ", "a ", "A"], ["A", "  "], ["A", "A"]):
        r = await client.post(
            f"/v1/events/{ev}/custom-fields",
            json={"key": "interest", "label": "I", "field_type": "single_select", "options": bad},
            headers=o,
        )
        assert r.status_code == 422, (bad, r.text)
    # Stray spaces are trimmed, so the stored options and any later append line up.
    padded = await _field(
        client, o, ev, "interest", field_type="single_select", options=[" A ", "B"]
    )
    assert padded["options"] == ["A", "B"]
    r = await client.patch(
        f"/v1/events/{ev}/custom-fields/{padded['id']}",
        json={"options": ["A", "B", "C"]},
        headers=o,
    )
    assert r.status_code == 200 and r.json()["options"] == ["A", "B", "C"], r.text
    # Sending an empty list to a select question names the actual rule, not the superset one.
    r = await client.patch(
        f"/v1/events/{ev}/custom-fields/{padded['id']}", json={"options": []}, headers=o
    )
    assert r.status_code == 422 and "at least one option" in r.json()["detail"], r.text
    # Options on a non-select question are still refused by the edit route.
    text_field = await _field(client, o, ev, "notes2", field_type="text")
    r = await client.patch(
        f"/v1/events/{ev}/custom-fields/{text_field['id']}", json={"options": ["x"]}, headers=o
    )
    assert r.status_code == 422 and "Only choice questions" in r.json()["detail"]


async def test_a_retired_question_is_restored_before_it_is_edited(client):
    """FORM-1 "Retire: retain definition": the definition and its answers survive, but the
    editor works on the live form. A retired question is not found by PATCH (restore it first),
    the event revision does not move, and restore keeps the same UUID and key and accepts an
    appended option list."""
    o, token, ev = await _setup(client)
    await _field(client, o, ev, "live", sort_order=0)
    retired = await _field(
        client, o, ev, "interest", field_type="single_select", options=["A", "B"], sort_order=1
    )
    assert (
        await client.delete(f"/v1/events/{ev}/custom-fields/{retired['id']}", headers=o)
    ).status_code == 204
    rev = await _revision(client, o, ev)
    r = await client.patch(
        f"/v1/events/{ev}/custom-fields/{retired['id']}",
        json={"label": "Product interest", "required": True},
        headers=o,
    )
    assert r.status_code == 404, r.text
    assert r.json()["detail"] == "custom field not found"
    assert await _revision(client, o, ev) == rev
    # A missing event is reported as such, not as a missing field.
    r = await client.patch(
        f"/v1/events/{uuid.uuid4()}/custom-fields/{retired['id']}",
        json={"label": "x"},
        headers=o,
    )
    assert r.status_code == 404 and r.json()["detail"] == "event not found"
    # It stays off the form, and a fresh capture is not flagged by it.
    assert [f["key"] for f in (await client.get(f"/v1/events/{ev}", headers=o)).json()[
        "custom_fields"
    ]] == ["live"]
    lead = await _ingest(client, token, ev, _lead_body())
    assert lead["needs_review"] is False
    r = await client.post(
        f"/v1/events/{ev}/custom-fields",
        json={
            "key": "interest",
            "label": "Product interest",
            "field_type": "single_select",
            "options": ["A", "B", "C", "D"],
            "sort_order": 1,
        },
        headers=o,
    )
    assert r.status_code == 201, r.text
    assert r.json()["id"] == retired["id"] and r.json()["deleted_at"] is None
    assert r.json()["options"] == ["A", "B", "C", "D"]
    assert r.json()["label"] == "Product interest"
    assert {a.action for a in await _activity()} >= {
        "custom_field.created",
        "custom_field.retired",
        "custom_field.restored",
    }


async def test_restoring_over_a_live_sort_order_is_ordered_deterministically(client):
    """A restore carries the sort_order from its body, which can collide with a live question.
    OBSERVED: collisions are allowed and broken by key, and a later reorder cleans them up. The
    point of pinning it is that the list must never be unstable between two identical reads."""
    o, _, ev = await _setup(client)
    a = await _field(client, o, ev, "a", sort_order=0)
    b = await _field(client, o, ev, "b", sort_order=1)
    c = await _field(client, o, ev, "c", sort_order=2)
    assert (
        await client.delete(f"/v1/events/{ev}/custom-fields/{b['id']}", headers=o)
    ).status_code == 204
    rev = await _revision(client, o, ev)
    r = await client.put(
        f"/v1/events/{ev}/custom-fields/order",
        json={"expected_revision": rev, "field_ids": [c["id"], a["id"]]},
        headers=o,
    )
    assert r.status_code == 200 and [f["key"] for f in r.json()] == ["c", "a"]
    # c=0, a=1. Restore b at 0: two questions now share sort_order 0.
    restored = await client.post(
        f"/v1/events/{ev}/custom-fields",
        json={"key": "b", "label": "B", "field_type": "text", "sort_order": 0},
        headers=o,
    )
    assert restored.status_code == 201 and restored.json()["id"] == b["id"]
    listed = (await client.get(f"/v1/events/{ev}/custom-fields", headers=o)).json()
    assert [(f["key"], f["sort_order"]) for f in listed] == [("b", 0), ("c", 0), ("a", 1)]
    # Two identical reads agree (the tie-break is a key, not row order).
    again = (await client.get(f"/v1/events/{ev}/custom-fields", headers=o)).json()
    assert [f["key"] for f in again] == [f["key"] for f in listed]
    assert [f["key"] for f in (await client.get(f"/v1/events/{ev}", headers=o)).json()[
        "custom_fields"
    ]] == ["b", "c", "a"]
    # A reorder resolves the collision into a dense 0..n-1 order.
    rev = await _revision(client, o, ev)
    r = await client.put(
        f"/v1/events/{ev}/custom-fields/order",
        json={"expected_revision": rev, "field_ids": [a["id"], b["id"], c["id"]]},
        headers=o,
    )
    assert r.status_code == 200, r.text
    assert [(f["key"], f["sort_order"]) for f in r.json()] == [("a", 0), ("b", 1), ("c", 2)]


# --- concurrency: two admins, one revision ----------------------------------------------- #


async def test_two_admins_editing_one_question_produce_a_conflict_not_a_merge(client):
    """Acceptance 4 for questions. With the precondition exactly one edit lands and the other is
    told the revision moved; the question must never end up holding one admin's label and the
    other's required flag."""
    o, _, ev = await _setup(client)
    field = await _field(client, o, ev, "interest", field_type="single_select", options=["A"])
    rev = await _revision(client, o, ev)
    first, second = await asyncio.gather(
        client.patch(
            f"/v1/events/{ev}/custom-fields/{field['id']}",
            json={"label": "Alpha", "options": ["A", "X"], "expected_revision": rev},
            headers=o,
        ),
        client.patch(
            f"/v1/events/{ev}/custom-fields/{field['id']}",
            json={"label": "Beta", "required": True, "expected_revision": rev},
            headers=o,
        ),
    )
    winners = [r for r in (first, second) if r.status_code == 200]
    losers = [r for r in (first, second) if r.status_code != 200]
    assert len(winners) == 1, [(r.status_code, r.text) for r in (first, second)]
    assert losers[0].status_code == 409
    assert losers[0].json() == {"detail": "configuration_changed", "current_revision": rev + 1}
    saved = (await client.get(f"/v1/events/{ev}/custom-fields", headers=o)).json()[0]
    assert saved in (
        {**field, "label": "Alpha", "options": ["A", "X"]},
        {**field, "label": "Beta", "required": True},
    ), saved
    assert await _revision(client, o, ev) == rev + 1
    assert len(await _activity("custom_field.updated")) == 1


async def test_two_unconditional_edits_of_one_question_both_land_last_writer_wins(client):
    """The native API may omit the precondition (EVT-3). Both writes must then succeed, the
    revision must move once per write so an open portal form notices, and the row must hold one
    writer's value — never a torn mix or a 500 from the row lock."""
    o, _, ev = await _setup(client)
    field = await _field(client, o, ev, "interest")
    rev = await _revision(client, o, ev)
    results = await asyncio.gather(
        *[
            client.patch(
                f"/v1/events/{ev}/custom-fields/{field['id']}", json={"label": label}, headers=o
            )
            for label in ("Alpha", "Beta")
        ]
    )
    assert [r.status_code for r in results] == [200, 200], [r.text for r in results]
    saved = (await client.get(f"/v1/events/{ev}/custom-fields", headers=o)).json()[0]
    assert saved["label"] in ("Alpha", "Beta")
    assert await _revision(client, o, ev) == rev + 2
    assert len(await _activity("custom_field.updated")) == 2


async def test_a_reorder_racing_a_new_question_leaves_a_consistent_order(client):
    """A reorder is built from the active set the admin could see. If a question is added at the
    same revision, one of the two must lose — a reorder that silently ignored the new question
    would leave it out of the saved order."""
    o, _, ev = await _setup(client)
    a = await _field(client, o, ev, "a", sort_order=0)
    b = await _field(client, o, ev, "b", sort_order=1)
    rev = await _revision(client, o, ev)
    order, add = await asyncio.gather(
        client.put(
            f"/v1/events/{ev}/custom-fields/order",
            json={"expected_revision": rev, "field_ids": [b["id"], a["id"]]},
            headers=o,
        ),
        client.post(
            f"/v1/events/{ev}/custom-fields",
            json={
                "key": "late",
                "label": "Late",
                "field_type": "text",
                "sort_order": 2,
                "expected_revision": rev,
            },
            headers=o,
        ),
    )
    outcomes = sorted([order.status_code, add.status_code])
    assert outcomes in ([200, 409], [201, 409]), (order.status_code, add.status_code, order.text)
    loser = order if order.status_code == 409 else add
    assert loser.json() == {"detail": "configuration_changed", "current_revision": rev + 1}
    assert await _revision(client, o, ev) == rev + 1
    listed = (await client.get(f"/v1/events/{ev}/custom-fields", headers=o)).json()
    keys = [f["key"] for f in listed]
    assert sorted(keys) == (["a", "b", "late"] if add.status_code == 201 else ["a", "b"])
    if order.status_code == 200:
        assert keys == ["b", "a"]


# --- the retired listing is an admin view, not a new data path --------------------------- #


async def test_include_retired_is_admin_only_however_it_is_spelled(client):
    """A member must not read retired definitions through any truthy spelling of the flag, and
    the unflagged response every mobile client already depends on must not change shape."""
    o, _, ev = await _setup(client)
    live = await _field(client, o, ev, "live")
    old = await _field(client, o, ev, "old")
    assert (
        await client.delete(f"/v1/events/{ev}/custom-fields/{old['id']}", headers=o)
    ).status_code == 204
    member, _ = await _member(client)
    for spelling in ("true", "1", "yes", "on", "True"):
        r = await client.get(
            f"/v1/events/{ev}/custom-fields?include_retired={spelling}", headers=member
        )
        assert r.status_code == 403, (spelling, r.status_code, r.text)
    # An explicit false is the default view and stays open to every signed-in user.
    for spelling in ("false", "0", "no"):
        r = await client.get(
            f"/v1/events/{ev}/custom-fields?include_retired={spelling}", headers=member
        )
        assert r.status_code == 200 and [f["key"] for f in r.json()] == ["live"], spelling
    # The additive `deleted_at` is present and null on the live paths (it must not break a
    # strict mobile decoder by being absent on some routes and present on others).
    default = (await client.get(f"/v1/events/{ev}/custom-fields", headers=member)).json()
    detail = (await client.get(f"/v1/events/{ev}", headers=member)).json()["custom_fields"]
    assert default == detail == [{**live, "deleted_at": None}]
    # An unknown event is a 404 for both variants, and the role check does not leak its
    # existence to a member by answering 403 first.
    ghost = uuid.uuid4()
    assert (
        await client.get(f"/v1/events/{ghost}/custom-fields?include_retired=true", headers=member)
    ).status_code == 404
    assert (
        await client.get(f"/v1/events/{ghost}/custom-fields", headers=o)
    ).status_code == 404


async def test_question_routes_refuse_members_and_other_events(client):
    """The two new writers carry the same role gate and the same event scoping as the rest of
    the configuration routes: a member cannot reorder, and neither route may reach across
    events (a 404, never an edit of the other event's question)."""
    o, token, ev = await _setup(client)
    field = await _field(client, o, ev, "interest")
    other = (
        await client.post(
            "/v1/events",
            json={"name": "Other", "timezone": "UTC", "starts_at": "2027-01-01"},
            headers=o,
        )
    ).json()
    foreign = await _field(client, o, other["id"], "foreign")
    rev = await _revision(client, o, ev)
    member, _ = await _member(client)
    assert (
        await client.put(
            f"/v1/events/{ev}/custom-fields/order",
            json={"expected_revision": rev, "field_ids": [field["id"]]},
            headers=member,
        )
    ).status_code == 403
    # Another event's question: 404 from the edit route, 422 from the order route (it is not a
    # member of this event's active set).
    assert (
        await client.patch(
            f"/v1/events/{ev}/custom-fields/{foreign['id']}", json={"label": "Z"}, headers=o
        )
    ).status_code == 404
    assert (
        await client.put(
            f"/v1/events/{ev}/custom-fields/order",
            json={"expected_revision": rev, "field_ids": [foreign["id"]]},
            headers=o,
        )
    ).status_code == 422
    # An unknown event is a 404 on both, not a 422 about the body.
    ghost = uuid.uuid4()
    assert (
        await client.patch(
            f"/v1/events/{ghost}/custom-fields/{field['id']}", json={"label": "Z"}, headers=o
        )
    ).status_code == 404
    assert (
        await client.put(
            f"/v1/events/{ghost}/custom-fields/order",
            json={"expected_revision": 1, "field_ids": [field["id"]]},
            headers=o,
        )
    ).status_code == 404
    # Nothing above moved the revision or the definition.
    assert await _revision(client, o, ev) == rev
    assert (await client.get(f"/v1/events/{ev}/custom-fields", headers=o)).json() == [field]
    assert (await client.get(f"/v1/events/{other['id']}/custom-fields", headers=o)).json() == [
        foreign
    ]


async def test_administration_records_carry_names_and_counts_not_answers(client):
    """AUDIT-1 for the two new actions: an edit and a reorder must be reconstructible from who,
    what, and which field names — never the label text, the option values, or an attendee's
    answer."""
    o, token, ev = await _setup(client)
    a = await _field(
        client, o, ev, "a", field_type="single_select", options=["Alpha"], sort_order=0
    )
    b = await _field(client, o, ev, "b", sort_order=1)
    await _ingest(
        client,
        token,
        ev,
        _lead_body(custom_values=[{"field_id": a["id"], "key": "a", "value": "Alpha"}]),
    )
    r = await client.patch(
        f"/v1/events/{ev}/custom-fields/{a['id']}",
        json={"label": "Секрет", "options": ["Alpha", "Omega"], "required": True},
        headers={**o, "X-Request-ID": "edit-1"},
    )
    assert r.status_code == 200, r.text
    rev = await _revision(client, o, ev)
    r = await client.put(
        f"/v1/events/{ev}/custom-fields/order",
        json={"expected_revision": rev, "field_ids": [b["id"], a["id"]]},
        headers={**o, "X-Request-ID": "order-1"},
    )
    assert r.status_code == 200, r.text
    rows = {row.action: row for row in await _activity()}
    edit, order = rows["custom_field.updated"], rows["custom_field.reordered"]
    assert edit.changed_fields == ["label", "options", "required"]
    assert edit.target_type == "custom_field" and edit.target_id == uuid.UUID(a["id"])
    assert edit.request_id == "edit-1" and edit.outcome == "succeeded"
    assert order.changed_fields == ["sort_order"] and order.counts == {"custom_fields": 2}
    assert order.target_type == "event" and order.request_id == "order-1"
    for row in rows.values():
        blob = str({k: v for k, v in row.__dict__.items() if not k.startswith("_")})
        for secret in ("Секрет", "Omega", "Alpha", "ada@example.com", "Lovelace"):
            assert secret not in blob, (row.action, secret, blob)


async def test_a_partial_custom_values_patch_still_replaces_the_whole_active_set(client):
    """FORM-2 keeps the whole-active-set replacement contract for active answers while making
    retired answers individually addressable. The sharp edge of combining the two: a PATCH that
    carries ONLY a retired answer erases every active answer and re-opens review. Pinned as
    observed — see the report; a partial client would lose data here without any error."""
    o, token, ev = await _setup(client)
    required = await _field(client, o, ev, "budget", required=True, sort_order=0)
    optional = await _field(client, o, ev, "interest", sort_order=1)
    gone = await _field(client, o, ev, "legacy", sort_order=2)
    lead = await _ingest(
        client,
        token,
        ev,
        _lead_body(
            custom_values=[
                {"field_id": required["id"], "key": "budget", "value": "10k"},
                {"field_id": optional["id"], "key": "interest", "value": "Platform"},
                {"field_id": gone["id"], "key": "legacy", "value": "old"},
            ]
        ),
    )
    assert lead["needs_review"] is False
    assert (
        await client.delete(f"/v1/events/{ev}/custom-fields/{gone['id']}", headers=o)
    ).status_code == 204
    # Only the retired answer is supplied: the active answers go, review comes back on.
    r = await client.patch(
        f"/v1/leads/{lead['id']}",
        json={
            "needs_review": False,
            "custom_values": [{"field_id": gone["id"], "key": "legacy", "value": "new"}],
        },
        headers=o,
    )
    assert r.status_code == 200, r.text
    assert r.json()["needs_review"] is True
    assert await _values(client, o, lead["id"]) == {"legacy": "new"}
    # An empty list is the same contract: the active set is cleared, retired answers stay.
    r = await client.patch(f"/v1/leads/{lead['id']}", json={"custom_values": []}, headers=o)
    assert r.status_code == 200, r.text
    assert await _values(client, o, lead["id"]) == {"legacy": "new"}
    # Omitting custom_values entirely leaves every answer alone.
    r = await client.patch(f"/v1/leads/{lead['id']}", json={"notes": "n"}, headers=o)
    assert r.status_code == 200 and await _values(client, o, lead["id"]) == {"legacy": "new"}


async def test_a_queued_capture_and_a_queued_edit_both_survive_a_schema_change(client):
    """Acceptance 7 and 8 together, in the order a real booth produces them: the admin retires
    one question and adds a required one while a phone is offline, then the phone syncs the
    capture and the edit it queued against the OLD form. Nothing is rejected, nothing is lost,
    and review is the only consequence."""
    o, token, ev = await _setup(client)
    retired = await _field(client, o, ev, "legacy", sort_order=0)
    other = (
        await client.post(
            "/v1/events",
            json={"name": "Other", "timezone": "UTC", "starts_at": "2027-01-01"},
            headers=o,
        )
    ).json()
    foreign = await _field(client, o, other["id"], "legacy")
    assert (
        await client.delete(f"/v1/events/{ev}/custom-fields/{retired['id']}", headers=o)
    ).status_code == 204
    added = await _field(client, o, ev, "budget", required=True, sort_order=1)
    # 1. The queued capture, built against the old form.
    lead = await _ingest(
        client,
        token,
        ev,
        _lead_body(custom_values=[{"field_id": retired["id"], "key": "legacy", "value": "old"}]),
    )
    assert lead["needs_review"] is True
    assert await _values(client, o, lead["id"]) == {"legacy": "old"}
    # 2. The queued edit, also built against the old form, clearing review.
    r = await client.patch(
        f"/v1/leads/{lead['id']}",
        json={
            "needs_review": False,
            "notes": "met at booth",
            "custom_values": [{"field_id": retired["id"], "key": "legacy", "value": "corrected"}],
        },
        headers=o,
    )
    assert r.status_code == 200, r.text
    assert r.json()["needs_review"] is True and r.json()["notes"] == "met at booth"
    assert await _values(client, o, lead["id"]) == {"legacy": "corrected"}
    # 3. The refreshed form answers the new question and review completes.
    r = await client.patch(
        f"/v1/leads/{lead['id']}",
        json={
            "needs_review": False,
            "custom_values": [{"field_id": added["id"], "key": "budget", "value": "10k"}],
        },
        headers=o,
    )
    assert r.status_code == 200 and r.json()["needs_review"] is False
    assert await _values(client, o, lead["id"]) == {"legacy": "corrected", "budget": "10k"}
    # 4. The other event's question with the same key is still refused on both paths.
    assert (
        await client.patch(
            f"/v1/leads/{lead['id']}",
            json={"custom_values": [{"field_id": foreign["id"], "key": "legacy", "value": "x"}]},
            headers=o,
        )
    ).status_code == 422
    body = _lead_body(
        email="other@example.com",
        custom_values=[{"field_id": foreign["id"], "key": "legacy", "value": "x"}],
    )
    await _ingest(client, token, ev, body, expect=(422,))
    exported = (await client.get(f"/v1/events/{ev}/export?format=json", headers=o)).json()
    assert exported["leads"][0]["custom_fields"] == {"legacy": "corrected", "budget": "10k"}


async def test_label_boundaries_and_the_empty_order_are_handled_at_the_edges(client):
    """FORM-1 puts the label at 1-120 *trimmed* characters. The schema bound and the trimmed
    bound are two different checks and a whitespace-only label only trips the second one."""
    o, _, ev = await _setup(client)
    field = await _field(client, o, ev, "interest")
    for bad in ("", "   ", "\t\n ", "x" * 121, " " + "y" * 120 + " "):
        r = await client.patch(
            f"/v1/events/{ev}/custom-fields/{field['id']}", json={"label": bad}, headers=o
        )
        assert r.status_code == 422, (repr(bad), r.text)
    for good, saved in (("x", "x"), ("z" * 120, "z" * 120), ("  Interest  ", "Interest")):
        r = await client.patch(
            f"/v1/events/{ev}/custom-fields/{field['id']}", json={"label": good}, headers=o
        )
        assert r.status_code == 200, (repr(good), r.text)
        assert r.json()["label"] == saved
    # Reordering an event with no active questions is a no-op, not a 422 or a revision bump.
    empty = (
        await client.post(
            "/v1/events",
            json={"name": "Empty", "timezone": "UTC", "starts_at": "2027-01-01"},
            headers=o,
        )
    ).json()
    rev = empty["configuration_revision"]
    r = await client.put(
        f"/v1/events/{empty['id']}/custom-fields/order",
        json={"expected_revision": rev, "field_ids": []},
        headers=o,
    )
    assert r.status_code == 200 and r.json() == []
    assert await _revision(client, o, empty["id"]) == rev


async def test_a_refused_edit_changes_nothing_at_all(client):
    """A refused edit must not persist half of itself. The API rolls back on a 422, but the
    portal renders a refused edit as a normal page and the session commits, so the core
    operation validates everything before it assigns anything."""
    from app.core import events as configuration
    from app.database import SessionLocal
    from app.deps import CurrentUser
    from app.models import EventCustomField

    o, _, ev = await _setup(client)
    field = await _field(
        client, o, ev, "interest", field_type="single_select", options=["A", "B"]
    )
    owner_id = next(
        u["id"] for u in (await client.get("/v1/users", headers=o)).json() if u["role"] == "owner"
    )
    async with SessionLocal() as db, db.begin():
        with pytest.raises(configuration.EventInvalid):
            await configuration.update_field(
                db,
                actor=CurrentUser(id=uuid.UUID(owner_id), role="owner"),
                request_id="t",
                event_id=uuid.UUID(ev),
                field_id=uuid.UUID(field["id"]),
                expected_revision=None,
                label="Renamed by a refused edit",
                required=True,
                options=["A"],  # drops B: refused
            )
        # Still inside the same session: nothing was assigned before the refusal.
        row = await db.get(EventCustomField, uuid.UUID(field["id"]))
        assert row.label == field["label"] and row.required is False
        assert list(row.options) == ["A", "B"]


async def test_options_follow_the_same_character_rule_as_labels(client):
    """A NUL byte in an option would 500 on the JSONB write; both create and edit refuse it."""
    o, _, ev = await _setup(client)
    r = await client.post(
        f"/v1/events/{ev}/custom-fields",
        json={"key": "k", "label": "K", "field_type": "single_select", "options": ["A\x00B", "C"]},
        headers=o,
    )
    assert r.status_code == 422 and "control characters" in r.json()["detail"], r.text
    field = await _field(client, o, ev, "interest", field_type="single_select", options=["A"])
    r = await client.patch(
        f"/v1/events/{ev}/custom-fields/{field['id']}",
        json={"options": ["A", "B\u200b"]},  # zero-width space (Cf)
        headers=o,
    )
    assert r.status_code == 422 and "control characters" in r.json()["detail"], r.text


async def test_options_belong_to_select_questions_only(client):
    """Options on a text, number, or boolean question would be stored, never shown, and never
    editable again, so creation refuses them the way the editor does."""
    o, _, ev = await _setup(client)
    for field_type in ("text", "number", "boolean"):
        r = await client.post(
            f"/v1/events/{ev}/custom-fields",
            json={
                "key": f"k_{field_type}",
                "label": "K",
                "field_type": field_type,
                "options": ["x"],
            },
            headers=o,
        )
        assert r.status_code == 422 and "Only choice questions" in r.json()["detail"], r.text
    # An empty list is the same as no options for a non-select question.
    r = await client.post(
        f"/v1/events/{ev}/custom-fields",
        json={"key": "notes", "label": "Notes", "field_type": "text", "options": []},
        headers=o,
    )
    assert r.status_code == 201 and r.json()["options"] is None, r.text


async def test_restore_field_needs_a_retired_id(client):
    """`restore_field` is the one restore operation both transports use: an active id or an
    unknown id is not found, and a restore lands after the highest sort order."""
    from app.core import events as configuration
    from app.database import SessionLocal
    from app.deps import CurrentUser

    o, _, ev = await _setup(client)
    a = await _field(client, o, ev, "a", sort_order=10)
    b = await _field(client, o, ev, "b", sort_order=20)
    owner_id = next(
        u["id"] for u in (await client.get("/v1/users", headers=o)).json() if u["role"] == "owner"
    )
    actor = CurrentUser(id=uuid.UUID(owner_id), role="owner")
    gone = await client.delete(f"/v1/events/{ev}/custom-fields/{a['id']}", headers=o)
    assert gone.status_code == 204
    async with SessionLocal() as db, db.begin():
        for bad in (uuid.UUID(b["id"]), uuid.uuid4()):
            with pytest.raises(configuration.EventNotFound):
                await configuration.restore_field(
                    db,
                    actor=actor,
                    request_id="t",
                    event_id=uuid.UUID(ev),
                    field_id=bad,
                    expected_revision=None,
                )
        restored = await configuration.restore_field(
            db,
            actor=actor,
            request_id="t",
            event_id=uuid.UUID(ev),
            field_id=uuid.UUID(a["id"]),
            expected_revision=None,
        )
        assert restored.id == uuid.UUID(a["id"]) and restored.deleted_at is None
        assert restored.sort_order == 21
    detail = (await client.get(f"/v1/events/{ev}", headers=o)).json()
    assert [f["key"] for f in detail["custom_fields"]] == ["b", "a"]
