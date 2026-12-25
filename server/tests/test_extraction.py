"""M1 extraction pipeline: ingest a photo lead -> ExtractionJob -> worker -> write-back -> poll.

Runs the worker (`extract_vision`) directly with the deterministic StubExtractionProvider, so
the full pipeline is exercised with no Claude tokens, no Redis, and no MinIO (storage is
monkeypatched). The "image" bytes double as a JSON script the stub interprets, letting each
test drive a specific outcome (good / incomplete / refused).
"""

import json
import uuid

import pytest
from pytest import approx

from tests.helpers import auth, create_event, otp_login


@pytest.mark.parametrize(
    "status_code,retryable", [(400, False), (401, False), (429, True), (503, True)]
)
def test_claude_classifies_and_sanitizes_provider_errors(monkeypatch, status_code, retryable):
    import anthropic
    import httpx

    from app.core.extraction import ClaudeExtractionProvider

    class Messages:
        def create(self, **kwargs):
            raise anthropic.APIStatusError(
                "sensitive provider response", response=httpx.Response(
                    status_code, request=httpx.Request("POST", "https://api.anthropic.com")
                ), body={"private": "must not be returned"},
            )

    class Client:
        messages = Messages()

    monkeypatch.setattr(anthropic, "Anthropic", lambda **kwargs: Client())
    result = ClaudeExtractionProvider("test-model").extract(b"image")
    assert result.retryable is retryable
    assert result.error == "APIStatusError"


async def test_retryable_provider_result_retains_image_until_success(client, monkeypatch):
    from arq import Retry

    from app.core.extraction import ExtractionResult, StubExtractionProvider
    from app.worker import extract_vision

    _use_stub(monkeypatch)
    deleted = _patch_storage(monkeypatch, b"image")

    class RecoveringProvider:
        calls = 0

        def extract(self, image_bytes):
            self.calls += 1
            if self.calls == 1:
                return ExtractionResult(error="RateLimitError", retryable=True)
            return StubExtractionProvider().extract(image_bytes)

    provider = RecoveringProvider()
    monkeypatch.setattr("app.worker.get_extraction_provider", lambda: provider)
    token, event_id = await _setup(client)
    lead_id, key = await _ingest_photo(client, token, event_id)
    poll = (await client.get(f"/v1/leads/{lead_id}/extraction", headers=auth(token))).json()
    with pytest.raises(Retry):
        await extract_vision({}, job_id=poll["job_id"], lead_id=lead_id, object_key=key)
    assert deleted == []
    poll = await _run_worker(client, token, lead_id, key)
    assert poll["job_state"] == "done"
    assert poll["attempts"] == 2
    assert poll["error"] is None
    assert deleted == []  # originals remain available for human review


async def _setup(client):
    owner = await otp_login(client, "owner@example.com")  # first user -> owner
    token = owner["access_token"]
    return token, (await create_event(client, token))["id"]


def _photo_body(**over):
    body = {
        "client_uuid": str(uuid.uuid4()),
        "captured_at": "2026-05-04T10:15:00-07:00",
        "source_type": "photo",
    }
    body.update(over)
    return body


def _use_stub(monkeypatch, *, provider="stub", threshold=0.7):
    from app.config import settings

    monkeypatch.setattr(settings, "extraction_provider", provider)
    monkeypatch.setattr(settings, "extraction_confidence_threshold", threshold)


def _patch_storage(monkeypatch, image: bytes):
    """Return the image bytes for any key; record deleted keys."""
    from app.core import storage

    deleted: list[str] = []
    monkeypatch.setattr(storage, "get_object", lambda key: image)
    monkeypatch.setattr(storage, "delete_object", lambda key: deleted.append(key))
    return deleted


async def _ingest_photo(client, token, event_id, **over):
    # Keys are minted server-side namespaced by user ('<user_id>/<uuid>.jpg'); ingest rejects
    # a key not owned by the caller (B1), so build one under this user's id.
    me = (await client.get("/v1/me", headers=auth(token))).json()
    key = f"{me['id']}/{uuid.uuid4()}.jpg"
    body = _photo_body(image_object_key=key, **over)
    r = await client.post(
        f"/v1/events/{event_id}/leads",
        json=body,
        headers={**auth(token), "Idempotency-Key": body["client_uuid"]},
    )
    assert r.status_code == 201, r.text
    assert r.json()["extraction_state"] == "pending"
    return r.json()["id"], key


