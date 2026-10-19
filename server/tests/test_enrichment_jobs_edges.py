"""Enrichment jobs (spec ENR-2): the edges the main suite leaves open.

The settings bounds, the confidence threshold and the try and concurrency settings as the job
reads them, a lead that turns duplicate or disappears mid-attempt, a provider that cannot be
built, a write-back that crashes, the worker's warning line, unicode names, two queues racing,
and consent recorded at capture. No test reaches a paid API: the stub provider or a fake.
All people and companies are fictional; every stub address is on a reserved `.example` domain.
"""

import asyncio
import logging
import math
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from app.config import Settings, settings
from app.core import consent, enrichment, enrichment_jobs
from app.core import events as configuration
from app.core.enrichment import Candidate, EnrichmentResult, StubEnrichmentProvider
from app.database import SessionLocal
from app.deps import CurrentUser
from app.models import AdminActivity, EnrichmentJob, Lead
from app.worker import enrich_leads
from tests.helpers import auth
from tests.test_consent_api import FICTIONAL, _decision
from tests.test_enrichment_api import _body, _ingest, _job_states, _setup
from tests.test_enrichment_jobs import (
    QUERY,
    STUB_EMAIL,
    _agreed,
    _claim,
    _Counting,
    _event,
    _job,
    _jobs,
    _lead,
    _lead_row,
    _queue,
    _queued_lead,
    _used,
)
from tests.test_marketo_sync import _owner, _sql


@pytest.fixture
def enrich_on(monkeypatch):
    monkeypatch.setattr(settings, "enrichment_provider", "stub")
    monkeypatch.setattr(settings, "enrichment_daily_cap", 100)


def _app_loggers_on(monkeypatch):
    # Alembic's logging setup disables the loggers that existed before the suite migrated.
    for name, logger in logging.root.manager.loggerDict.items():
        if name.startswith("app") and isinstance(logger, logging.Logger):
            monkeypatch.setattr(logger, "disabled", False)


def _single(email: str, confidence: float = 0.86) -> EnrichmentResult:
    """A review-shaped answer (one provider), so the write-back stores it without writing it."""
    candidate = Candidate(email, confidence, ("claude",), "found", "known_domain")
    return EnrichmentResult(
        decision="single", email=email, confidence=confidence, candidates=[candidate],
        reason="single_provider", provider_version="fake-1",
    )


class _Answer:
    """A fake provider that returns one fixed result for every query."""

    name, version = "stub", "fake-1"

    def __init__(self, result: EnrichmentResult):
        self.result = result
        self.calls = 0

    def enrich(self, query, *, deadline_seconds=200.0):
        self.calls += 1
        return self.result


# --- the settings bounds ------------------------------------------------------------------- #


@pytest.mark.parametrize("bad", [0, 0.01, -0.1, 1.0001, 2, math.nan])
def test_a_threshold_outside_zero_to_one_is_refused(bad):
    with pytest.raises(ValidationError, match="ENRICHMENT_CONFIDENCE_THRESHOLD"):
        Settings(enrichment_confidence_threshold=bad)


@pytest.mark.parametrize("good", [0.9, 1])
def test_a_threshold_inside_zero_to_one_is_kept(good):
    assert Settings(enrichment_confidence_threshold=good).enrichment_confidence_threshold == good


@pytest.mark.parametrize("field", ["enrichment_max_tries", "enrichment_concurrency"])
@pytest.mark.parametrize("bad", [0, -1])
def test_tries_and_concurrency_below_one_are_refused(field, bad):
    with pytest.raises(ValidationError, match=field.upper()):
        Settings(**{field: bad})


@pytest.mark.parametrize("field", ["enrichment_max_tries", "enrichment_concurrency"])
def test_one_try_and_one_slot_are_allowed(field):
    assert getattr(Settings(**{field: 1}), field) == 1


@pytest.mark.parametrize("blank", ["", "   ", "\t"])
def test_a_whitespace_cap_is_a_missing_cap(blank):
    assert Settings(enrichment_daily_cap=blank).enrichment_daily_cap is None


def test_a_cap_that_is_not_a_number_is_a_parse_error():
    with pytest.raises(ValidationError):
        Settings(enrichment_daily_cap="forty")


# --- the settings, as the job reads them --------------------------------------------------- #


