"""Enrichment jobs (spec ENR-2): the auto policy, the claim, the quota, and the write-back.

No test reaches a paid API: every run uses StubEnrichmentProvider (scripted by a word in the
company name) or a fake defined here. All people and companies are fictional, and every stub
address is on a reserved `.example` domain.
"""

import asyncio
import threading
import time
import uuid
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import event as sa_event
from sqlalchemy import func, select, text

from app.config import settings
from app.core import enrichment, enrichment_jobs, marketo_sync
from app.core.enrichment import EnrichmentResult, StubEnrichmentProvider
from app.core.guardrails import (
    check_production_runtime,
    check_worker_runtime,
    integration_violations,
)
from app.core.marketo import StubMarketoClient, connection_fingerprint
from app.database import SessionLocal, engine
from app.models import EnrichmentJob, EnrichmentQuota, Event, EventCustomField, Lead
from app.worker import (
    ENRICHMENT_RUN_TIMEOUT_SECONDS,
    WorkerSettings,
    enrich_leads,
    sweep_marketo_eligibility,
)
from tests.test_marketo_sync import PROGRAM, STATUS, _owner, _sql

STUB_EMAIL = "pat.lane@fictionalco.example"  # the stub's agreed answer for Pat Lane, Fictional Co


@pytest.fixture
def enrich_on(monkeypatch):
    monkeypatch.setattr(settings, "enrichment_provider", "stub")
    monkeypatch.setattr(settings, "enrichment_daily_cap", 100)


async def _event(owner, *, auto=True, mode="event_default", **values) -> uuid.UUID:
    async with SessionLocal() as db, db.begin():
        event = Event(
            name="Enrich Booth", timezone="UTC", starts_at=date(2026, 5, 4), created_by=owner,
            consent_mode=mode, auto_enrich=auto, **values,
        )
        db.add(event)
        await db.flush()
        return event.id


async def _lead(event_id, owner, **extra) -> uuid.UUID:
    values = {
        "event_id": event_id, "captured_by": owner, "client_uuid": uuid.uuid4(), "email": None,
        "first_name": "Pat", "last_name": "Lane", "company": "Fictional Co",
        "scorable": True, "needs_review": True, "consent_basis": "legitimate_interest",
        "notice_version": "v1", "captured_at": datetime(2026, 5, 4, 17, 0, tzinfo=UTC),
    }
    async with SessionLocal() as db, db.begin():
        lead = Lead(**(values | extra))
        db.add(lead)
        await db.flush()
        return lead.id


async def _queue(lead_id) -> None:
    async with SessionLocal() as db, db.begin():
        await enrichment_jobs.queue_auto(db, await db.get(Lead, lead_id))


async def _queued_lead(owner=None, event_id=None, **lead) -> uuid.UUID:
    owner = owner or await _owner()
    event_id = event_id or await _event(owner)
    lead_id = await _lead(event_id, owner, **lead)
    await _queue(lead_id)
    return lead_id


async def _jobs(lead_id) -> list[EnrichmentJob]:
    async with SessionLocal() as db:
        return list(
            (
                await db.execute(
                    select(EnrichmentJob)
                    .where(EnrichmentJob.lead_id == lead_id)
                    .order_by(EnrichmentJob.created_at, EnrichmentJob.id)
                )
            ).scalars()
        )


async def _job(lead_id) -> EnrichmentJob:
    jobs = await _jobs(lead_id)
    assert len(jobs) == 1, jobs
    return jobs[0]


async def _lead_row(lead_id) -> Lead:
    async with SessionLocal() as db:
        return await db.get(Lead, lead_id)


async def _due() -> None:
    await _sql("UPDATE enrichment_job SET next_attempt_at = now() WHERE state = 'queued'")


async def _used() -> int:
    async with SessionLocal() as db:
        return (await db.execute(select(func.coalesce(func.sum(EnrichmentQuota.used), 0)))).scalar()


async def _claim() -> list[enrichment_jobs.Claim]:
    async with SessionLocal() as db, db.begin():
        return (await enrichment_jobs.claim(db))[1]


QUERY = enrichment.EnrichmentQuery("Pat", "Lane", "Fictional Co")


def _agreed() -> EnrichmentResult:
    return StubEnrichmentProvider().enrich(QUERY)


class _Counting:
    """The stub, counting calls (a fake must answer like the stub to reach the write-back)."""

    name, version = "stub", "stub-1"

    def __init__(self):
        self.calls = 0

    def enrich(self, query, *, deadline_seconds=200.0):
        self.calls += 1
        return StubEnrichmentProvider().enrich(query)


# --- the provider switch ------------------------------------------------------------------- #


