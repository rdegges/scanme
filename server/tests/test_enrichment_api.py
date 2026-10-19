"""Enrichment through the API (spec ENR-2): the auto-enrich switch on events, the triggers on
ingest and extraction, and `LeadOut.enrichment`. The stub provider only; fictional people."""

import json
import uuid

import pytest
from sqlalchemy import event as sa_event
from sqlalchemy import select

from app.config import settings
from app.core import enrichment_jobs
from app.database import SessionLocal, engine
from app.models import EnrichmentJob
from tests.helpers import auth, create_event, otp_login
from tests.test_extraction import _ingest_photo, _patch_storage, _run_worker, _use_stub
from tests.test_web_auth import browser as browser  # noqa: PLC0414 — reused fixture
from tests.test_web_auth import web_login
from tests.test_web_events import _post


@pytest.fixture
def enrich_on(monkeypatch):
    monkeypatch.setattr(settings, "enrichment_provider", "stub")
    monkeypatch.setattr(settings, "enrichment_daily_cap", 100)


async def _setup(client):
    token = (await otp_login(client, "owner@example.com"))["access_token"]
    event_id = (await create_event(client, token))["id"]
    r = await client.patch(
        f"/v1/events/{event_id}", json={"auto_enrich": True}, headers=auth(token)
    )
    assert r.status_code == 200, r.text
    assert r.json()["auto_enrich"] is True
    return token, event_id


def _body(**over):
    body = {
        "client_uuid": str(uuid.uuid4()), "captured_at": "2026-05-04T10:15:00-07:00",
        "source_type": "manual", "first_name": "Pat", "last_name": "Lane",
        "company": "Fictional Co",
    }
    return body | over


async def _ingest(client, token, event_id, body, *, key=None, expect=201):
    r = await client.post(
        f"/v1/events/{event_id}/leads", json=body,
        headers={**auth(token), "Idempotency-Key": key or body["client_uuid"]},
    )
    assert r.status_code == expect, r.text
    return r.json()


async def _job_states(lead_id) -> list[str]:
    async with SessionLocal() as db:
        return list(
            (
                await db.execute(
                    select(EnrichmentJob.state).where(EnrichmentJob.lead_id == uuid.UUID(lead_id))
                )
            ).scalars()
        )


# --- the event switch ---------------------------------------------------------------------- #


async def test_auto_enrich_is_off_by_default_and_round_trips(client):
    token = (await otp_login(client, "owner@example.com"))["access_token"]
    event = await create_event(client, token)
    assert event["auto_enrich"] is False
    r = await client.post("/v1/events", headers=auth(token), json={
        "name": "Enriched", "timezone": "UTC", "starts_at": "2026-05-04", "auto_enrich": True,
    })
    assert r.status_code == 201 and r.json()["auto_enrich"] is True
    enriched = r.json()
    r = await client.patch(
        f"/v1/events/{event['id']}", json={"auto_enrich": None}, headers=auth(token)
    )
    assert r.status_code == 422
    r = await client.patch(
        f"/v1/events/{enriched['id']}", json={"auto_enrich": False}, headers=auth(token)
    )
    assert r.json()["auto_enrich"] is False
    assert r.json()["configuration_revision"] == enriched["configuration_revision"] + 1
    detail = (await client.get(f"/v1/events/{event['id']}", headers=auth(token))).json()
    assert detail["auto_enrich"] is False


async def test_duplicating_an_event_copies_its_auto_enrich_switch(client):
    token, event_id = await _setup(client)
    source = (await client.get(f"/v1/events/{event_id}", headers=auth(token))).json()
    r = await client.post(
        f"/v1/events/{event_id}/duplicate", headers=auth(token),
        json={"source_revision": source["configuration_revision"], "name": "Copy",
              "starts_at": "2026-06-01"},
    )
    assert r.status_code == 201, r.text
    assert r.json()["auto_enrich"] is True


async def test_a_portal_duplicate_gets_the_switch_the_admin_submits(browser, client):
    """The portal's duplicate form shows the source's auto-enrich switch, and the copy gets
    what the admin submits: a copy never starts paid lookups the admin did not see."""
    token, event_id = await _setup(client)  # auto_enrich on, revision 2
    await web_login(browser, "owner@example.com")
    for name, box, expected in (("Portal copy", "", False), ("Portal copy on", "on", True)):
        form = await browser.get(f"/admin/events/{event_id}/duplicate")
        assert form.status_code == 200, form.text
        assert 'name="auto_enrich" type="checkbox" checked' in form.text  # the source's value
        r = await _post(
            browser, f"/admin/events/{event_id}/duplicate", form, expected_revision="2",
            name=name, starts_at="2027-05-03", ends_at="", timezone="UTC",
            location="", description="", campaign_name="", auto_enrich=box,
        )
        assert r.status_code == 303, r.text
        new_id = r.headers["location"].split("/admin/events/")[1].split("?")[0]
        copy = (await client.get(f"/v1/events/{new_id}", headers=auth(token))).json()
        assert (copy["name"], copy["auto_enrich"]) == (name, expected)


# --- the triggers -------------------------------------------------------------------------- #


async def test_a_manual_lead_without_email_says_queued_in_its_ingest_response(client, enrich_on):
    token, event_id = await _setup(client)
    out = await _ingest(client, token, event_id, _body())
    assert out["enrichment"]["state"] == "queued"
    assert out["enrichment"]["simulated"] is False  # no provider has answered yet
    assert await _job_states(out["id"]) == ["queued"]