@pytest.mark.parametrize("threshold,outcome", [(0.93, "written"), (0.94, "review")])
async def test_the_threshold_setting_decides_the_write_at_its_boundary(
    monkeypatch, enrich_on, threshold, outcome
):
    """The stub agrees at 0.93: a threshold equal to it writes, one just above it does not."""
    monkeypatch.setattr(settings, "enrichment_confidence_threshold", threshold)
    lead_id = await _queued_lead()
    assert (await enrichment_jobs.run_due()).outcomes == (outcome,)
    lead = await _lead_row(lead_id)
    job = await _job(lead_id)
    if outcome == "written":
        assert (lead.email, job.written_email) == (STUB_EMAIL, STUB_EMAIL)
    else:
        assert (lead.email, job.written_email, job.state) == (None, None, "done")
        assert job.email == STUB_EMAIL  # kept as the review candidate


async def test_one_try_fails_a_retryable_error_at_once(monkeypatch, enrich_on):
    monkeypatch.setattr(settings, "enrichment_max_tries", 1)
    lead_id = await _queued_lead(company="Flaky Co")
    assert (await enrichment_jobs.run_due()).outcomes == ("failed",)
    job = await _job(lead_id)
    assert (job.state, job.attempts, job.error) == ("failed", 1, "provider_unavailable")


async def test_one_slot_claims_one_job_per_run(monkeypatch, enrich_on):
    monkeypatch.setattr(settings, "enrichment_concurrency", 1)
    owner = await _owner()
    event_id = await _event(owner)
    for n in range(3):
        await _queued_lead(owner, event_id, last_name=f"Lane{n}")
    claimed = [(await enrichment_jobs.run_due()).claimed for _ in range(4)]
    assert claimed == [1, 1, 1, 0]


# --- the lead changes under the attempt ---------------------------------------------------- #


async def test_a_lead_that_turned_duplicate_is_not_written(enrich_on):
    lead_id = await _queued_lead()
    (claim,) = await _claim()
    await _sql("UPDATE lead SET dedup_state = 'duplicate' WHERE id = :id", id=lead_id)
    assert await enrichment_jobs.apply_result(claim, QUERY, _agreed(), "stub") == "no_change"
    job = await _job(lead_id)
    assert (job.state, job.reason, job.written_email) == ("no_change", "not_primary", None)
    assert (await _lead_row(lead_id)).email is None


async def test_a_lead_deleted_before_its_attempt_spends_nothing(enrich_on):
    lead_id = await _queued_lead()
    (claim,) = await _claim()
    await _sql("DELETE FROM lead WHERE id = :id", id=lead_id)
    provider = _Counting()
    assert await enrichment_jobs.run_one(claim, provider) == "missing"
    assert (provider.calls, await _used()) == (0, 0)


async def test_two_queues_racing_for_one_lead_make_one_job(enrich_on):
    owner = await _owner()
    lead_id = await _lead(await _event(owner), owner)
    await asyncio.gather(*(_queue(lead_id) for _ in range(4)))
    assert [j.state for j in await _jobs(lead_id)] == ["queued"]


# --- the provider cannot be built, or the write-back crashes ------------------------------- #


async def test_a_provider_that_cannot_be_built_skips_without_spending(monkeypatch, enrich_on):
    def broken():
        raise ValueError("pat.lane@fictionalco.example")  # must not reach the job or the log

    monkeypatch.setattr(enrichment_jobs, "get_enrichment_provider", broken)
    lead_id = await _queued_lead()
    assert (await enrichment_jobs.run_due()).outcomes == ("skipped",)
    job = await _job(lead_id)
    assert (job.state, job.reason, job.claim_token) == ("skipped", "provider_unavailable", None)
    assert await _used() == 0


async def test_a_write_back_that_crashes_logs_its_type_only_and_is_retried_once_stale(
    caplog, monkeypatch, enrich_on
):
    """The documented design (app.core.enrichment_jobs.run_one): the claim stays, goes stale,
    and the next claim retries it."""
    _app_loggers_on(monkeypatch)
    caplog.set_level(logging.WARNING)
    real = enrichment_jobs.apply_result

    async def crash(*args, **kwargs):
        raise RuntimeError(STUB_EMAIL)

    monkeypatch.setattr(enrichment_jobs, "apply_result", crash)
    lead_id = await _queued_lead()
    assert (await enrichment_jobs.run_due()).outcomes == ("error",)
    assert "enrichment write-back failed (RuntimeError)" in caplog.text
    assert STUB_EMAIL not in caplog.text and "Pat" not in caplog.text
    job = await _job(lead_id)
    assert (job.state, job.attempts) == ("running", 1)
    assert job.claim_token is not None
    assert (await enrichment_jobs.run_due()).claimed == 0  # not stale yet

    monkeypatch.setattr(enrichment_jobs, "apply_result", real)
    stale = datetime.now(UTC) - timedelta(seconds=enrichment_jobs.STALE_CLAIM_SECONDS + 1)
    await _sql("UPDATE enrichment_job SET claim_at = :at", at=stale)
    assert (await enrichment_jobs.run_due()).outcomes == ("written",)
    assert (await _job(lead_id)).attempts == 2
    assert (await _lead_row(lead_id)).email == STUB_EMAIL