async def test_disabled_provider_queues_nothing_and_the_cron_runs_no_statement():
    assert settings.enrichment_provider == "disabled"  # the shipped default
    owner = await _owner()
    lead_id = await _lead(await _event(owner), owner)
    await _queue(lead_id)
    assert await _jobs(lead_id) == []
    statements = []

    def record(conn, cursor, statement, *args):
        statements.append(statement)

    sa_event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        assert await enrich_leads({}) == 0
    finally:
        sa_event.remove(engine.sync_engine, "before_cursor_execute", record)
    assert statements == []


@pytest.mark.parametrize("provider", ["waterfall", "sumble"])
async def test_a_real_provider_without_its_keys_skips_without_spending(monkeypatch, provider):
    monkeypatch.setattr(settings, "enrichment_provider", provider)
    monkeypatch.setattr(settings, "enrichment_daily_cap", 5)
    monkeypatch.setattr(settings, "sumble_api_key", "")
    monkeypatch.setattr(settings, "anthropic_api_key", "")
    lead_id = await _queued_lead()
    assert (await _job(lead_id)).state == "queued"
    await enrich_leads({})
    job = await _job(lead_id)
    assert (job.state, job.reason) == ("skipped", "provider_unavailable")
    assert await _used() == 0


async def test_stub_then_disabled_then_stub_leaves_jobs_queued_and_resumes(monkeypatch, enrich_on):
    lead_id = await _queued_lead()
    monkeypatch.setattr(settings, "enrichment_provider", "disabled")
    assert await enrich_leads({}) == 0
    assert (await _job(lead_id)).state == "queued"
    monkeypatch.setattr(settings, "enrichment_provider", "stub")
    assert await enrich_leads({}) == 1
    assert (await _lead_row(lead_id)).email == STUB_EMAIL


# --- the auto policy ----------------------------------------------------------------------- #


async def test_auto_policy_matrix(enrich_on):
    owner = await _owner()
    on, off = await _event(owner), await _event(owner, auto=False)
    opt_in = await _event(owner, mode="attendee_opt_in")

    async def outcome(event_id, **lead):
        lead_id = await _lead(event_id, owner, **lead)
        await _queue(lead_id)
        return [(j.state, j.reason) for j in await _jobs(lead_id)]

    assert await outcome(off) == []
    assert await outcome(on, email="pat@fictional.example") == []
    assert await outcome(on, dedup_state="duplicate") == []
    assert await outcome(on) == [("queued", None)]
    assert await outcome(on, company=None) == [("skipped", "insufficient_input")]
    assert await outcome(on, first_name="  ") == [("skipped", "insufficient_input")]
    # A consent hold (spec CON-6) never reaches a third party.
    assert await outcome(opt_in) == [("skipped", "consent_not_asked")]
    assert await outcome(on, consent_method="attendee_screen", consent_decision="declined") == [
        ("skipped", "consent_declined")
    ]
    assert await outcome(on, consent_method="attendee_screen", consent_decision="pending") == [
        ("skipped", "consent_pending")
    ]


async def test_auto_policy_looks_a_lead_up_once(enrich_on):
    """R9: a lead that ever had a job that was not skipped never gets another; an open job
    makes a second queue a no-op; a skipped job does not count."""
    owner = await _owner()
    event_id = await _event(owner)
    lead_id = await _queued_lead(owner, event_id)
    await _queue(lead_id)
    assert [j.state for j in await _jobs(lead_id)] == ["queued"]
    await _sql("UPDATE enrichment_job SET state = 'not_found' WHERE lead_id = :id", id=lead_id)
    await _queue(lead_id)
    assert [j.state for j in await _jobs(lead_id)] == ["not_found"]

    skipped = await _lead(event_id, owner, company=None)
    await _queue(skipped)
    await _sql("UPDATE lead SET company = 'Fictional Co' WHERE id = :id", id=skipped)
    await _queue(skipped)
    assert [j.state for j in await _jobs(skipped)] == ["skipped", "queued"]


# --- the claim ----------------------------------------------------------------------------- #


async def test_overlapping_runs_never_exceed_the_concurrency_bound(monkeypatch, enrich_on):
    monkeypatch.setattr(settings, "enrichment_concurrency", 2)
    owner = await _owner()
    event_id = await _event(owner)
    for n in range(5):
        await _queued_lead(owner, event_id, last_name=f"Lane{n}")
    release, both, lock = threading.Event(), threading.Event(), threading.Lock()
    active = {"now": 0, "peak": 0}

    class Held:
        name, version = "stub", "held-1"

        def enrich(self, query, *, deadline_seconds=200.0):
            with lock:
                active["now"] += 1
                active["peak"] = max(active["peak"], active["now"])
                if active["now"] == 2:
                    both.set()
            release.wait(20)
            with lock:
                active["now"] -= 1
            return StubEnrichmentProvider().enrich(query)

    runs = [asyncio.create_task(enrichment_jobs.run_due(Held())) for _ in range(3)]
    assert await asyncio.to_thread(both.wait, 10)
    await asyncio.sleep(0.5)  # every run has claimed by now; none may start a third attempt
    async with SessionLocal() as db:
        running = (
            await db.execute(select(func.count()).where(EnrichmentJob.state == "running"))
        ).scalar()
    release.set()
    results = await asyncio.gather(*runs)
    assert running == 2
    assert active["peak"] == 2
    assert sum(r.claimed for r in results) == 2