async def _run_worker(client, token, lead_id, key):
    """Drive the job to a terminal state exactly as ARQ would — re-invoking on each Retry with
    an incrementing job_try until the worker stops deferring (B2)."""
    from arq import Retry

    from app.worker import extract_vision

    poll = (await client.get(f"/v1/leads/{lead_id}/extraction", headers=auth(token))).json()
    assert poll["job_state"] == "queued"
    job_try = 1
    while True:
        try:
            await extract_vision(
                {"job_try": job_try}, job_id=poll["job_id"], lead_id=lead_id, object_key=key
            )
            break
        except Retry:
            job_try += 1
    return (await client.get(f"/v1/leads/{lead_id}/extraction", headers=auth(token))).json()


async def test_extraction_fills_lead_and_marks_done(client, monkeypatch):
    _use_stub(monkeypatch)
    # Non-JSON bytes -> the stub returns its canned business card.
    deleted = _patch_storage(monkeypatch, b"\xff\xd8not-json-canned-card")
    token, event_id = await _setup(client)
    lead_id, key = await _ingest_photo(client, token, event_id)

    poll = await _run_worker(client, token, lead_id, key)
    assert poll["extraction_state"] == "done"
    assert poll["needs_review"] is False
    assert poll["job_state"] == "done"
    assert poll["overall_confidence"] == approx(0.95)

    lead = (await client.get(f"/v1/leads/{lead_id}", headers=auth(token))).json()
    assert lead["company"] == "Analytical Engines"
    assert lead["email"] == "ada@analyticalengines.example"
    assert lead["scorable"] is True
    assert deleted == []  # originals remain available for human review


async def test_incomplete_extraction_routes_needs_review(client, monkeypatch):
    _use_stub(monkeypatch)
    image = json.dumps(
        {"fields": {"first_name": "Bob", "last_name": "Stone"}, "overall_confidence": 0.9}
    ).encode()
    deleted = _patch_storage(monkeypatch, image)
    token, event_id = await _setup(client)
    lead_id, key = await _ingest_photo(client, token, event_id)

    poll = await _run_worker(client, token, lead_id, key)
    assert poll["extraction_state"] == "needs_review"  # missing email + company
    assert poll["needs_review"] is True
    assert poll["job_state"] == "done"
    assert deleted == []  # originals remain available for human review


async def test_clean_badge_still_needs_required_event_answers(client, monkeypatch):
    _use_stub(monkeypatch)
    _patch_storage(monkeypatch, b"canned")
    token, event_id = await _setup(client)
    response = await client.post(f"/v1/events/{event_id}/custom-fields", headers=auth(token),
        json={"key": "interest", "label": "Product interest", "field_type": "text",
              "required": True})
    assert response.status_code == 201
    lead_id, key = await _ingest_photo(client, token, event_id)
    poll = await _run_worker(client, token, lead_id, key)
    assert poll["job_state"] == "done"
    assert poll["needs_review"] is True
    assert poll["extraction_state"] == "needs_review"


async def test_refusal_routes_needs_review(client, monkeypatch):
    _use_stub(monkeypatch)
    deleted = _patch_storage(monkeypatch, json.dumps({"refused": True}).encode())
    token, event_id = await _setup(client)
    lead_id, key = await _ingest_photo(client, token, event_id)

    poll = await _run_worker(client, token, lead_id, key)
    assert poll["extraction_state"] == "needs_review"
    assert poll["job_state"] == "refused"
    assert deleted == []  # originals remain available for human review


async def test_rep_edits_win_over_extraction(client, monkeypatch):
    _use_stub(monkeypatch)
    image = json.dumps(
        {
            "fields": {
                "email": "ada@ex.com",
                "last_name": "Lovelace",
                "company": "AI Extracted Co",
            },
            "overall_confidence": 0.95,
        }
    ).encode()
    _patch_storage(monkeypatch, image)
    token, event_id = await _setup(client)
    # Rep already typed a company before the photo extraction lands.
    lead_id, key = await _ingest_photo(client, token, event_id, company="Rep Typed Co")

    poll = await _run_worker(client, token, lead_id, key)
    assert poll["extraction_state"] == "done"

    lead = (await client.get(f"/v1/leads/{lead_id}", headers=auth(token))).json()
    assert lead["company"] == "Rep Typed Co"  # rep edit preserved, not clobbered
    assert lead["email"] == "ada@ex.com"  # empty field filled by extraction


