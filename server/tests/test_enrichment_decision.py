"""The enrichment decision (spec ENR-1): the code-only gate, agreement by mailbox, the write
rule, both real providers end to end over fakes, the stub, provider selection, and the hosted
boot guard. No test reaches Sumble or Anthropic (see enrichment_fakes)."""

import os
import re
import subprocess
import sys
import threading
from pathlib import Path

import anthropic
import httpx
import pytest

from app.config import Settings
from app.core import enrichment
from app.core.enrichment import (
    AGREE_CONFIDENCE,
    Candidate,
    EnrichmentQuery,
    EnrichmentResult,
    StubEnrichmentProvider,
    get_enrichment_provider,
    is_writable,
)
from app.core.enrichment_waterfall import (
    Answer,
    ClaudeResearcher,
    SumbleOnlyProvider,
    WaterfallProvider,
    decide,
    gate,
    independent,
    mailbox,
    site,
)
from app.core.guardrails import check_worker_runtime, integration_violations
from app.core.sumble import SumbleClient
from tests.enrichment_fakes import (
    FakeAnthropic,
    FakeClock,
    SumbleFake,
    claude_replies,
    hits,
    message,
    refuse_network,
    revealed,
)

pytestmark = pytest.mark.usefixtures("refuse_network")
__all__ = ["refuse_network"]

ANN = EnrichmentQuery("Ann", "Lee", "Acme")
V = "test-version"


def sumble(email, url="https://sumble.com/p/1", domain=None):
    if domain is None:
        domain = email.split("@")[1] if email and "gmail" not in email else ""
    return Answer("sumble", email, 0.80, "vendor", domain, [url] if url else [])


def claude(
    email, confidence, sources=("https://acme.com/team",), domain="acme.com", method="found"
):
    return Answer("claude", email, confidence, method, domain, list(sources))


# --- Gate (benchmark domaincheck code rules) -------------------------------------------------


@pytest.mark.parametrize(
    ("email", "known", "want"),
    [
        ("a@acme.com", ["acme.com"], "known_domain"),
        ("a@us.acme.com", ["www.acme.com"], "known_domain"),
        ("a@acme.com", ["Acme Corp (acme.com)"], "known_domain"),
        ("a@ACME.com", ["acme.com"], "known_domain"),
        ("a@eu.mail.acme.com", ["acme.com"], "known_domain"),
        ("a@acme.com", ["https://www.acme.com/about"], "known_domain"),
        ("a@acme.com", ["ACME.COM"], "known_domain"),
        ("a@notacme.com", ["acme.com"], "unconfirmed"),
        ("a@acme.com.evil.io", ["acme.com"], "unconfirmed"),
        ("a@acme.com", ["mail.acme.com"], "unconfirmed"),
        ("a@acme.com", ["Acme Corp"], "unconfirmed"),
        ("a@acme.com", [""], "unconfirmed"),
        ("a@acme.com", [], "unconfirmed"),
        ("a@gmail.com", ["gmail.com"], "consumer_mail"),
        ("a@GMAIL.com", ["gmail.com"], "consumer_mail"),
        ("a@[10.0.0.1]", [], None),
        ("a@10.0.0.1", [], None),
        ("a@169.254.169.254", [], None),
        ("a@[::ffff:127.0.0.1]", [], None),
        ("not-an-email", [], None),
    ],
)
def test_gate_code_rules(email, known, want):
    assert gate(email, known) == want


def test_mailbox_folds_case_and_plus_tags():
    assert mailbox(" Ann.Lee+events@ACME.com ") == "ann.lee@acme.com"
    assert mailbox("+x@acme.com") == "+x@acme.com"


@pytest.mark.parametrize(
    ("host", "want"),
    [("app.sumble.com", "sumble.com"), ("sumble.com", "sumble.com"),
     ("www.example.co.uk", "example.co.uk"), ("localhost", "localhost"),
     ("a.b.example.com", "example.com")],
)  # fmt: skip
def test_site(host, want):
    assert site(host) == want


def test_independent_counts_groups_that_share_no_site():
    assert independent([["https://sumble.com/p/1"], ["https://acme.com/team"]]) == 2
    assert independent([["https://sumble.com/p/1"], ["https://app.sumble.com/x"]]) == 1
    assert independent([["https://sumble.com/p/1"], []]) == 1
    assert independent([["not a url"], ["https://acme.com"]]) == 1
    assert independent([[], []]) == 0


# --- Decision -------------------------------------------------------------------------------