async def test_a_stale_claim_is_taken_over_and_a_cut_off_last_attempt_fails(enrich_on):
    owner = await _owner()
    event_id = await _event(owner)
    retry_id = await _queued_lead(owner, event_id)
    last_id = await _queued_lead(owner, event_id, last_name="Moss")
    first = await _claim()
    assert len(first) == 2
    stale = datetime.now(UTC) - timedelta(seconds=enrichment_jobs.STALE_CLAIM_SECONDS + 1)
    await _sql("UPDATE enrichment_job SET claim_at = :at", at=stale)
    await _sql(
        "UPDATE enrichment_job SET attempts = :n WHERE lead_id = :id",
        n=settings.enrichment_max_tries, id=last_id,
    )
    (taken,) = await _claim()
    assert taken.lead_id == retry_id and taken.attempts == 2
    assert taken.token not in {c.token for c in first}
    job = await _job(last_id)
    assert (job.state, job.error, job.claim_token) == ("failed", "attempt_cut_off", None)


async def test_a_late_write_after_a_takeover_is_refused(enrich_on):
    lead_id = await _queued_lead()
    (old,) = await _claim()
    stale = datetime.now(UTC) - timedelta(seconds=enrichment_jobs.STALE_CLAIM_SECONDS + 1)
    await _sql("UPDATE enrichment_job SET claim_at = :at", at=stale)
    (new,) = await _claim()
    result = _agreed()
    assert await enrichment_jobs.apply_result(old, QUERY, result, "stub") == "stale"
    assert (await _lead_row(lead_id)).email is None
    job = await _job(lead_id)
    assert (job.state, job.claim_token, job.candidates) == ("running", new.token, [])
    assert await enrichment_jobs.apply_result(new, QUERY, result, "stub") == "written"
    assert (await _lead_row(lead_id)).email == STUB_EMAIL


async def test_retryable_errors_retry_until_the_attempts_run_out(enrich_on):
    lead_id = await _queued_lead(company="Flaky Co")
    for attempt in range(1, settings.enrichment_max_tries):
        run = await enrichment_jobs.run_due()
        assert run.outcomes == ("queued",)
        job = await _job(lead_id)
        assert (job.state, job.attempts, job.error) == ("queued", attempt, "provider_unavailable")
        assert job.next_attempt_at > datetime.now(UTC)  # backed off: not due yet
        assert (await enrichment_jobs.run_due()).claimed == 0
        await _due()
    assert (await enrichment_jobs.run_due()).outcomes == ("failed",)
    job = await _job(lead_id)
    assert (job.state, job.attempts, job.claim_token) == ("failed", 3, None)
    assert job.finished_at is not None
    assert await _used() == 3  # every attempt reserved its unit


async def test_a_non_retryable_error_fails_at_once(enrich_on):
    lead_id = await _queued_lead(company="Forbidden Co")
    assert (await enrichment_jobs.run_due()).outcomes == ("failed",)
    job = await _job(lead_id)
    assert (job.state, job.reason, job.attempts) == ("failed", "provider_forbidden", 1)


async def test_an_attempt_past_its_deadline_is_a_retryable_failure(monkeypatch, enrich_on):
    monkeypatch.setattr(enrichment_jobs, "ATTEMPT_DEADLINE_SECONDS", 0.2)

    class Slow:
        name, version = "stub", "slow-1"

        def enrich(self, query, *, deadline_seconds=200.0):
            time.sleep(1)
            return StubEnrichmentProvider().enrich(query)

    monkeypatch.setattr(settings, "enrichment_concurrency", 1)
    owner = await _owner()
    event_id = await _event(owner)
    lead_id = await _queued_lead(owner, event_id)
    other = await _queued_lead(owner, event_id, last_name="Moss")
    assert (await enrichment_jobs.run_due(Slow())).outcomes == ("timed_out",)
    # The thread cannot be stopped, so the job keeps its slot until the claim goes stale.
    job = await _job(lead_id)
    assert (job.state, job.error, job.attempts) == ("running", "attempt_deadline", 1)
    assert (await enrichment_jobs.run_due()).claimed == 0
    assert (await _job(other)).state == "queued"
    stale = datetime.now(UTC) - timedelta(seconds=enrichment_jobs.STALE_CLAIM_SECONDS + 1)
    await _sql("UPDATE enrichment_job SET claim_at = :at WHERE lead_id = :id", at=stale, id=lead_id)
    assert (await enrichment_jobs.run_due()).outcomes == ("written",)
    assert (await _job(lead_id)).attempts == 2
    assert (await _lead_row(lead_id)).email == STUB_EMAIL