async def test_double_delivery_does_not_reprocess(client, monkeypatch):
    # A redelivered job must not be processed twice (atomic queued -> running claim).
    _use_stub(monkeypatch)
    deleted = _patch_storage(monkeypatch, b"\xff\xd8canned")
    token, event_id = await _setup(client)
    lead_id, key = await _ingest_photo(client, token, event_id)

    from app.worker import extract_vision

    poll = (await client.get(f"/v1/leads/{lead_id}/extraction", headers=auth(token))).json()
    job_id = poll["job_id"]
    args = dict(job_id=job_id, lead_id=lead_id, object_key=key)
    s1 = await extract_vision({}, **args)
    s2 = await extract_vision({}, **args)
    assert s1 == "done"
    assert s2 == "done"  # second delivery sees the terminal state and skips
    assert deleted == []  # originals remain available for human review


async def test_duplicate_badge_photos_finish_extraction(client, monkeypatch):
    _use_stub(monkeypatch)
    deleted = _patch_storage(monkeypatch, b"same badge")
    token, event_id = await _setup(client)
    first, first_key = await _ingest_photo(client, token, event_id)
    second, second_key = await _ingest_photo(client, token, event_id, notes="A second conversation")
    assert (await _run_worker(client, token, first, first_key))["job_state"] == "done"
    assert (await _run_worker(client, token, second, second_key))["job_state"] == "done"
    one = (await client.get(f"/v1/leads/{first}", headers=auth(token))).json()
    two = (await client.get(f"/v1/leads/{second}", headers=auth(token))).json()
    assert one["email"] == two["email"]
    assert one["dedup_state"] == "primary" and two["dedup_state"] == "duplicate"
    assert two["notes"] == "A second conversation"
    assert deleted == []  # originals remain available for human review


async def test_lead_list_leaves_out_a_worker_marked_duplicate(client, monkeypatch):
    """The mobile list matches stats and export: primary leads only. The response stays
    complete (count == len(leads)), so the phone drops its local copy of the duplicate."""
    _use_stub(monkeypatch)
    _patch_storage(monkeypatch, b"same badge")
    token, event_id = await _setup(client)
    first, first_key = await _ingest_photo(client, token, event_id)
    second, second_key = await _ingest_photo(client, token, event_id)
    await _run_worker(client, token, first, first_key)
    await _run_worker(client, token, second, second_key)
    two = (await client.get(f"/v1/leads/{second}", headers=auth(token))).json()
    assert two["dedup_state"] == "duplicate"

    for query in ("", "?needs_review=false"):
        listed = (
            await client.get(f"/v1/events/{event_id}/leads{query}", headers=auth(token))
        ).json()
        assert [lead["id"] for lead in listed["leads"]] == [first], query
        assert listed["count"] == len(listed["leads"]) == 1, query
    stats = (await client.get(f"/v1/events/{event_id}/stats", headers=auth(token))).json()
    assert stats["total_leads"] == 1


async def test_extraction_keeps_a_teammates_explicitly_cleared_field(client, monkeypatch):
    _use_stub(monkeypatch)
    _patch_storage(monkeypatch, b"canned badge")
    token, event_id = await _setup(client)
    lead_id, key = await _ingest_photo(client, token, event_id, company="Incorrect company")
    teammate = (await otp_login(client, "teammate@example.com"))["access_token"]
    edited = await client.patch(
        f"/v1/leads/{lead_id}", json={"company": None}, headers=auth(teammate)
    )
    assert edited.status_code == 200
    await _run_worker(client, token, lead_id, key)
    lead = (await client.get(f"/v1/leads/{lead_id}", headers=auth(token))).json()
    assert lead["company"] is None
    assert lead["first_name"] == "Ada", "untouched fields still extract normally"