def test_agreed_pair_with_distinct_sites_reaches_the_floor_and_writes():
    r = decide([sumble("ann.lee@acme.com"), claude("Ann.Lee+x@acme.com", 0.84)], V)
    assert r.decision == "agreed" and r.reason == "providers_agree"
    assert r.confidence == AGREE_CONFIDENCE == 0.90
    best = r.candidates[0]
    assert best.providers == ("sumble", "claude") and best.gate == "known_domain"
    assert r.email == best.email and len(r.candidates) == 1
    assert is_writable(r) and not r.error and not r.not_found


def test_agreed_pair_citing_the_same_site_gets_no_floor():
    r = decide(
        [sumble("ann.lee@acme.com"), claude("ann.lee@acme.com", 0.84, ["https://sumble.com/p/1"])],
        V,
    )
    assert r.decision == "agreed" and r.confidence == 0.84 and r.reason == "low_confidence"
    assert not is_writable(r)


def test_agreed_pair_keeps_a_higher_member_confidence():
    r = decide([sumble("ann.lee@acme.com"), claude("ann.lee@acme.com", 0.97)], V)
    assert r.confidence == 0.97 and r.candidates[0].method == "found" and is_writable(r)


def test_agreed_consumer_mail_is_never_writable():
    r = decide([sumble("ann.lee@gmail.com"), claude("ann.lee@gmail.com", 0.99)], V)
    assert r.decision == "agreed" and r.candidates[0].gate == "consumer_mail"
    assert r.reason == "consumer_mail" and r.confidence >= 0.90
    assert not is_writable(r) and not is_writable(r, threshold=0.0)


def test_claude_alone_at_high_confidence_is_single_and_not_writable():
    r = decide([Answer("sumble"), claude("ann.lee@acme.com", 0.99)], V)
    assert r.decision == "single" and r.confidence == 0.99
    # Claude's own company domain never vouches for Claude's address.
    assert r.candidates[0].gate == "unconfirmed" and r.reason == "unconfirmed_domain"
    assert not is_writable(r)


def test_self_vouch_is_impossible():
    # Claude ties acme.com to the company; Sumble found nobody, so nothing vouches.
    assert decide([claude("a@acme.com", 0.9, domain="acme.com")], V).candidates[0].gate == (
        "unconfirmed"
    )
    # Sumble's reveal domain vouches for Claude's address, and Claude's company domain for
    # Sumble's, but never their own.
    r = decide(
        [sumble("ann@acme.com", domain="acme.com"), claude("al@acme.com", 0.9, domain="")], V
    )
    gates = {c.providers: c.gate for c in r.candidates}
    assert gates == {("claude",): "known_domain", ("sumble",): "unconfirmed"}


def test_lone_sumble_reveal_vouched_by_claude_company_domain_is_single():
    r = decide([sumble("ann.lee@acme.com"), Answer("claude", domain="acme.com")], V)
    assert r.decision == "single" and r.reason == "single_provider"
    assert r.candidates[0].gate == "known_domain" and r.confidence == 0.80
    assert not is_writable(r)


def test_conflict_ranks_candidates_and_never_writes():
    r = decide([sumble("ann.lee@acme.com"), claude("alee@acme.com", 0.93)], V)
    assert r.decision == "conflict" and r.reason == "providers_disagree"
    assert [c.email for c in r.candidates] == ["alee@acme.com", "ann.lee@acme.com"]
    assert r.email == "alee@acme.com" and r.confidence == 0.93
    assert not is_writable(r)


def test_none_when_no_candidate_survives():
    r = decide([Answer("sumble"), claude("a@[10.0.0.1]", 0.95)], V)
    assert r.decision == "none" and r.not_found and r.candidates == [] and r.email is None
    assert r.reason == "not_found" and r.provider_version == V and not is_writable(r)


def test_candidates_never_carry_sources():
    r = decide([sumble("ann.lee@acme.com"), claude("ann.lee@acme.com", 0.9)], V)
    assert set(vars(r.candidates[0])) == {"email", "confidence", "providers", "method", "gate"}
    assert "http" not in repr(r)


@pytest.mark.parametrize(
    "result",
    [
        EnrichmentResult(decision="single", email="a@acme.com", confidence=0.99,
                         candidates=[Candidate("a@acme.com", 0.99, ("claude",), "found",
                                               "known_domain")]),
        EnrichmentResult(decision="agreed", email="a@acme.com", confidence=0.89,
                         candidates=[Candidate("a@acme.com", 0.89, ("sumble", "claude"),
                                               "vendor", "known_domain")]),
        EnrichmentResult(decision="agreed", email="a@acme.com", confidence=0.95, error="x",
                         candidates=[Candidate("a@acme.com", 0.95, ("sumble", "claude"),
                                               "vendor", "known_domain")]),
        EnrichmentResult(decision="agreed", email="b@acme.com", confidence=0.95,
                         candidates=[Candidate("a@acme.com", 0.95, ("sumble", "claude"),
                                               "vendor", "known_domain")]),
        EnrichmentResult(decision="agreed", email="a@acme.com", confidence=0.95,
                         candidates=[Candidate("a@acme.com", 0.95, ("claude",), "found",
                                               "known_domain")]),
        EnrichmentResult(decision="agreed", email=None, confidence=0.95),
    ],
)  # fmt: skip
def test_is_writable_refuses_everything_but_a_clean_agreement(result):
    assert not is_writable(result)