async def test_a_provider_that_raises_is_retried(enrich_on):
    class Broken:
        name, version = "stub", "broken-1"

        def enrich(self, query, *, deadline_seconds=200.0):
            raise RuntimeError("Pat Lane")  # a provider bug must not reach the job row

    lead_id = await _queued_lead()
    assert (await enrichment_jobs.run_due(Broken())).outcomes == ("queued",)
    assert (await _job(lead_id)).error == "provider_raised: RuntimeError"


# --- the quota ----------------------------------------------------------------------------- #


async def test_a_zero_cap_spends_nothing_and_gives_the_attempt_back(monkeypatch, enrich_on):
    monkeypatch.setattr(settings, "enrichment_daily_cap", 0)
    provider = _Counting()
    lead_id = await _queued_lead()
    assert (await enrichment_jobs.run_due(provider)).outcomes == ("capped",)
    job = await _job(lead_id)
    assert (job.state, job.reason, job.attempts, job.claim_token) == (
        "queued", "daily_cap", 0, None,
    )
    assert job.next_attempt_at > datetime.now(UTC)
    assert provider.calls == 0
    async with SessionLocal() as db:
        assert (await db.execute(select(func.count()).select_from(EnrichmentQuota))).scalar() == 0
    # The cap is raised: the refunded job runs on its first attempt once it is due.
    monkeypatch.setattr(settings, "enrichment_daily_cap", 1)
    await _due()
    assert (await enrichment_jobs.run_due(provider)).outcomes == ("written",)
    assert (await _job(lead_id)).attempts == 1
    assert await _used() == 1


async def test_two_reservations_at_the_cap_take_one_unit():
    when = datetime(2026, 5, 4, 12, 0, tzinfo=UTC)
    await _sql("INSERT INTO enrichment_quota (day, used) VALUES (:day, 2)", day=when.date())

    async def reserve():
        async with SessionLocal() as db, db.begin():
            return await enrichment_jobs.reserve_quota(db, 3, when)

    assert sorted(await asyncio.gather(reserve(), reserve())) == [False, True]
    assert await _used() == 3


async def test_the_cap_counts_per_utc_day(monkeypatch, enrich_on):
    monkeypatch.setattr(settings, "enrichment_daily_cap", 1)
    owner = await _owner()
    event_id = await _event(owner)
    first = await _queued_lead(owner, event_id)
    second = await _queued_lead(owner, event_id, last_name="Moss")
    clock = {"now": datetime(2026, 5, 4, 23, 59, 59, tzinfo=UTC)}
    monkeypatch.setattr(enrichment_jobs, "now", lambda: clock["now"])
    await _sql("UPDATE enrichment_job SET next_attempt_at = :at", at=clock["now"])
    outcomes = sorted((await enrichment_jobs.run_due()).outcomes)
    assert outcomes == ["capped", "written"]
    clock["now"] = datetime(2026, 5, 5, 0, 0, 1, tzinfo=UTC) + enrichment_jobs.CAP_RETRY
    assert (await enrichment_jobs.run_due()).outcomes == ("written",)
    async with SessionLocal() as db:
        rows = dict((await db.execute(select(EnrichmentQuota.day, EnrichmentQuota.used))).all())
    assert rows == {date(2026, 5, 4): 1, date(2026, 5, 5): 1}
    assert {(await _lead_row(i)).email for i in (first, second)} == {
        STUB_EMAIL, "pat.moss@fictionalco.example",
    }


# --- the write-back ------------------------------------------------------------------------ #


async def test_an_agreed_result_writes_the_email_and_lifts_review(enrich_on):
    lead_id = await _queued_lead(scorable=False)
    before = await _lead_row(lead_id)
    assert (await enrichment_jobs.run_due()).outcomes == ("written",)
    lead = await _lead_row(lead_id)
    assert (lead.email, lead.scorable, lead.needs_review) == (STUB_EMAIL, True, False)
    assert lead.updated_at > before.updated_at
    assert lead.edited_fields == []  # the worker's write is not a rep edit
    job = await _job(lead_id)
    assert (job.state, job.decision, job.written_email, job.reason) == (
        "done", "agreed", STUB_EMAIL, "providers_agree",
    )
    assert (job.provider, job.provider_version, job.claim_token) == ("stub", "stub-1", None)
    assert job.candidates == [
        {"email": STUB_EMAIL, "confidence": 0.93, "providers": ["sumble", "claude"],
         "method": "vendor", "gate": "known_domain"},
    ]


