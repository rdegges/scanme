"""GET /v1/events/{id}/leads lists primary leads only, so the phone's list, the event stats,
and the export count the same leads. The phone treats a response with count == len(leads) as
complete and removes any synced local lead missing from it, so every way a lead can become a
duplicate (OCR in the worker, an email already on file at ingest) must be left out here too.
"""

import uuid

from tests.helpers import auth
from tests.test_extraction import _ingest_photo, _patch_storage, _run_worker, _setup, _use_stub


async def _post(client, token, event_id, **body):
    payload = {
        "client_uuid": str(uuid.uuid4()),
        "captured_at": "2026-05-04T10:00:00-07:00",
        "source_type": "manual",
        **body,
    }
    r = await client.post(
        f"/v1/events/{event_id}/leads",
        json=payload,
        headers={**auth(token), "Idempotency-Key": payload["client_uuid"]},
    )
    assert r.status_code in (200, 201), r.text
    return r


async def _list(client, token, event_id, query=""):
    r = await client.get(f"/v1/events/{event_id}/leads{query}", headers=auth(token))
    assert r.status_code == 200, r.text
    return r.json()


async def _surface_counts(client, token, event_id):
    listed = await _list(client, token, event_id)
    assert listed["count"] == len(listed["leads"])  # complete, so the phone may reconcile
    stats = (await client.get(f"/v1/events/{event_id}/stats", headers=auth(token))).json()
    mine = (await client.get(f"/v1/events/{event_id}/stats/me", headers=auth(token))).json()
    export = (
        await client.get(f"/v1/events/{event_id}/export?format=json", headers=auth(token))
    ).json()
    return {
        "list": listed["count"],
        "stats": stats["total_leads"],
        "stats_me": mine["my_leads"],
        "export": export["count"],
    }


async def test_ingest_time_duplicate_photo_is_left_out_of_the_list(client, monkeypatch):
    """The second dedup path: a photo that already carries a known email is stored as a
    duplicate at ingest (201, not via the worker). It must be left out like a worker one."""
    _use_stub(monkeypatch)
    _patch_storage(monkeypatch, b"badge")
    token, event_id = await _setup(client)
    primary = (await _post(client, token, event_id, email="jane@acme.com")).json()["id"]
    dup, _ = await _ingest_photo(client, token, event_id, email="Jane@Acme.com")
    detail = (await client.get(f"/v1/leads/{dup}", headers=auth(token))).json()
    assert detail["dedup_state"] == "duplicate"

    listed = await _list(client, token, event_id)
    assert [lead["id"] for lead in listed["leads"]] == [primary]
    assert listed["count"] == 1


async def test_list_stats_and_export_agree_across_every_duplicate_path(client, monkeypatch):
    _use_stub(monkeypatch)
    _patch_storage(monkeypatch, b"same badge")  # canned card: one email for both photos
    token, event_id = await _setup(client)
    jane = (await _post(client, token, event_id, email="jane@acme.com")).json()["id"]
    replay = await _post(client, token, event_id, email="JANE@acme.com")  # email dedup, no row
    assert replay.status_code == 200 and replay.json()["id"] == jane
    await _ingest_photo(client, token, event_id, email="jane@acme.com")  # ingest-time duplicate
    first, first_key = await _ingest_photo(client, token, event_id)
    second, second_key = await _ingest_photo(client, token, event_id)
    await _run_worker(client, token, first, first_key)
    await _run_worker(client, token, second, second_key)  # worker-marked duplicate
    emailless = (await _post(client, token, event_id, company="USN")).json()["id"]

    listed = await _list(client, token, event_id)
    assert {lead["id"] for lead in listed["leads"]} == {jane, first, emailless}
    assert all(lead["dedup_state"] == "primary" for lead in listed["leads"])
    assert await _surface_counts(client, token, event_id) == {
        "list": 3, "stats": 3, "stats_me": 3, "export": 3,
    }


async def test_needs_review_filter_also_leaves_out_flagged_duplicates(client, monkeypatch):
    """Both filter values keep the primary-only rule; the flagged duplicate must not reappear
    through ?needs_review=true (the review count only counts primary leads)."""
    _use_stub(monkeypatch)
    _patch_storage(monkeypatch, b"badge")
    token, event_id = await _setup(client)
    primary = (await _post(client, token, event_id, email="jane@acme.com", last_name="Doe",
                           company="Acme")).json()["id"]
    dup, _ = await _ingest_photo(client, token, event_id, email="jane@acme.com")
    for lead_id in (primary, dup):
        r = await client.patch(
            f"/v1/leads/{lead_id}", json={"needs_review": True}, headers=auth(token)
        )
        assert r.status_code == 200, r.text

    flagged = await _list(client, token, event_id, "?needs_review=true")
    assert [lead["id"] for lead in flagged["leads"]] == [primary]
    assert flagged["count"] == 1
    clear = await _list(client, token, event_id, "?needs_review=false")
    assert clear["leads"] == [] and clear["count"] == 0


async def test_list_keeps_newest_first_order_with_duplicates_removed(client, monkeypatch):
    _use_stub(monkeypatch)
    _patch_storage(monkeypatch, b"badge")
    token, event_id = await _setup(client)
    old = (await _post(client, token, event_id, email="a@ex.com",
                       captured_at="2026-05-04T09:00:00-07:00")).json()["id"]
    await _ingest_photo(client, token, event_id, email="a@ex.com",
                        captured_at="2026-05-04T10:00:00-07:00")  # duplicate, in the middle
    new = (await _post(client, token, event_id, email="b@ex.com",
                       captured_at="2026-05-04T11:00:00-07:00")).json()["id"]

    listed = await _list(client, token, event_id)
    assert [lead["id"] for lead in listed["leads"]] == [new, old]


async def test_a_listed_out_duplicate_is_still_reachable_by_id(client, monkeypatch):
    """The phone polls extraction for its own capture by id right after ingest; leaving the
    duplicate out of the list must not hide it from the per-lead endpoints."""
    _use_stub(monkeypatch)
    _patch_storage(monkeypatch, b"badge")
    token, event_id = await _setup(client)
    await _post(client, token, event_id, email="jane@acme.com")
    dup, _ = await _ingest_photo(client, token, event_id, email="jane@acme.com")

    assert (await client.get(f"/v1/leads/{dup}", headers=auth(token))).status_code == 200
    poll = await client.get(f"/v1/leads/{dup}/extraction", headers=auth(token))
    assert poll.status_code == 200 and poll.json()["lead_id"] == dup


async def test_surfaces_still_agree_after_the_primary_is_deleted(client, monkeypatch):
    """Deleting the primary leaves its duplicate row behind. Whatever the product decides for
    that row (today it stays a duplicate), the list, stats, and export must count it the same."""
    _use_stub(monkeypatch)
    _patch_storage(monkeypatch, b"badge")
    token, event_id = await _setup(client)
    primary = (await _post(client, token, event_id, email="jane@acme.com")).json()["id"]
    dup, _ = await _ingest_photo(client, token, event_id, email="jane@acme.com")
    r = await client.delete(f"/v1/leads/{primary}", headers=auth(token))
    assert r.status_code == 204, r.text

    counts = await _surface_counts(client, token, event_id)
    assert len(set(counts.values())) == 1, counts
    assert (await client.get(f"/v1/leads/{dup}", headers=auth(token))).status_code == 200