def test_is_writable_honors_a_higher_threshold():
    r = decide([sumble("ann.lee@acme.com"), claude("ann.lee@acme.com", 0.84)], V)
    assert is_writable(r, 0.90) and not is_writable(r, 0.95)


# --- Providers end to end over fakes --------------------------------------------------------


def waterfall(sumble_fake: SumbleFake, claude_fake: FakeAnthropic) -> WaterfallProvider:
    clock = FakeClock()
    return WaterfallProvider(
        sumble=SumbleClient(
            "k", "https://api.sumble.test/v9", transport=sumble_fake.transport(), clock=clock,
            sleep=clock.sleep,
        ),
        claude=ClaudeResearcher("claude-opus-5-5", client=claude_fake, clock=clock),
        clock=clock,
    )  # fmt: skip


def test_waterfall_agreement_end_to_end():
    s = SumbleFake(search=hits("Ann Lee", "Acme Corp"), reveal=revealed("ann.lee@acme.com"))
    c = FakeAnthropic(*claude_replies("ann.lee@acme.com", 0.86, "inferred"))
    r = waterfall(s, c).enrich(ANN)
    assert r.decision == "agreed" and r.confidence == 0.90 and is_writable(r)
    assert r.candidates[0].providers == ("sumble", "claude")
    assert r.provider_version.startswith("waterfall-1:") and "claude-opus-5-5" in r.provider_version


def test_waterfall_runs_both_providers_at_once():
    barrier = threading.Barrier(2, timeout=5)
    s = SumbleFake(search=hits("Ann Lee", "Acme"), reveal=revealed("ann.lee@acme.com"))
    handler = s.handler

    def sumble_waits(request):
        if not s.bodies:
            barrier.wait()
        return handler(request)

    s.handler = sumble_waits  # type: ignore[method-assign]
    replies = list(claude_replies("ann.lee@acme.com", 0.9))
    first = replies[0]

    def claude_waits(kwargs):
        barrier.wait()
        return first

    c = FakeAnthropic(claude_waits, replies[1])
    # Each leg blocks until the other has started, so a sequential run would time out.
    assert waterfall(s, c).enrich(ANN).decision == "agreed"


def test_waterfall_sumble_finds_nobody_and_claude_is_single():
    s = SumbleFake(search=hits("Bob Smith", "Acme"))
    c = FakeAnthropic(*claude_replies("ann.lee@acme.com", 0.99, "found"))
    r = waterfall(s, c).enrich(ANN)
    assert r.decision == "single" and r.candidates[0].gate == "unconfirmed"
    assert not is_writable(r)


def test_waterfall_both_find_nobody_is_not_found():
    s = SumbleFake(search=hits("Bob Smith", "Acme"))
    c = FakeAnthropic(*claude_replies("", 0.0, "none"))
    r = waterfall(s, c).enrich(ANN)
    assert r.decision == "none" and r.not_found and r.error is None


def test_waterfall_forbidden_sumble_fails_the_attempt_without_retry():
    s = SumbleFake(steps=[(403, {"detail": "beta"})])
    c = FakeAnthropic(*claude_replies("ann.lee@acme.com", 0.99, "found"))
    r = waterfall(s, c).enrich(ANN)
    assert r.error == "sumble_forbidden" and r.reason == "provider_forbidden"
    assert not r.retryable and r.candidates == [] and r.decision == "none"
    assert not is_writable(r)


def test_waterfall_transient_claude_failure_is_retryable():
    s = SumbleFake(search=hits("Ann Lee", "Acme"), reveal=revealed("ann.lee@acme.com"))
    request = httpx.Request("POST", "https://api.anthropic.test/v1/messages")
    c = FakeAnthropic(anthropic.APIConnectionError(request=request))
    r = waterfall(s, c).enrich(ANN)
    assert r.error == "claude_unavailable" and r.retryable and r.reason == "provider_error"
    assert r.candidates == [] and not is_writable(r)