@pytest.mark.parametrize(
    "company,decision,reason",
    [
        ("Review Labs", "single", "unconfirmed_domain"),
        ("Sumble Labs", "single", "sumble_only"),
        ("Conflict Labs", "conflict", "providers_disagree"),
        ("Personal Labs", "agreed", "consumer_mail"),
    ],
)
async def test_only_an_agreed_work_address_is_written(enrich_on, company, decision, reason):
    lead_id = await _queued_lead(company=company)
    assert (await enrichment_jobs.run_due()).outcomes == ("review",)
    lead = await _lead_row(lead_id)
    assert (lead.email, lead.needs_review) == (None, True)
    job = await _job(lead_id)
    assert (job.state, job.decision, job.reason, job.written_email) == (
        "done", decision, reason, None,
    )
    assert 1 <= len(job.candidates) <= 3


async def test_a_claude_only_candidate_above_the_threshold_is_not_written(enrich_on):
    """Decision single at 0.95: only agreement writes (BDFL M3), whatever the confidence."""

    class ClaudeOnly:
        name, version = "stub", "claude-only-1"

        def enrich(self, query, *, deadline_seconds=200.0):
            candidate = enrichment.Candidate(
                "pat.lane@fictionalco.example", 0.95, ("claude",), "found", "known_domain"
            )
            return EnrichmentResult(
                decision="single", email=candidate.email, confidence=0.95,
                candidates=[candidate], reason="single_provider", provider_version="c-1",
            )

    lead_id = await _queued_lead()
    assert (await enrichment_jobs.run_due(ClaudeOnly())).outcomes == ("review",)
    assert (await _lead_row(lead_id)).email is None


async def test_a_decision_outside_the_contract_fails_without_a_retry(enrich_on):
    class Unknown:
        name, version = "stub", "unknown-1"

        def enrich(self, query, *, deadline_seconds=200.0):
            result = _agreed()
            result.decision = "maybe"
            return result

    lead_id = await _queued_lead()
    assert (await enrichment_jobs.run_due(Unknown())).outcomes == ("failed",)
    job = await _job(lead_id)
    assert (job.state, job.reason, job.attempts, job.claim_token) == (
        "failed", "provider_error", 1, None,
    )
    assert (job.candidates, job.decision) == ([], None)
    assert (await _lead_row(lead_id)).email is None


async def test_an_overlong_reason_is_cut_to_fit_the_job_row(enrich_on):
    class Wordy:
        name, version = "stub", "wordy-1"

        def enrich(self, query, *, deadline_seconds=200.0):
            result = _agreed()
            result.reason = "r" * 60
            return result

    lead_id = await _queued_lead()
    outcome = (await enrichment_jobs.run_due(Wordy())).outcomes
    assert outcome != ("error",)
    job = await _job(lead_id)
    assert (job.reason, job.claim_token) == ("r" * 40, None)
    assert job.state != "running"


async def test_nobody_found_is_not_found(enrich_on):
    lead_id = await _queued_lead(company="Nobody Labs")
    assert (await enrichment_jobs.run_due()).outcomes == ("not_found",)
    job = await _job(lead_id)
    assert (job.state, job.decision, job.email, job.candidates) == ("not_found", "none", None, [])


async def test_an_address_another_primary_holds_is_email_in_use(enrich_on):
    owner = await _owner()
    event_id = await _event(owner)
    holder = await _lead(event_id, owner, email=STUB_EMAIL.upper(), last_name="Other")
    lead_id = await _queued_lead(owner, event_id)
    assert (await enrichment_jobs.run_due()).outcomes == ("no_change",)
    job = await _job(lead_id)
    assert (job.state, job.reason, job.written_email) == ("no_change", "email_in_use", None)
    assert (await _lead_row(lead_id)).email is None
    assert (await _lead_row(holder)).email == STUB_EMAIL.upper()


async def test_a_capture_that_takes_the_address_mid_write_is_email_in_use(monkeypatch, enrich_on):
    """The case-folded check passed, then another capture committed the address: the unique
    index refuses the write and the job ends as email_in_use."""
    owner = await _owner()
    event_id = await _event(owner)
    lead_id = await _queued_lead(owner, event_id)
    real = enrichment_jobs._needs_review_with
    raced = []

    async def racing(db, lead, email):
        if not raced:
            raced.append(await _lead(event_id, owner, email=email, last_name="Racer"))
        return await real(db, lead, email)

    monkeypatch.setattr(enrichment_jobs, "_needs_review_with", racing)
    assert (await enrichment_jobs.run_due()).outcomes == ("no_change",)
    job = await _job(lead_id)
    assert (job.state, job.reason) == ("no_change", "email_in_use")
    assert (await _lead_row(lead_id)).email is None