async def test_extraction_keeps_a_clear_sent_before_the_field_was_ever_filled(client, monkeypatch):
    """Regression (#103): a photo lead's company is still empty while extraction is pending, so
    an explicit clear stores no new value. It is still a rep edit the extraction must respect."""
    _use_stub(monkeypatch)
    _patch_storage(monkeypatch, b"canned badge")
    token, event_id = await _setup(client)
    lead_id, key = await _ingest_photo(client, token, event_id)
    teammate = (await otp_login(client, "teammate@example.com"))["access_token"]
    cleared = await client.patch(
        f"/v1/leads/{lead_id}", json={"company": None}, headers=auth(teammate)
    )
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["extraction_state"] == "pending"
    await _run_worker(client, token, lead_id, key)
    lead = (await client.get(f"/v1/leads/{lead_id}", headers=auth(token))).json()
    assert lead["company"] is None, "extraction overwrote an explicit clear sent while pending"
    assert lead["first_name"] == "Ada", "untouched fields still extract normally"


async def _corrections_of(lead_id) -> list:
    from sqlalchemy import select

    from app.database import SessionLocal
    from app.models import AdminActivity

    async with SessionLocal() as s:
        return list(
            (
                await s.execute(
                    select(AdminActivity).where(
                        AdminActivity.action == "lead.corrected",
                        AdminActivity.target_id == uuid.UUID(lead_id),
                    )
                )
            ).scalars()
        )


async def test_a_pending_clear_claims_only_the_fields_it_names(client, monkeypatch):
    """#103: the clear claims `company`, and nothing else. Every other empty field (named in
    the same request or not) is still the extraction's to fill."""
    _use_stub(monkeypatch)
    _patch_storage(monkeypatch, b"canned badge")
    token, event_id = await _setup(client)
    lead_id, key = await _ingest_photo(client, token, event_id)
    teammate = (await otp_login(client, "teammate@example.com"))["access_token"]
    r = await client.patch(
        f"/v1/leads/{lead_id}",
        json={"company": None, "notes": "Met at the booth"},
        headers=auth(teammate),
    )
    assert r.status_code == 200, r.text
    await _run_worker(client, token, lead_id, key)
    lead = (await client.get(f"/v1/leads/{lead_id}", headers=auth(token))).json()
    assert lead["company"] is None
    assert lead["notes"] == "Met at the booth"
    assert (lead["first_name"], lead["last_name"]) == ("Ada", "Lovelace")
    assert lead["job_title"] == "Chief Mathematician"
    assert lead["country"] == "United Kingdom"
    assert lead["email"] == "ada@analyticalengines.example"


async def test_a_pending_clear_is_a_material_change_an_open_form_notices(client, monkeypatch):
    """The clear now writes (it claims the field), so like every other write it must move
    updated_at and name its editor: a portal form read before it is stale."""
    _use_stub(monkeypatch)
    _patch_storage(monkeypatch, b"canned badge")
    token, event_id = await _setup(client)
    lead_id, _ = await _ingest_photo(client, token, event_id)
    before = (await client.get(f"/v1/leads/{lead_id}", headers=auth(token))).json()
    teammate_login = await otp_login(client, "teammate@example.com")
    teammate = teammate_login["access_token"]
    teammate_id = (await client.get("/v1/me", headers=auth(teammate))).json()["id"]
    r = await client.patch(f"/v1/leads/{lead_id}", json={"company": None}, headers=auth(teammate))
    assert r.status_code == 200, r.text
    assert r.json()["updated_at"] > before["updated_at"]
    assert r.json()["updated_by"] == teammate_id
    stale = await client.patch(
        f"/v1/leads/{lead_id}",
        json={"company": "Stale form", "expected_updated_at": before["updated_at"]},
        headers=auth(token),
    )
    assert stale.status_code == 409, stale.text


async def test_repeating_a_pending_clear_is_a_no_op(client, monkeypatch):
    """Idempotency: once the clear owns the field, the same clear again (a phone retrying a
    queued edit) changes nothing, so it must not keep invalidating open forms."""
    _use_stub(monkeypatch)
    _patch_storage(monkeypatch, b"canned badge")
    token, event_id = await _setup(client)
    lead_id, key = await _ingest_photo(client, token, event_id)
    first = await client.patch(f"/v1/leads/{lead_id}", json={"company": None}, headers=auth(token))
    again = await client.patch(f"/v1/leads/{lead_id}", json={"company": None}, headers=auth(token))
    assert first.status_code == again.status_code == 200
    assert again.json()["updated_at"] == first.json()["updated_at"]
    # The owner is an administrator: the claim is one correction, the retry records nothing.
    rows = await _corrections_of(lead_id)
    assert [r.changed_fields for r in rows] == [["company"]]
    await _run_worker(client, token, lead_id, key)
    lead = (await client.get(f"/v1/leads/{lead_id}", headers=auth(token))).json()
    assert lead["company"] is None