def test_waterfall_unexpected_failure_is_not_retried():
    s = SumbleFake(search=hits("Ann Lee", "Acme"), reveal=revealed("ann.lee@acme.com"))
    c = FakeAnthropic(ConnectionResetError("private"))
    r = waterfall(s, c).enrich(ANN)
    # A bare OSError is not an SDK error, so it fails closed: retrying it costs money.
    assert r.error == "claude_error" and not r.retryable and "private" not in repr(r)


def test_waterfall_claude_refusal_leaves_sumble_single():
    s = SumbleFake(search=hits("Ann Lee", "Acme"), reveal=revealed("ann.lee@acme.com"))
    c = FakeAnthropic(message(stop_reason="refusal"))
    r = waterfall(s, c).enrich(ANN)
    assert r.decision == "single" and r.candidates[0].providers == ("sumble",)
    assert not is_writable(r)


def test_waterfall_never_waits_past_its_deadline(monkeypatch):
    import time

    from app.core import enrichment_waterfall

    monkeypatch.setattr(enrichment_waterfall, "DEADLINE_GRACE_SECONDS", 0.0)
    release = threading.Event()

    class StuckClaude:
        model_id = "fake"

        def research(self, query, *, deadline):
            release.wait(5)
            return Answer("claude")

    s = SumbleFake(search=hits("Ann Lee", "Acme"), reveal=revealed("ann.lee@acme.com"))
    provider = waterfall(s, FakeAnthropic())
    provider.claude = StuckClaude()  # type: ignore[assignment]
    start = time.monotonic()
    r = provider.enrich(ANN, deadline_seconds=0.2)
    release.set()
    assert time.monotonic() - start < 2
    assert r.error == "enrichment_timeout" and r.retryable and r.candidates == []
    assert not is_writable(r)


HINTED = EnrichmentQuery(
    "Ann", "Lee", "Acme", job_title="CISO", city="Austin", state="TX", country="US",
    linkedin_url="https://www.linkedin.com/in/annlee",
)  # fmt: skip


@pytest.mark.parametrize(
    ("sumble_email", "claude_email", "confidence"),
    [("ann.lee@acme.com", "ann.lee@acme.com", 0.86), (None, "ann.lee@acme.com", 0.99),
     ("ann.lee@acme.com", "alee@acme.com", 0.93), (None, "", 0.0)],
)  # fmt: skip
def test_gate_and_decision_never_read_hints(sumble_email, claude_email, confidence):
    """The fake Claude ignores the prompt and returns the same answer with or without hints, so
    this proves only that the gate and decision code path ignores the hints. Real Claude reads
    them, and its answer and confidence can change."""

    def run(query):
        s = SumbleFake(
            search=hits("Ann Lee", "Acme") if sumble_email else hits("Bob Smith", "Acme"),
            reveal=revealed(sumble_email or ""),
        )
        method = "inferred" if claude_email else "none"
        c = FakeAnthropic(*claude_replies(claude_email, confidence, method))
        return waterfall(s, c).enrich(query)

    plain, hinted = run(ANN), run(HINTED)
    assert hinted == plain


def test_only_query_fields_leave_and_hints_go_only_to_claude():
    # A lead carries more than the query. Only the query's fields may reach a provider.
    lead = {
        "first_name": "Ann", "last_name": "Lee", "company": "Acme", "job_title": "CISO",
        "city": "Austin", "state": "TX", "country": "US",
        "linkedin_url": "https://www.linkedin.com/in/annlee",
        "phone_raw": "+1-555-0100-SENTINEL", "notes": "NOTES-SENTINEL talked about pricing",
        "answers": {"budget": "ANSWER-SENTINEL"}, "email": "EMAIL-SENTINEL@acme.com",
    }  # fmt: skip
    with pytest.raises(TypeError):
        EnrichmentQuery.build("Ann", "Lee", "Acme", phone="x")  # type: ignore[call-arg]
    query = EnrichmentQuery.build(
        lead["first_name"], lead["last_name"], lead["company"],
        **{k: lead[k] for k in ("job_title", "city", "state", "country", "linkedin_url")},
    )  # fmt: skip
    assert query == HINTED
    s = SumbleFake(search=hits("Ann Lee", "Acme"), reveal=revealed("ann.lee@acme.com"))
    c = FakeAnthropic(*claude_replies("ann.lee@acme.com", 0.9))
    waterfall(s, c).enrich(query)
    sumble_out = repr([r.content for r in s.requests]) + repr([str(r.url) for r in s.requests])
    claude_out = repr(c.calls)
    for sentinel in ("SENTINEL", "pricing"):
        assert sentinel not in sumble_out and sentinel not in claude_out
    for hint in ("CISO", "Austin", "linkedin.com/in/annlee", '"TX"', '"US"'):
        assert hint not in sumble_out
    for hint in ("CISO", "Austin", "TX", "linkedin.com/in/annlee"):
        assert hint in claude_out