async def test_an_unstorable_candidate_ends_the_attempt_instead_of_holding_its_slot(enrich_on):
    """DEFECT PROOF. `valid_email` bounds no length, so a provider can return a well-formed
    address longer than the 320-character `enrichment_job.email` column. The write-back then
    raises on every try: the job stays `running` with its claim, holds one of the
    ENRICHMENT_CONCURRENCY slots for STALE_CLAIM_SECONDS, and each retry spends another quota
    unit and another paid provider call. Whatever the fix (drop the candidate, or end the job),
    the attempt must end with the job out of `running`."""
    long_email = "pat." + "x" * 330 + "@fictionalco.example"
    assert enrichment_jobs.valid_email(long_email)  # the address passes the only check it meets
    lead_id = await _queued_lead()
    provider = _Answer(_single(long_email))
    outcome = (await enrichment_jobs.run_due(provider)).outcomes
    job = await _job(lead_id)
    assert job.state != "running", (outcome, job.state, job.claim_token)
    assert outcome != ("error",)


# --- the worker's failure signal ----------------------------------------------------------- #


async def test_the_worker_warns_with_counts_only_when_a_job_fails_or_the_cap_holds(
    caplog, monkeypatch, enrich_on
):
    """One slot, so each run takes the oldest job and the lines are deterministic."""
    _app_loggers_on(monkeypatch)
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(settings, "enrichment_concurrency", 1)
    owner = await _owner()
    event_id = await _event(owner)
    await _queued_lead(owner, event_id, first_name="Quinn", company="Forbidden Co")
    await _queued_lead(owner, event_id, first_name="Quinn", last_name="Moss")
    assert await enrich_leads({}) == 0
    monkeypatch.setattr(settings, "enrichment_daily_cap", 0)
    assert await enrich_leads({}) == 0
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert warnings == [
        "enrichment: 1 job(s) failed, 0 timed out, 0 held by ENRICHMENT_DAILY_CAP",
        "enrichment: 0 job(s) failed, 0 timed out, 1 held by ENRICHMENT_DAILY_CAP",
    ]
    for private in ("Quinn", "Lane", "Moss", "Forbidden", "fictionalco", "@"):
        assert private not in caplog.text


async def test_the_worker_does_not_warn_on_a_clean_run(caplog, monkeypatch, enrich_on):
    _app_loggers_on(monkeypatch)
    caplog.set_level(logging.INFO)
    await _queued_lead()
    assert await enrich_leads({}) == 1
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []
    assert "enrichment: 1 job(s) claimed, 1 written, 0 for review, 0 not found" in caplog.text


# --- unicode ------------------------------------------------------------------------------- #


async def test_unicode_names_reach_the_provider_unchanged_and_the_result_is_kept(enrich_on):
    seen = []

    class Recording:
        name, version = "stub", "recording-1"

        def enrich(self, query, *, deadline_seconds=200.0):
            seen.append(query)
            return StubEnrichmentProvider().enrich(query)

    lead_id = await _queued_lead(
        first_name="José", last_name="Müller-Øst", company="Café Société 株式会社",
        city="Zürich",
    )
    assert (await enrichment_jobs.run_due(Recording())).outcomes == ("written",)
    assert seen == [
        enrichment.EnrichmentQuery("José", "Müller-Øst", "Café Société 株式会社", city="Zürich")
    ]
    lead = await _lead_row(lead_id)
    assert lead.email == "jos.mllerst@cafsocit.example"  # the stub's ASCII-only address
    assert (lead.first_name, lead.last_name) == ("José", "Müller-Øst")


# --- the activity history ------------------------------------------------------------------ #