async def test_a_rep_owned_email_is_never_written(enrich_on):
    lead_id = await _queued_lead(edited_fields=["email"])
    assert (await enrichment_jobs.run_due()).outcomes == ("no_change",)
    job = await _job(lead_id)
    assert (job.state, job.reason) == ("no_change", "rep_edited")
    assert (await _lead_row(lead_id)).email is None


async def test_an_email_that_arrives_during_the_lookup_is_kept(enrich_on):
    lead_id = await _queued_lead()
    (claim,) = await _claim()
    await _sql("UPDATE lead SET email = 'pat@fictional.example' WHERE id = :id", id=lead_id)
    result = _agreed()
    assert await enrichment_jobs.apply_result(claim, QUERY, result, "stub") == "no_change"
    assert (await _job(lead_id)).reason == "email_present"
    assert (await _lead_row(lead_id)).email == "pat@fictional.example"


async def test_a_result_for_a_changed_name_or_company_is_not_kept(enrich_on):
    lead_id = await _queued_lead()
    (claim,) = await _claim()
    await _sql("UPDATE lead SET last_name = 'Lane-Moss' WHERE id = :id", id=lead_id)
    assert await enrichment_jobs.apply_result(claim, QUERY, _agreed(), "stub") == "no_change"
    job = await _job(lead_id)
    assert (job.state, job.reason, job.candidates, job.email) == (
        "no_change", "input_changed", [], None,
    )
    assert (await _lead_row(lead_id)).email is None


async def test_the_query_carries_the_badge_details_present_and_nothing_else(enrich_on):
    owner = await _owner()
    event_id = await _event(owner)
    full = await _lead(
        event_id, owner, job_title=" Staff  Engineer ", city="Portland", state="OR",
        country="United States", linkedin_url="https://www.linkedin.com/in/pat-lane-example",
        job_title_raw="RAW TITLE", company_raw="RAW CO", full_name_raw="RAW NAME",
        phone_raw="+1 555 0100", notes="met at booth", hot_flag=True,
    )
    bare = await _lead(event_id, owner, last_name="Moss", city="", country="  ")
    seen = []

    class Recording:
        name, version = "stub", "recording-1"

        def enrich(self, query, *, deadline_seconds=200.0):
            seen.append(query)
            return StubEnrichmentProvider().enrich(query)

    for lead_id in (full, bare):
        await _queue(lead_id)
    await enrichment_jobs.run_due(Recording())
    by_last = {q.last_name: q for q in seen}
    assert by_last["Lane"] == enrichment.EnrichmentQuery(
        "Pat", "Lane", "Fictional Co", job_title="Staff Engineer", city="Portland", state="OR",
        country="United States", linkedin_url="https://www.linkedin.com/in/pat-lane-example",
    )
    assert by_last["Moss"] == enrichment.EnrichmentQuery("Pat", "Moss", "Fictional Co")
    assert by_last["Moss"].hints() == {}
    sent = repr(seen)
    for private in ("RAW", "555", "booth", "@"):
        assert private not in sent


async def test_a_corrected_hint_does_not_discard_the_result(enrich_on):
    lead_id = await _queued_lead()
    (claim,) = await _claim()
    await _sql("UPDATE lead SET job_title = 'Director' WHERE id = :id", id=lead_id)
    assert await enrichment_jobs.apply_result(claim, QUERY, _agreed(), "stub") == "written"


async def test_a_lead_that_got_an_email_before_its_attempt_spends_nothing(enrich_on):
    lead_id = await _queued_lead()
    await _sql("UPDATE lead SET email = 'pat@fictional.example' WHERE id = :id", id=lead_id)
    provider = _Counting()
    assert (await enrichment_jobs.run_due(provider)).outcomes == ("skipped",)
    assert (provider.calls, await _used()) == (0, 0)
    assert (await _job(lead_id)).reason == "email_present"


# --- review is lowered, never raised ------------------------------------------------------- #


async def _required_question(event_id) -> None:
    async with SessionLocal() as db, db.begin():
        db.add(EventCustomField(
            event_id=event_id, key="timeline", label="Timeline", field_type="text", required=True,
        ))


async def test_needs_review_is_lowered_never_raised(enrich_on):
    owner = await _owner()
    event_id = await _event(owner)
    await _required_question(event_id)
    open_review = await _queued_lead(owner, event_id)  # missing email and the answer
    cleared = await _queued_lead(owner, event_id, last_name="Moss", needs_review=False)
    await enrichment_jobs.run_due()
    # The unanswered question keeps the first in review; the second was cleared by a rep and
    # stays cleared even though the derivation would flag it.
    assert (await _lead_row(open_review)).needs_review is True
    assert (await _lead_row(cleared)).needs_review is False
    assert (await _lead_row(open_review)).email == STUB_EMAIL