def sumble_only(fake: SumbleFake) -> SumbleOnlyProvider:
    clock = FakeClock()
    return SumbleOnlyProvider(
        sumble=SumbleClient(
            "k", "https://api.sumble.test/v9", transport=fake.transport(), clock=clock,
            sleep=clock.sleep,
        ),
        clock=clock,
    )  # fmt: skip


def test_sumble_mode_lone_reveal_is_a_review_candidate_at_080():
    fake = SumbleFake(search=hits("Ann Lee", "Acme"), reveal=revealed("ann.lee@acme.com"))
    r = sumble_only(fake).enrich(ANN)
    assert r.decision == "single" and r.reason == "sumble_only" and r.confidence == 0.80
    assert r.candidates == [
        Candidate("ann.lee@acme.com", 0.80, ("sumble",), "vendor", "unconfirmed")
    ]
    assert not is_writable(r) and r.provider_version == "sumble-1:search"


def test_sumble_mode_failures_and_misses():
    r = sumble_only(SumbleFake(steps=[(401, {})])).enrich(ANN)
    assert r.error == "sumble_forbidden" and r.reason == "provider_forbidden" and not r.retryable
    r = sumble_only(SumbleFake(steps=[(503, {})] * 6)).enrich(ANN)
    assert r.error == "sumble_unavailable" and r.retryable and r.reason == "provider_error"
    r = sumble_only(SumbleFake(search=hits("Bob Smith", "Acme"))).enrich(ANN)
    assert r.decision == "none" and r.not_found
    gmail = SumbleFake(search=hits("Ann Lee", "Acme"), reveal=revealed("ann@gmail.com"))
    r = sumble_only(gmail).enrich(ANN)
    assert r.reason == "consumer_mail" and r.candidates[0].gate == "consumer_mail"


# --- Query and stub -------------------------------------------------------------------------


def test_query_requires_all_three_fields():
    assert EnrichmentQuery.build("  Ann ", "Lee", " Acme  Corp ") == EnrichmentQuery(
        "Ann", "Lee", "Acme Corp"
    )
    for args in ((None, "Lee", "Acme"), ("Ann", "", "Acme"), ("Ann", "Lee", "   ")):
        assert EnrichmentQuery.build(*args) is None
    assert set(vars(ANN)) == {
        "first_name", "last_name", "company", "job_title", "city", "state", "country",
        "linkedin_url",
    }  # fmt: skip
    assert ANN.hints() == {}


def test_query_optional_details_are_trimmed_and_blank_is_none():
    q = EnrichmentQuery.build(
        "Ann", "Lee", "Acme", job_title="  VP  Security ", city="", state=None, country="US",
        linkedin_url=" https://www.linkedin.com/in/annlee ",
    )  # fmt: skip
    assert q is not None
    assert (q.job_title, q.city, q.state, q.country) == ("VP Security", None, None, "US")
    assert q.hints() == {
        "job_title": "VP Security",
        "country": "US",
        "linkedin_url": "https://www.linkedin.com/in/annlee",
    }
    # Positional construction of the three required fields is unchanged.
    assert EnrichmentQuery("Ann", "Lee", "Acme").job_title is None


@pytest.mark.parametrize(
    ("company", "decision", "reason", "writable"),
    [
        ("Acme", "agreed", "providers_agree", True),
        ("Acme Review", "single", "unconfirmed_domain", False),
        ("Sumble Labs", "single", "sumble_only", False),
        ("Conflict Co", "conflict", "providers_disagree", False),
        ("Personal Inc", "agreed", "consumer_mail", False),
        ("Nobody Ltd", "none", "not_found", False),
        ("Forbidden Corp", "none", "provider_forbidden", False),
        ("Flaky Corp", "none", "provider_error", False),
    ],
)
def test_stub_outcomes(company, decision, reason, writable):
    r = StubEnrichmentProvider().enrich(EnrichmentQuery("Ann", "Lee", company))
    assert (r.decision, r.reason, is_writable(r)) == (decision, reason, writable)
    assert r.provider_version == "stub-1" and len(r.candidates) <= 3
    for c in r.candidates:
        if company == "Personal Inc":
            assert c.email.endswith("@gmail.com") and c.gate == "consumer_mail"
        else:
            assert c.email.endswith(".example")
    assert r.not_found == (decision == "none" and r.error is None)
    assert r.retryable == (company == "Flaky Corp")