async def test_a_clear_after_extraction_left_a_field_empty_survives_a_retry(client, monkeypatch):
    """The extraction found no company; the rep confirms "no company". Repeating that clear is
    a no-op whatever the first one did, and the field stays empty."""
    _use_stub(monkeypatch)
    _patch_storage(monkeypatch, json.dumps({"fields": {"first_name": "Ada"}}).encode())
    token, event_id = await _setup(client)
    lead_id, key = await _ingest_photo(client, token, event_id)
    await _run_worker(client, token, lead_id, key)
    first = await client.patch(f"/v1/leads/{lead_id}", json={"company": None}, headers=auth(token))
    again = await client.patch(f"/v1/leads/{lead_id}", json={"company": None}, headers=auth(token))
    assert first.status_code == again.status_code == 200
    assert again.json()["updated_at"] == first.json()["updated_at"]
    assert again.json()["company"] is None and again.json()["first_name"] == "Ada"


async def test_clearing_an_empty_field_on_a_manual_lead_stays_a_no_op(client):
    """The exception is for photo leads only. A manual lead has no extraction to fence off, so
    clearing a field that is already empty keeps the "a save that changes nothing" rule: no
    new updated_at, no last-editor attribution, no activity row."""
    token, event_id = await _setup(client)
    body = {
        "client_uuid": str(uuid.uuid4()),
        "captured_at": "2026-05-04T10:15:00-07:00",
        "source_type": "manual",
        "first_name": "Ada",
    }
    created = await client.post(
        f"/v1/events/{event_id}/leads",
        json=body,
        headers={**auth(token), "Idempotency-Key": body["client_uuid"]},
    )
    assert created.status_code == 201, created.text
    lead = created.json()
    r = await client.patch(
        f"/v1/leads/{lead['id']}", json={"company": None, "job_title": None}, headers=auth(token)
    )
    assert r.status_code == 200, r.text
    assert r.json()["updated_at"] == lead["updated_at"]
    assert r.json()["updated_by"] is None
    assert await _corrections_of(lead["id"]) == []


async def test_a_pending_clear_of_an_already_owned_field_is_a_no_op(client, monkeypatch):
    """A field the rep already cleared (it has a value at ingest, so the first clear is a real
    change) is owned; clearing it again while extraction is pending changes nothing."""
    _use_stub(monkeypatch)
    _patch_storage(monkeypatch, b"canned badge")
    token, event_id = await _setup(client)
    lead_id, key = await _ingest_photo(client, token, event_id, company="Typo Co")
    first = await client.patch(f"/v1/leads/{lead_id}", json={"company": None}, headers=auth(token))
    again = await client.patch(f"/v1/leads/{lead_id}", json={"company": None}, headers=auth(token))
    assert again.json()["updated_at"] == first.json()["updated_at"]
    assert len(await _corrections_of(lead_id)) == 1
    await _run_worker(client, token, lead_id, key)
    lead = (await client.get(f"/v1/leads/{lead_id}", headers=auth(token))).json()
    assert lead["company"] is None


def test_claimable_clears_match_the_fields_the_worker_writes():
    """The pending-clear exception in correct() must cover exactly the columns the worker's
    merge fills: a field missing from it loses its clear, an extra one turns no-ops into writes."""
    from app.core.extraction import EXTRACTION_FIELD_MAP
    from app.core.leads import EXTRACTION_FIELDS

    assert {attr for _, attr in EXTRACTION_FIELD_MAP} == EXTRACTION_FIELDS


async def test_clearing_an_empty_field_extraction_never_writes_stays_a_no_op(client, monkeypatch):
    """Regression: notes is not an extraction field, so clearing an empty one on a finished
    photo lead changes nothing: no new updated_at, no last-editor attribution, no activity row."""
    _use_stub(monkeypatch)
    _patch_storage(monkeypatch, b"canned badge")
    token, event_id = await _setup(client)
    lead_id, key = await _ingest_photo(client, token, event_id)
    await _run_worker(client, token, lead_id, key)
    before = (await client.get(f"/v1/leads/{lead_id}", headers=auth(token))).json()
    assert before["notes"] is None and before["updated_by"] is None
    r = await client.patch(f"/v1/leads/{lead_id}", json={"notes": None}, headers=auth(token))
    assert r.status_code == 200, r.text
    assert r.json()["updated_at"] == before["updated_at"]
    assert r.json()["updated_by"] is None
    assert await _corrections_of(lead_id) == []