async def test_a_rep_review_flag_stays(enrich_on):
    lead_id = await _queued_lead(edited_fields=["needs_review"])
    await enrichment_jobs.run_due()
    lead = await _lead_row(lead_id)
    assert (lead.email, lead.needs_review) == (STUB_EMAIL, True)


@pytest.mark.parametrize("confidence,review", [(0.95, False), (0.5, True), (None, True)])
async def test_a_photo_lead_keeps_extractions_confidence_rule(enrich_on, confidence, review):
    lead_id = await _queued_lead(
        image_object_key=f"{uuid.uuid4()}/badge.jpg", extraction_state="needs_review",
        overall_confidence=confidence, source_type="photo",
    )
    await enrichment_jobs.run_due()
    lead = await _lead_row(lead_id)
    assert (lead.email, lead.needs_review) == (STUB_EMAIL, review)


# --- the view and provenance --------------------------------------------------------------- #


async def _view(lead_id):
    async with SessionLocal() as db:
        lead = await db.get(Lead, lead_id)
        return (await enrichment_jobs.lead_enrichments(db, [lead])).get(lead_id)


async def test_the_view_shows_the_best_candidate_and_marks_the_stub_simulated(enrich_on):
    lead_id = await _queued_lead()
    queued = await _view(lead_id)
    assert (queued.state, queued.email, queued.providers, queued.written) == (
        "queued", None, [], False,
    )
    await enrichment_jobs.run_due()
    view = await _view(lead_id)
    assert view.model_dump() == {
        "state": "done", "decision": "agreed", "email": STUB_EMAIL, "confidence": 0.93,
        "providers": ["sumble", "claude"], "reason": "providers_agree", "written": True,
        "simulated": True, "finished_at": (await _job(lead_id)).finished_at,
    }


async def test_the_view_never_ships_a_consumer_mail_address(enrich_on):
    lead_id = await _queued_lead(company="Personal Labs")
    await enrichment_jobs.run_due()
    view = await _view(lead_id)
    assert (view.email, view.reason, view.written) == (None, "consumer_mail", False)
    assert (await _job(lead_id)).email == "pat.lane@gmail.com"  # stored for the decision only


async def test_provenance_comes_from_the_job_that_wrote_the_email(enrich_on):
    lead_id = await _queued_lead()
    await enrichment_jobs.run_due()
    # A later job (here a skipped one) must not hide where the email came from.
    await _sql(
        "INSERT INTO enrichment_job (id, lead_id, state, reason, created_at) "
        "VALUES (:id, :lead, 'skipped', 'email_present', now() + interval '1 minute')",
        id=uuid.uuid4(), lead=lead_id,
    )
    view = await _view(lead_id)
    assert (view.state, view.written, view.email) == ("done", True, STUB_EMAIL)
    # A rep's correction replaces the address: the job is still shown, no longer as written.
    await _sql("UPDATE lead SET email = 'pat@fictional.example' WHERE id = :id", id=lead_id)
    assert (await _view(lead_id)).written is False


async def test_one_query_picks_one_job_per_lead_for_a_page_of_leads(enrich_on):
    # The leads page asks for every lead at once (lead_views), so DISTINCT ON must split by
    # lead: each lead gets its own pick, never another lead's job, and a lead with no job is
    # left out rather than given one.
    owner = await _owner()
    event_id = await _event(owner)
    written = await _queued_lead(owner, event_id)
    await enrichment_jobs.run_due()
    pending = await _queued_lead(owner, event_id, company="Pending Co")
    no_job = await _lead(event_id, owner)
    for lead_id, offset in ((written, "1 minute"), (pending, "-1 hour")):
        await _sql(
            "INSERT INTO enrichment_job (id, lead_id, state, reason, created_at) "
            f"VALUES (:id, :lead, 'skipped', 'email_present', now() + interval '{offset}')",
            id=uuid.uuid4(), lead=lead_id,
        )
    assert await _jobs(no_job) == []
    async with SessionLocal() as db:
        leads = [await db.get(Lead, i) for i in (pending, no_job, written)]
        views = await enrichment_jobs.lead_enrichments(db, leads)
        assert await enrichment_jobs.lead_enrichments(db, []) == {}  # an empty page: no query
    assert set(views) == {written, pending}
    # The job that wrote the email beats a later one; with none written, the latest wins.
    assert (views[written].state, views[written].written) == ("done", True)
    assert (views[pending].state, views[pending].written) == ("queued", False)