def test_stub_sumble_script_matches_the_sumble_only_provider():
    stub = StubEnrichmentProvider().enrich(EnrichmentQuery("Ann", "Lee", "Sumble Labs"))
    fake = SumbleFake(search=hits("Ann Lee", "Acme"), reveal=revealed("ann.lee@acme.com"))
    real = sumble_only(fake).enrich(ANN)
    shape = lambda r: [(c.confidence, c.providers, c.method, c.gate) for c in r.candidates]  # noqa: E731
    assert shape(stub) == shape(real) == [(0.80, ("sumble",), "vendor", "unconfirmed")]
    assert (stub.decision, stub.reason) == (real.decision, real.reason)


# --- Provider selection at every setting value, and A -> B -> A -----------------------------


@pytest.fixture
def configure(monkeypatch):
    def set_(**values):
        for k, v in values.items():
            monkeypatch.setattr(enrichment.settings, k, v)

    return set_


def test_provider_selection_at_every_value(configure):
    configure(enrichment_provider="disabled", sumble_api_key="", anthropic_api_key="")
    assert get_enrichment_provider() is None
    configure(enrichment_provider="stub")
    assert isinstance(get_enrichment_provider(), StubEnrichmentProvider)
    configure(enrichment_provider="waterfall")
    assert get_enrichment_provider() is None  # no keys: the job skips, nothing is sent
    configure(sumble_api_key="k")
    assert get_enrichment_provider() is None  # still no Anthropic key
    configure(anthropic_api_key="a")
    assert isinstance(get_enrichment_provider(), WaterfallProvider)
    configure(enrichment_provider="sumble", anthropic_api_key="")
    assert isinstance(get_enrichment_provider(), SumbleOnlyProvider)
    configure(sumble_api_key="  ")
    assert get_enrichment_provider() is None


def test_provider_selection_a_b_a(configure):
    configure(enrichment_provider="stub", sumble_api_key="k", anthropic_api_key="a")
    assert isinstance(get_enrichment_provider(), StubEnrichmentProvider)
    configure(enrichment_provider="waterfall")
    assert isinstance(get_enrichment_provider(), WaterfallProvider)
    configure(enrichment_provider="stub")
    assert isinstance(get_enrichment_provider(), StubEnrichmentProvider)


def test_shipped_default_is_disabled():
    assert Settings(_env_file=None).enrichment_provider == "disabled"


# --- Hosted boot guard ----------------------------------------------------------------------


@pytest.mark.parametrize("provider", ["stub", "waterfall", "sumble"])
def test_hosted_refuses_every_enrichment_provider(provider, monkeypatch):
    monkeypatch.delenv("RENDER", raising=False)
    for env in ("production", "staging"):
        s = Settings(environment=env, enrichment_provider=provider, _env_file=None)
        assert any("ENRICHMENT_PROVIDER" in p for p in integration_violations(s))
        with pytest.raises(RuntimeError, match="ENRICHMENT_PROVIDER"):
            check_worker_runtime(s)
    monkeypatch.setenv("RENDER", "true")
    s = Settings(environment="development", enrichment_provider=provider, _env_file=None)
    assert any("ENRICHMENT_PROVIDER" in p for p in integration_violations(s))


@pytest.mark.parametrize("provider", ["disabled", "stub", "waterfall", "sumble"])
def test_local_allows_every_enrichment_provider(provider, monkeypatch):
    monkeypatch.delenv("RENDER", raising=False)
    # A set provider also needs a daily cap (spec ENR-2); that check is not this one.
    s = Settings(
        environment="development", enrichment_provider=provider, sumble_api_key="k",
        anthropic_api_key="a", enrichment_daily_cap=10, _env_file=None,
    )  # fmt: skip
    assert not [p for p in integration_violations(s) if "ENRICHMENT" in p]


@pytest.mark.parametrize(
    ("provider", "keys", "message"),
    [
        ("waterfall", {}, "ENRICHMENT_PROVIDER=waterfall needs SUMBLE_API_KEY, ANTHROPIC_API_KEY"),
        ("waterfall", {"sumble_api_key": "k"},
         "ENRICHMENT_PROVIDER=waterfall needs ANTHROPIC_API_KEY"),
        ("waterfall", {"anthropic_api_key": "a", "sumble_api_key": "  "},
         "ENRICHMENT_PROVIDER=waterfall needs SUMBLE_API_KEY"),
        ("sumble", {}, "ENRICHMENT_PROVIDER=sumble needs SUMBLE_API_KEY"),
        ("sumble", {"anthropic_api_key": "a"}, "ENRICHMENT_PROVIDER=sumble needs SUMBLE_API_KEY"),
    ],
)  # fmt: skip
@pytest.mark.parametrize("environment", ["development", "test", "production"])
def test_real_provider_without_its_keys_refuses_boot(provider, keys, message, environment,
                                                     monkeypatch):  # fmt: skip
    from app.core.guardrails import check_production_runtime

    monkeypatch.delenv("RENDER", raising=False)
    s = Settings(environment=environment, enrichment_provider=provider, **keys, _env_file=None)
    assert message in integration_violations(s)
    with pytest.raises(RuntimeError, match=re.escape(message)):
        check_worker_runtime(s)
    with pytest.raises(RuntimeError, match=re.escape(message)):
        check_production_runtime(s)