async def test_no_job_without_the_switch_an_email_missing_or_the_provider(client, monkeypatch):
    monkeypatch.setattr(settings, "enrichment_provider", "stub")
    monkeypatch.setattr(settings, "enrichment_daily_cap", 100)
    token, event_id = await _setup(client)
    with_email = await _ingest(client, token, event_id, _body(email="pat@fictional.example"))
    assert with_email["enrichment"] is None
    off = (await create_event(client, token, name="Switch off"))["id"]
    assert (await _ingest(client, token, off, _body()))["enrichment"] is None
    monkeypatch.setattr(settings, "enrichment_provider", "disabled")
    assert (await _ingest(client, token, event_id, _body()))["enrichment"] is None


async def test_a_batch_queues_each_lead_once(client, enrich_on):
    token, event_id = await _setup(client)
    items = [_body(), _body(last_name="Moss")]
    r = await client.post(
        f"/v1/events/{event_id}/leads:batch", json=items, headers=auth(token)
    )
    assert r.status_code == 200, r.text
    results = r.json()["results"]
    assert [x["lead"]["enrichment"]["state"] for x in results] == ["queued", "queued"]
    # The same captures flushed again replay their receipts (client_uuid is the key): no
    # second job.
    r = await client.post(
        f"/v1/events/{event_id}/leads:batch", json=items, headers=auth(token)
    )
    assert r.json()["results"] == results
    for item in results:
        assert await _job_states(item["lead"]["id"]) == ["queued"]


async def test_an_idempotent_replay_queues_nothing_more(client, enrich_on):
    token, event_id = await _setup(client)
    body = _body()
    first = await _ingest(client, token, event_id, body)
    replay = await _ingest(client, token, event_id, body)
    assert replay == first
    other_key = await _ingest(
        client, token, event_id, body, key=str(uuid.uuid4()), expect=200
    )
    assert other_key["id"] == first["id"]
    assert await _job_states(first["id"]) == ["queued"]


@pytest.mark.usefixtures("enrich_on")
async def test_a_photo_lead_is_queued_once_extraction_finds_no_email(client, monkeypatch):
    _use_stub(monkeypatch)
    image = {"fields": {"first_name": "Pat", "last_name": "Lane", "company": "Fictional Co"},
             "overall_confidence": 0.95}
    _patch_storage(monkeypatch, json.dumps(image).encode())
    token, event_id = await _setup(client)
    lead_id, key = await _ingest_photo(client, token, event_id)
    assert await _job_states(lead_id) == []  # nothing to look up before extraction
    poll = await _run_worker(client, token, lead_id, key)
    assert poll["extraction_state"] == "needs_review"
    lead = (await client.get(f"/v1/leads/{lead_id}", headers=auth(token))).json()
    assert lead["enrichment"]["state"] == "queued"
    await enrichment_jobs.run_due()
    lead = (await client.get(f"/v1/leads/{lead_id}", headers=auth(token))).json()
    assert lead["email"] == "pat.lane@fictionalco.example"
    assert lead["needs_review"] is False  # 0.95 clears extraction's own threshold
    assert lead["enrichment"] | {"finished_at": None} == {
        "state": "done", "decision": "agreed", "email": "pat.lane@fictionalco.example",
        "confidence": 0.93, "providers": ["sumble", "claude"], "reason": "providers_agree",
        "written": True, "simulated": True, "finished_at": None,
    }


async def test_a_photo_lead_with_an_email_is_not_queued(client, monkeypatch, enrich_on):
    _use_stub(monkeypatch)
    _patch_storage(monkeypatch, b"canned")  # the stub's card prints an email
    token, event_id = await _setup(client)
    lead_id, key = await _ingest_photo(client, token, event_id)
    await _run_worker(client, token, lead_id, key)
    assert await _job_states(lead_id) == []


# --- LeadOut.enrichment -------------------------------------------------------------------- #


async def test_lead_out_never_ships_a_consumer_mail_candidate(client, enrich_on):
    token, event_id = await _setup(client)
    out = await _ingest(client, token, event_id, _body(company="Personal Labs"))
    await enrichment_jobs.run_due()
    lead = (await client.get(f"/v1/leads/{out['id']}", headers=auth(token))).json()
    assert lead["enrichment"]["state"] == "done"
    assert lead["enrichment"]["email"] is None
    assert lead["email"] is None
    assert "gmail" not in json.dumps(lead)


async def test_the_lead_list_loads_every_lookup_in_one_query(client, enrich_on):
    token, event_id = await _setup(client)
    ids = [
        (await _ingest(client, token, event_id, _body(last_name=f"Lane{n}")))["id"]
        for n in range(4)
    ]
    await _ingest(client, token, event_id, _body(email="pat@fictional.example"))
    await enrichment_jobs.run_due()
    statements = []

    def record(conn, cursor, statement, *args):
        if "enrichment_job" in statement:
            statements.append(statement)

    sa_event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        r = await client.get(f"/v1/events/{event_id}/leads", headers=auth(token))
    finally:
        sa_event.remove(engine.sync_engine, "before_cursor_execute", record)
    assert len(statements) == 1 and "DISTINCT ON" in statements[0]
    by_id = {lead["id"]: lead["enrichment"] for lead in r.json()["leads"]}
    assert sum(view is None for view in by_id.values()) == 1
    assert {by_id[i]["state"] for i in ids} <= {"done", "queued"}