async def test_a_job_goes_with_its_lead(enrich_on):
    lead_id = await _queued_lead()
    await _sql("DELETE FROM lead WHERE id = :id", id=lead_id)
    assert await _jobs(lead_id) == []


async def test_a_deleted_lead_ends_its_attempt_without_a_write(enrich_on):
    lead_id = await _queued_lead()
    (claim,) = await _claim()
    await _sql("DELETE FROM lead WHERE id = :id", id=lead_id)
    result = _agreed()
    assert await enrichment_jobs.apply_result(claim, QUERY, result, "stub") == "missing"


# --- Marketo ------------------------------------------------------------------------------- #


async def test_a_written_email_lifts_the_no_email_hold_and_syncs(monkeypatch, enrich_on):
    monkeypatch.setattr(settings, "marketo_provider", "stub")
    monkeypatch.setattr(settings, "marketo_base_url", "https://mkto.example")
    monkeypatch.setattr(settings, "marketo_client_id", "scanme-tests")
    fp = connection_fingerprint(settings)
    owner = await _owner()
    event_id = await _event(
        owner, marketo_enabled=True, marketo_program_id=PROGRAM, marketo_member_status=STATUS,
        marketo_checked_at=datetime.now(UTC), marketo_config_generation=1,
        marketo_check_digest=marketo_sync.check_digest(fp, PROGRAM, STATUS),
    )
    lead_id = await _queued_lead(owner, event_id, needs_review=False)
    await sweep_marketo_eligibility({})
    async with SessionLocal() as db:
        row = (await db.execute(text(
            "SELECT state, hold_reason FROM marketo_sync WHERE lead_id = :id"), {"id": lead_id}
        )).one()
    assert tuple(row) == ("held", "no_email")
    await enrichment_jobs.run_due()
    await sweep_marketo_eligibility({})
    async with SessionLocal() as db, db.begin():
        connection = await marketo_sync.register_connection(db)
    client = StubMarketoClient()
    run = await marketo_sync.sync_marketo_leads(client, connection)
    assert run.synced == 1
    async with SessionLocal() as db:
        state = (await db.execute(text(
            "SELECT state FROM marketo_sync WHERE lead_id = :id"), {"id": lead_id}
        )).scalar()
    assert state == "synced"


# --- timing and boot guards ---------------------------------------------------------------- #


def test_the_attempt_deadline_run_timeout_and_stale_age_are_ordered():
    """D < T < S (app.core.enrichment_jobs): an attempt has stopped before its run is cut off,
    and a cut-off run has stopped before another worker may take over its claims. The
    provider's own deadline is inside D."""
    deadline = enrichment_jobs.ATTEMPT_DEADLINE_SECONDS
    stale = enrichment_jobs.STALE_CLAIM_SECONDS
    assert enrichment.DEFAULT_DEADLINE_SECONDS < deadline < ENRICHMENT_RUN_TIMEOUT_SECONDS < stale
    (job,) = [c for c in WorkerSettings.cron_jobs if c.coroutine is enrich_leads]
    assert (job.timeout_s, job.max_tries, job.second) == (
        ENRICHMENT_RUN_TIMEOUT_SECONDS, 1, {0, 20, 40},
    )


def test_the_claim_lock_key_cannot_meet_another_advisory_lock():
    # hashtext() is int4 and the owner bootstrap key is 7723391; this key is above int4.
    assert enrichment_jobs.ENRICHMENT_CLAIM_LOCK_KEY > 2**31
    assert enrichment_jobs.ENRICHMENT_CLAIM_LOCK_KEY < 2**63


@pytest.mark.parametrize(
    "provider,cap,refused",
    [
        ("disabled", None, False),
        ("stub", None, True),
        ("stub", -1, True),
        ("stub", 0, False),
        ("waterfall", None, True),
        ("sumble", 40, False),
    ],
)
def test_both_processes_refuse_a_provider_without_a_cap(provider, cap, refused):
    s = settings.model_copy(update={
        "enrichment_provider": provider, "enrichment_daily_cap": cap,
        "sumble_api_key": "k", "anthropic_api_key": "a",  # fakes: the key check is not this one
    })
    problems = [p for p in integration_violations(s) if "ENRICHMENT_DAILY_CAP" in p]
    assert bool(problems) is refused
    for check in (check_worker_runtime, check_production_runtime):
        if refused:
            with pytest.raises(RuntimeError, match="ENRICHMENT_DAILY_CAP"):
                check(s)
        else:
            check(s)


def test_a_blank_cap_from_compose_is_a_missing_cap():
    from app.config import Settings

    assert Settings(enrichment_daily_cap="", _env_file=None).enrichment_daily_cap is None
    assert Settings(enrichment_daily_cap="40", _env_file=None).enrichment_daily_cap == 40