@pytest.mark.parametrize(
    ("provider", "keys"),
    [("waterfall", {"sumble_api_key": "k", "anthropic_api_key": "a"}),
     ("sumble", {"sumble_api_key": "k"}), ("stub", {}), ("disabled", {})],
)  # fmt: skip
def test_provider_with_its_keys_passes_the_key_check(provider, keys, monkeypatch):
    monkeypatch.delenv("RENDER", raising=False)
    # A set provider also needs a daily cap (spec ENR-2); that check is not this one.
    s = Settings(
        environment="development",
        enrichment_provider=provider,
        enrichment_daily_cap=10,
        **keys,
        _env_file=None,
    )
    assert not [p for p in integration_violations(s) if "needs" in p]
    check_worker_runtime(s)


def test_hosted_allows_disabled(monkeypatch):
    monkeypatch.setenv("RENDER", "true")
    s = Settings(environment="production", enrichment_provider="disabled", _env_file=None)
    assert not [p for p in integration_violations(s) if "ENRICHMENT" in p]


# --- Live check (never run here: only its refusal without keys) -----------------------------


@pytest.mark.parametrize("present", [(), ("SUMBLE_API_KEY",), ("ANTHROPIC_API_KEY",)])
def test_live_check_exits_nonzero_without_both_keys(present):
    env = {k: v for k, v in os.environ.items() if k not in ("SUMBLE_API_KEY", "ANTHROPIC_API_KEY")}
    env.update({k: "set" for k in present})
    script = Path(__file__).resolve().parents[1] / "eval" / "enrichment_live.py"
    done = subprocess.run(
        [sys.executable, str(script)], env=env, capture_output=True, text=True, timeout=60
    )
    assert done.returncode == 1 and "missing:" in done.stderr
    assert "PASS" not in done.stdout


# --- Agreement floor, failure combinations, and reuse ----------------------------------------


def test_agreement_floor_ignores_how_unsure_claude_was():
    # Regression pin of the U4 rule as written: two answers that cite independent sites reach
    # 0.90 whatever Claude's own confidence, so a 0.30 guess that matches Sumble is written.
    r = decide(
        [sumble("ann.lee@acme.com"), claude("ann.lee@acme.com", 0.30, ["https://linkedin.com/x"])],
        V,
    )
    assert r.decision == "agreed" and r.confidence == AGREE_CONFIDENCE and is_writable(r)
    # Without a second site the pair keeps its own best confidence and is not written.
    r = decide([sumble("ann.lee@acme.com"), claude("ann.lee@acme.com", 0.30, [])], V)
    assert r.confidence == 0.80 and r.reason == "low_confidence" and not is_writable(r)


def test_consumer_reveal_against_a_work_address_is_a_conflict_that_never_writes():
    r = decide([sumble("ann.lee@gmail.com"), claude("ann.lee@acme.com", 0.95)], V)
    assert r.decision == "conflict" and not is_writable(r)
    assert [(c.email, c.gate) for c in r.candidates] == [
        ("ann.lee@acme.com", "unconfirmed"),  # gmail vouches for nothing
        ("ann.lee@gmail.com", "consumer_mail"),
    ]


def test_candidates_are_capped_and_ranked_by_strength():
    answers = [Answer(f"p{i}", f"a{i}@acme.com", c, "found", "", ["https://x.test"])
               for i, c in enumerate((0.5, 0.9, 0.7, 0.6))]  # fmt: skip
    r = decide(answers, V)
    assert [c.email for c in r.candidates] == ["a1@acme.com", "a2@acme.com", "a3@acme.com"]
    assert r.decision == "conflict" and not is_writable(r)


def test_waterfall_both_legs_fail_forbidden_wins_and_nothing_retries():
    request = httpx.Request("POST", "https://api.anthropic.test/v1/messages")
    s = SumbleFake(steps=[(403, {})])
    c = FakeAnthropic(anthropic.APIConnectionError(request=request))
    r = waterfall(s, c).enrich(ANN)
    assert r.error == "sumble_forbidden+claude_unavailable"
    assert r.reason == "provider_forbidden" and not r.retryable and r.candidates == []