@pytest.mark.xfail(
    reason="Known bug #109: a pending clear sets updated_by, so the worker "
    "takes the 'teammate already finished this lead' branch and skips review_reasons; the "
    "lead ends 'done' with no company and needs_review False. A manual lead re-derives the "
    "flag on the same clear and ends needs_review True.",
    strict=True,
)
async def test_proposed_contract_a_pending_clear_of_company_still_flags_review(
    client, monkeypatch
):
    _use_stub(monkeypatch)
    _patch_storage(monkeypatch, b"canned badge")
    token, event_id = await _setup(client)
    lead_id, key = await _ingest_photo(client, token, event_id)
    teammate = (await otp_login(client, "teammate@example.com"))["access_token"]
    r = await client.patch(f"/v1/leads/{lead_id}", json={"company": None}, headers=auth(teammate))
    assert r.status_code == 200, r.text
    poll = await _run_worker(client, token, lead_id, key)
    assert poll["needs_review"] is True, "missing_company is a review reason (BUILD_PLAN §6.2)"


async def test_transient_failure_retries_then_succeeds(client, monkeypatch):
    # B2(a): a transient blip (image fetch fails once) must RETRY via ARQ and then succeed —
    # not finalize to 'failed' on the first attempt.
    from app.core import storage

    _use_stub(monkeypatch)
    calls = {"n": 0}
    deleted: list[str] = []

    def flaky_get(key, *, max_bytes=None):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("s3 blip")
        return b"\xff\xd8canned"

    monkeypatch.setattr(storage, "get_object", flaky_get)
    monkeypatch.setattr(storage, "delete_object", lambda key: deleted.append(key))

    token, event_id = await _setup(client)
    lead_id, key = await _ingest_photo(client, token, event_id)

    poll = await _run_worker(client, token, lead_id, key)
    assert calls["n"] == 2  # failed once, retried, succeeded
    assert poll["extraction_state"] == "done"
    assert poll["job_state"] == "done"
    assert deleted == []  # originals remain available for human review


async def test_stale_running_job_is_reclaimed(client, monkeypatch):
    # B2(b): a job stranded in 'running' (worker killed mid-flight) past the stale timeout must
    # be re-claimable so the lead isn't stuck 'pending' forever.
    from sqlalchemy import text

    from app.database import SessionLocal
    from app.worker import extract_vision

    _use_stub(monkeypatch)
    deleted = _patch_storage(monkeypatch, b"\xff\xd8canned")
    token, event_id = await _setup(client)
    lead_id, key = await _ingest_photo(client, token, event_id)
    poll = (await client.get(f"/v1/leads/{lead_id}/extraction", headers=auth(token))).json()
    job_id = poll["job_id"]

    async with SessionLocal() as s:
        await s.execute(
            text(
                "UPDATE extraction_job SET state='running', "
                "started_at = now() - interval '10 minutes' WHERE id = :id"
            ),
            {"id": job_id},
        )
        await s.commit()

    state = await extract_vision({}, job_id=job_id, lead_id=lead_id, object_key=key)
    assert state == "done"  # reclaimed and processed
    assert deleted == []  # originals remain available for human review


async def test_fresh_running_job_is_not_reclaimed(client, monkeypatch):
    # The atomic-claim guarantee: a job that is FRESHLY running (within the stale window) must
    # NOT be re-claimed by a redelivery, so there's no double-processing.
    from sqlalchemy import text

    from app.database import SessionLocal
    from app.worker import extract_vision

    _use_stub(monkeypatch)
    deleted = _patch_storage(monkeypatch, b"\xff\xd8canned")
    token, event_id = await _setup(client)
    lead_id, key = await _ingest_photo(client, token, event_id)
    poll = (await client.get(f"/v1/leads/{lead_id}/extraction", headers=auth(token))).json()
    job_id = poll["job_id"]

    async with SessionLocal() as s:
        await s.execute(
            text("UPDATE extraction_job SET state='running', started_at = now() WHERE id = :id"),
            {"id": job_id},
        )
        await s.commit()

    state = await extract_vision({}, job_id=job_id, lead_id=lead_id, object_key=key)
    assert state == "running"  # claim predicate did not match a fresh running job
    assert deleted == []  # not processed, image untouched