async def test_a_new_event_with_auto_enrich_on_names_it_in_the_activity(enrich_on):
    owner = await _owner()
    async with SessionLocal() as db, db.begin():
        event = await configuration.create(
            db, actor=CurrentUser(id=owner, role="owner"), request_id="t", name="Booth",
            timezone="UTC", starts_at=datetime(2026, 5, 4).date(), ends_at=None,
            auto_enrich=True,
        )
        off = await configuration.create(
            db, actor=CurrentUser(id=owner, role="owner"), request_id="t", name="Quiet",
            timezone="UTC", starts_at=datetime(2026, 5, 4).date(), ends_at=None,
        )
    async with SessionLocal() as db:
        rows = {
            row.target_id: row.changed_fields
            for row in (await db.execute(select(AdminActivity))).scalars()
        }
    assert "auto_enrich" in rows[event.id]
    assert "auto_enrich" not in rows[off.id]


# --- through the API ----------------------------------------------------------------------- #


async def test_a_patch_response_carries_the_lookup(client, enrich_on):
    """docs/api.md: every lead body, PATCH included, carries `enrichment`."""
    token, event_id = await _setup(client)
    out = await _ingest(client, token, event_id, _body())
    await enrichment_jobs.run_due()
    r = await client.patch(
        f"/v1/leads/{out['id']}", json={"notes": "met at booth"}, headers=auth(token)
    )
    assert r.status_code == 200, r.text
    assert r.json()["enrichment"]["state"] == "done"
    assert r.json()["enrichment"]["written"] is True


async def test_a_member_cannot_turn_auto_enrich_on(client):
    from tests.helpers import otp_login

    owner_token, event_id = await _setup(client)
    member = (await otp_login(client, "member@example.com"))["access_token"]
    r = await client.patch(
        f"/v1/events/{event_id}", json={"auto_enrich": False}, headers=auth(member)
    )
    assert r.status_code == 403, r.text
    detail = (await client.get(f"/v1/events/{event_id}", headers=auth(owner_token))).json()
    assert detail["auto_enrich"] is True


async def _opt_in_event(client):
    token, event_id = await _setup(client)
    me = uuid.UUID((await client.get("/v1/me", headers=auth(token))).json()["id"])
    async with SessionLocal() as db, db.begin():
        notice = await consent.create_notice(
            db, actor=CurrentUser(id=me, role="owner"), request_id="t", region_key="eu",
            version="test-1", **FICTIONAL,
        )
    r = await client.patch(
        f"/v1/events/{event_id}",
        json={"consent_mode": "attendee_opt_in", "consent_notice_ids": [str(notice.id)]},
        headers=auth(token),
    )
    assert r.status_code == 200, r.text
    return token, event_id, notice.id


async def test_consent_granted_at_capture_on_an_opt_in_event_is_looked_up(client, enrich_on):
    token, event_id, notice = await _opt_in_event(client)
    granted = await _ingest(
        client, token, event_id, _body(consent=_decision("granted", notice))
    )
    assert granted["enrichment"]["state"] == "queued"
    declined = await _ingest(
        client, token, event_id, _body(last_name="Moss", consent=_decision("declined", notice))
    )
    assert declined["enrichment"] | {"finished_at": None} == {
        "state": "skipped", "decision": None, "email": None, "confidence": None,
        "providers": [], "reason": "consent_declined", "written": False, "simulated": False,
        "finished_at": None,
    }
    await enrichment_jobs.run_due()
    assert await _job_states(declined["id"]) == ["skipped"]
    async with SessionLocal() as db:
        row = await db.get(Lead, uuid.UUID(declined["id"]))
        assert row.email is None


@pytest.mark.skip(
    reason="PROPOSED CONTRACT: consent granted after capture (PATCH, spec CON-4) queues the "
    "lookup the capture skipped. Today no trigger runs after a PATCH, so the lead is never "
    "looked up; docs/operations.md limits lookups to capture and extraction."
)
async def test_proposed_contract_consent_granted_later_queues_the_lookup(client, enrich_on):
    token, event_id, notice = await _opt_in_event(client)
    out = await _ingest(client, token, event_id, _body())
    assert out["enrichment"]["state"] == "skipped"
    r = await client.patch(
        f"/v1/leads/{out['id']}", json={"consent": _decision("granted", notice)},
        headers=auth(token),
    )
    assert r.status_code == 200, r.text
    assert sorted(await _job_states(out["id"])) == ["queued", "skipped"]


async def test_jobs_listed_for_a_lead_never_carry_the_providers_sources(enrich_on):
    """A stored candidate holds exactly the five display keys: never a source URL."""
    await _queued_lead(company="Conflict Labs")
    await enrichment_jobs.run_due()
    async with SessionLocal() as db:
        (job,) = (await db.execute(select(EnrichmentJob))).scalars()
    assert job.candidates and all(
        set(c) == {"email", "confidence", "providers", "method", "gate"} for c in job.candidates
    )