def test_waterfall_a_lone_survivor_is_never_kept_when_the_other_leg_fails():
    s = SumbleFake(steps=[(503, {})] * 6)
    c = FakeAnthropic(*claude_replies("ann.lee@acme.com", 0.99, "found"))
    r = waterfall(s, c).enrich(ANN)
    assert r.error == "sumble_unavailable" and r.retryable and r.reason == "provider_error"
    assert r.candidates == [] and r.email is None and not is_writable(r)


def test_waterfall_provider_is_reusable_and_deterministic():
    s = SumbleFake(search=hits("Ann Lee", "Acme"), reveal=revealed("ann.lee@acme.com"))
    c = FakeAnthropic(*claude_replies("ann.lee@acme.com", 0.86), *claude_replies(
        "ann.lee@acme.com", 0.86))  # fmt: skip
    provider = waterfall(s, c)
    first, second = provider.enrich(ANN), provider.enrich(ANN)
    assert first == second and is_writable(first)
    assert s.reveals == 2 and len(c.calls) == 4


@pytest.mark.parametrize("provider", ["stub", "waterfall", "sumble"])
def test_hosted_api_boot_refuses_every_enrichment_provider(provider, monkeypatch):
    from app.core.guardrails import check_production_runtime

    monkeypatch.delenv("RENDER", raising=False)
    with pytest.raises(RuntimeError, match=f"ENRICHMENT_PROVIDER={provider}"):
        check_production_runtime(
            Settings(environment="production", enrichment_provider=provider, _env_file=None)
        )
    # Locally the API boots with any provider that has its keys.
    check_production_runtime(
        Settings(
            environment="development", enrichment_provider=provider, sumble_api_key="k",
            anthropic_api_key="a", enrichment_daily_cap=10, _env_file=None,
        )
    )  # fmt: skip


def test_waterfall_unexpected_leg_failure_fails_closed():
    class BrokenClaude:
        model_id = "fake"

        def research(self, query, *, deadline):
            raise KeyError("PRIVATE payload detail")

    s = SumbleFake(search=hits("Ann Lee", "Acme"), reveal=revealed("ann.lee@acme.com"))
    provider = waterfall(s, FakeAnthropic())
    provider.claude = BrokenClaude()  # type: ignore[assignment]
    r = provider.enrich(ANN)
    assert r.error == "provider_error" and not r.retryable and r.candidates == []
    assert "PRIVATE" not in repr(r)


def test_unknown_provider_value_that_skipped_validation_raises(configure):
    configure(enrichment_provider="zoominfo", sumble_api_key="k")
    with pytest.raises(ValueError, match="zoominfo"):
        get_enrichment_provider()


@pytest.mark.parametrize(
    ("value", "want"),
    [("no-at-sign", "no-at-sign"), ("A@B.com", "a@b.com"), ("a+b+c@x.io", "a@x.io")],
)
def test_mailbox_edges(value, want):
    assert mailbox(value) == want


def test_unparseable_source_urls_cite_nothing():
    assert independent([["https://[bad"], ["http://[::1"]]) == 0


def _live_module():
    import importlib.util

    script = Path(__file__).resolve().parents[1] / "eval" / "enrichment_live.py"
    spec = importlib.util.spec_from_file_location("enrichment_live_under_test", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


@pytest.mark.parametrize("empty_leg", ["sumble", "claude"])
def test_live_check_fails_when_a_leg_finds_no_address(empty_leg, monkeypatch, capsys):
    live = _live_module()
    monkeypatch.setenv("SUMBLE_API_KEY", "k")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "a")
    # The researcher below gets a fake client; this stops the real one from being built.
    monkeypatch.setattr(anthropic, "Anthropic", lambda **kwargs: object())
    if empty_leg == "sumble":
        sumble_fake = SumbleFake(search=hits("Bob Smith", "Snyk"))
        claude_fake = FakeAnthropic(*claude_replies("randall@snyk.io", 0.9))
    else:
        sumble_fake = SumbleFake(
            search=hits("Randall Degges", "Snyk"), reveal=revealed("r@snyk.io")
        )
        claude_fake = FakeAnthropic(message(stop_reason="refusal"))
    monkeypatch.setattr(
        live,
        "SumbleClient",
        lambda key, url: SumbleClient(key, url, transport=sumble_fake.transport()),
    )
    monkeypatch.setattr(
        live, "ClaudeResearcher", lambda model, client: ClaudeResearcher(model, client=claude_fake)
    )
    assert live.main() == 1
    out = capsys.readouterr().out
    assert f"{empty_leg}: FAILED no address for the owner's badge" in out
    assert "PASS" not in out