async def test_provider_exception_is_terminal_failed(client, monkeypatch):
    # A provider that raises retries as a transient error and, once tries are exhausted, must
    # leave the job terminal-failed (never stuck 'running') and keep the image for a re-trigger.
    _use_stub(monkeypatch)
    deleted = _patch_storage(monkeypatch, b"\xff\xd8canned")

    class _Boom:
        name = "boom"

        def extract(self, image_bytes, *, media_type="image/jpeg"):
            raise RuntimeError("kaboom")

    # Patch the name bound inside the worker module (it imported the symbol directly).
    monkeypatch.setattr("app.worker.get_extraction_provider", lambda: _Boom())

    token, event_id = await _setup(client)
    lead_id, key = await _ingest_photo(client, token, event_id)

    poll = await _run_worker(client, token, lead_id, key)
    assert poll["job_state"] == "failed"
    assert poll["extraction_state"] == "failed"
    assert "extraction_failed" in (poll["error"] or "")
    assert deleted == []  # transient failure -> image retained for retry


async def test_no_provider_degrades_to_needs_review(client, monkeypatch):
    # Self-host without an API key: extraction disabled, lead still syncs -> manual review.
    _use_stub(monkeypatch, provider="disabled")
    deleted = _patch_storage(monkeypatch, b"unused")
    token, event_id = await _setup(client)
    lead_id, key = await _ingest_photo(client, token, event_id)

    poll = await _run_worker(client, token, lead_id, key)
    assert poll["extraction_state"] == "needs_review"
    assert poll["job_state"] == "failed"
    assert poll["error"] == "extraction_provider_unavailable"
    # A missing key is a config error, not a terminal extraction — KEEP the
    # image; the worker sweep re-queues the job once a key is added and extraction completes.
    # Purging here would silently destroy the only copy of the capture.
    assert deleted == []


async def test_extraction_keeps_a_teammates_explicitly_cleared_email(client, monkeypatch):
    """The email merge runs through its own validated path, so it needs its own clear test."""
    _use_stub(monkeypatch)
    _patch_storage(monkeypatch, b"canned badge")
    token, event_id = await _setup(client)
    lead_id, key = await _ingest_photo(client, token, event_id, email="typo@exampl.com")
    teammate = (await otp_login(client, "teammate@example.com"))["access_token"]
    cleared = await client.patch(
        f"/v1/leads/{lead_id}", json={"email": None}, headers=auth(teammate)
    )
    assert cleared.status_code == 200, cleared.text
    await _run_worker(client, token, lead_id, key)
    lead = (await client.get(f"/v1/leads/{lead_id}", headers=auth(token))).json()
    assert lead["email"] is None, "a badge email must not overwrite a deliberate clear"
    assert lead["company"] == "Analytical Engines", "untouched fields still extract normally"


async def test_unrelated_writeback_failure_retries_without_marking_a_duplicate(
    client, monkeypatch
):
    """Only the event-email collision means 'duplicate'; any other write error is transient."""
    from arq import Retry
    from sqlalchemy.exc import IntegrityError

    from app import worker

    _use_stub(monkeypatch)
    _patch_storage(monkeypatch, b"canned badge")
    token, event_id = await _setup(client)
    lead_id, key = await _ingest_photo(client, token, event_id)
    poll = (await client.get(f"/v1/leads/{lead_id}/extraction", headers=auth(token))).json()

    real_apply = worker._apply_result
    calls = {"n": 0}

    async def flaky_apply(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise IntegrityError(
                "UPDATE lead", {}, Exception('violates unique constraint "uq_lead_client_uuid"')
            )
        return await real_apply(*args, **kwargs)

    monkeypatch.setattr(worker, "_apply_result", flaky_apply)
    with pytest.raises(Retry):
        await worker.extract_vision(
            {}, job_id=poll["job_id"], lead_id=lead_id, object_key=key
        )
    stalled = (await client.get(f"/v1/leads/{lead_id}/extraction", headers=auth(token))).json()
    assert stalled["job_state"] == "queued", "a failed write must stay re-runnable"
    assert stalled["error"] == "writeback_failed: IntegrityError"

    poll = await _run_worker(client, token, lead_id, key)
    assert poll["job_state"] == "done" and poll["error"] is None
    assert calls["n"] == 2
    lead = (await client.get(f"/v1/leads/{lead_id}", headers=auth(token))).json()
    assert lead["dedup_state"] == "primary", "an unrelated write error is not a duplicate badge"
    assert lead["email"] == "ada@analyticalengines.example"


async def test_migration_0008_reads_existing_leads_as_unedited(client, monkeypatch):
    """Leads captured before 0008 must merge as 'no human edits', not as NULL."""
    import importlib
    import os

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import text
    from sqlalchemy.exc import IntegrityError
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import NullPool

    _use_stub(monkeypatch)
    _patch_storage(monkeypatch, b"canned badge")
    token, event_id = await _setup(client)
    lead_id, _ = await _ingest_photo(client, token, event_id)
    from tests.conftest import _TEST_DB

    url = os.environ["ADMIN_DATABASE_URL"]
    assert url.endswith("/" + _TEST_DB)  # DDL only against the suite's disposable database
    engine = create_async_engine(url, poolclass=NullPool)
    edits = importlib.import_module("migrations.versions.0008_lead_edited_fields")

    def migrate(connection, action):
        with Operations.context(MigrationContext.configure(connection)):
            action()

    try:
        async with engine.connect() as conn:
            transaction = await conn.begin()
            try:
                await conn.run_sync(lambda c: migrate(c, edits.downgrade))
                await conn.run_sync(lambda c: migrate(c, edits.upgrade))
                stored = (
                    await conn.execute(
                        text("SELECT edited_fields::text FROM lead WHERE id = :id"),
                        {"id": lead_id},
                    )
                ).scalar_one()
                assert stored == "[]"
                nested = await conn.begin_nested()
                with pytest.raises(IntegrityError):
                    await conn.execute(text("UPDATE lead SET edited_fields = NULL"))
                await nested.rollback()
            finally:
                await transaction.rollback()  # restores the original schema/data, even on failure
    finally:
        await engine.dispose()


async def test_permanent_provider_error_fails_once_and_keeps_the_image(client, monkeypatch):
    """A rejected request is not a retryable outage: burn no attempts, keep the photo."""
    from app.core.extraction import ExtractionResult
    from app.worker import extract_vision

    _use_stub(monkeypatch)
    deleted = _patch_storage(monkeypatch, b"canned badge")

    class RejectingProvider:
        def extract(self, image_bytes):
            return ExtractionResult(error="BadRequestError", retryable=False)

    monkeypatch.setattr("app.worker.get_extraction_provider", lambda: RejectingProvider())
    token, event_id = await _setup(client)
    lead_id, key = await _ingest_photo(client, token, event_id)
    poll = (await client.get(f"/v1/leads/{lead_id}/extraction", headers=auth(token))).json()
    state = await extract_vision({}, job_id=poll["job_id"], lead_id=lead_id, object_key=key)
    assert state == "failed"
    poll = (await client.get(f"/v1/leads/{lead_id}/extraction", headers=auth(token))).json()
    assert poll["job_state"] == "failed"
    assert poll["attempts"] == 1, "a permanent rejection must not consume the retry budget"
    assert poll["needs_review"] is True
    assert poll["error"] == "BadRequestError"
    assert deleted == []  # the original is the only copy of the capture


async def test_provider_misconfiguration_never_records_its_own_message(client, monkeypatch):
    """Keys and endpoints reach the job row through the error string; only the type may."""
    from app.worker import extract_vision

    _use_stub(monkeypatch)
    deleted = _patch_storage(monkeypatch, b"canned badge")

    def explode():
        raise ValueError("ANTHROPIC_API_KEY=sk-secret-value is invalid")

    monkeypatch.setattr("app.worker.get_extraction_provider", explode)
    token, event_id = await _setup(client)
    lead_id, key = await _ingest_photo(client, token, event_id)
    poll = (await client.get(f"/v1/leads/{lead_id}/extraction", headers=auth(token))).json()
    assert await extract_vision({}, job_id=poll["job_id"], lead_id=lead_id, object_key=key) == (
        "failed"
    )
    poll = (await client.get(f"/v1/leads/{lead_id}/extraction", headers=auth(token))).json()
    assert poll["error"] == "provider_init_failed: ValueError"
    assert "sk-secret-value" not in poll["error"]
    assert poll["needs_review"] is True
    assert deleted == []
