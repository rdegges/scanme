"""Server-side email enrichment for leads captured without an email (lead pipeline spec ENR-1).

The `EnrichmentProvider` is swappable like the extraction provider: tests and local
development run the deterministic stub; real lookups run Sumble people search and Claude web
research side by side (`waterfall`), or Sumble alone (`sumble`), in local, non-production
deployments only (a process with ENVIRONMENT=production or staging, or RENDER set, refuses it).
A provider is pure: it takes an `EnrichmentQuery` and returns an `EnrichmentResult`; it never
touches the database. The enrichment job owns persistence, the quota, and the write-back.

Only the query's fields leave the deployment: the badge name and company always, and the
optional badge details (job title, city, state, country, LinkedIn URL) as hints for Claude's
research. Phone, email, notes, answers, and other rep-entered context never leave. A result
never carries source URLs or provider payloads: the decision runs on them in memory and keeps
only the ranked candidates.

`is_writable` is the one rule for writing an email to a lead: both providers independently
returned the same mailbox, at or above the threshold, on an address that is not consumer
mail. Every other outcome is a review candidate or not found.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Literal, Protocol, runtime_checkable

from app.config import settings

Decision = Literal["agreed", "single", "conflict", "none"]
Method = Literal["vendor", "found", "inferred"]
Gate = Literal["known_domain", "consumer_mail", "unconfirmed"]

# Two providers that return the same mailbox from sources that do not cite each other are
# the strongest signal short of a published address; this is the floor such a pair gets.
AGREE_CONFIDENCE = 0.90
# A lone Sumble reveal in `sumble` mode: a vendor record for a matched person, but no second
# source, so it is always a review candidate and never written.
SUMBLE_ONLY_CONFIDENCE = 0.80
MAX_CANDIDATES = 3
# One attempt's wall-clock budget. The job's attempt deadline is longer, so a provider that
# honors this returns before the job gives the attempt up.
DEFAULT_DEADLINE_SECONDS = 200.0

# Reason codes. A short machine code, so the portal and the app own the copy.
REASON_AGREED = "providers_agree"
REASON_LOW_CONFIDENCE = "low_confidence"
REASON_SINGLE = "single_provider"
REASON_UNCONFIRMED = "unconfirmed_domain"
REASON_CONSUMER_MAIL = "consumer_mail"
REASON_CONFLICT = "providers_disagree"
REASON_SUMBLE_ONLY = "sumble_only"
REASON_NOT_FOUND = "not_found"
REASON_FORBIDDEN = "provider_forbidden"
REASON_ERROR = "provider_error"


@dataclass(frozen=True)
class EnrichmentQuery:
    """Everything a provider may send out of the deployment. The name and company are
    required. The optional details are disambiguation hints only: the gate and decision code
    never read them; they only shape Claude's research prompt, so they can change Claude's
    answer and its confidence."""

    first_name: str
    last_name: str
    company: str
    job_title: str | None = None
    city: str | None = None
    state: str | None = None
    country: str | None = None
    linkedin_url: str | None = None

    @classmethod
    def build(
        cls,
        first_name: str | None,
        last_name: str | None,
        company: str | None,
        *,
        job_title: str | None = None,
        city: str | None = None,
        state: str | None = None,
        country: str | None = None,
        linkedin_url: str | None = None,
    ) -> EnrichmentQuery | None:
        """The query for a lead, or None when a required field is missing (the job is then
        skipped with reason insufficient_input). Blank optional details become None."""
        parts = [" ".join((v or "").split()) for v in (first_name, last_name, company)]
        if not all(parts):
            return None
        hints = {
            k: " ".join((v or "").split()) or None
            for k, v in (
                ("job_title", job_title),
                ("city", city),
                ("state", state),
                ("country", country),
                ("linkedin_url", linkedin_url),
            )
        }
        return cls(*parts, **hints)

    def hints(self) -> dict[str, str]:
        """The optional details that are present, in a fixed order."""
        return {
            k: v
            for k in ("job_title", "city", "state", "country", "linkedin_url")
            if (v := getattr(self, k))
        }


@dataclass(frozen=True)
class Candidate:
    """One mailbox a provider (or both) returned. `providers` names who returned it; `gate`
    is the code-only domain check. Invalid addresses are dropped before a Candidate exists."""

    email: str
    confidence: float
    providers: tuple[str, ...]
    method: Method
    gate: Gate


@dataclass
class EnrichmentResult:
    """A provider's answer. `email` and `confidence` are the best candidate's, for display;
    they are not a write instruction (use `is_writable`). `decision` is "none" exactly when
    there is no candidate; `not_found` marks a clean "nobody found" as opposed to `error`.
    A transient failure sets `retryable` so the job tries again."""

    decision: Decision = "none"
    email: str | None = None
    confidence: float = 0.0
    candidates: list[Candidate] = field(default_factory=list)
    reason: str = REASON_NOT_FOUND
    provider_version: str = ""
    not_found: bool = False
    error: str | None = None
    retryable: bool = False


def is_writable(result: EnrichmentResult, threshold: float = AGREE_CONFIDENCE) -> bool:
    """Write iff both providers agreed on the mailbox, at or above the threshold, and the
    address is not consumer mail. A single, conflicting, or failed result never writes."""
    if result.error or result.decision != "agreed" or not result.candidates:
        return False
    best = result.candidates[0]
    return (
        result.email == best.email
        and len(best.providers) >= 2
        and best.confidence >= threshold
        and result.confidence >= threshold
        and best.gate != "consumer_mail"
    )


@runtime_checkable
class EnrichmentProvider(Protocol):
    name: str
    version: str

    def enrich(
        self, query: EnrichmentQuery, *, deadline_seconds: float = DEFAULT_DEADLINE_SECONDS
    ) -> EnrichmentResult:
        """Look up a work email. Blocking — call from a thread in async code. Never raises
        for a provider failure: it returns a result with `error` set."""
        ...


def _slug(company: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", company.lower()) or "company"


def _local(query: EnrichmentQuery) -> str:
    first = re.sub(r"[^a-z0-9]+", "", query.first_name.lower()) or "x"
    last = re.sub(r"[^a-z0-9]+", "", query.last_name.lower()) or "x"
    return f"{first}.{last}"


class StubEnrichmentProvider:
    """Deterministic provider for tests, local development, and the demo; it sends nothing.
    The outcome is scripted by a word in the company name. Every address except the
    "personal" script's is on `<company>.example`; the "personal" script's gmail address is a
    consumer-mail candidate and is never written:

        (anything else) agreed, both providers, 0.93 -> writable
        "review"        single, Claude only, unconfirmed domain, 0.86 -> review
        "sumble"        single, Sumble only at 0.80 (the `sumble` mode shape) -> review
        "conflict"      conflict, two different mailboxes -> review
        "personal"      agreed on a consumer-mail address -> never written
        "nobody"        none, not found
        "forbidden"     provider error, not retryable
        "flaky"         provider error, retryable
    """

    name = "stub"
    version = "stub-1"

    def enrich(
        self, query: EnrichmentQuery, *, deadline_seconds: float = DEFAULT_DEADLINE_SECONDS
    ) -> EnrichmentResult:
        company = query.company.lower()
        local = _local(query)
        domain = f"{_slug(query.company)}.example"
        email = f"{local}@{domain}"

        def result(decision: Decision, reason: str, *cands: Candidate) -> EnrichmentResult:
            best = cands[0] if cands else None
            return EnrichmentResult(
                decision=decision,
                email=best.email if best else None,
                confidence=best.confidence if best else 0.0,
                candidates=list(cands),
                reason=reason,
                provider_version=self.version,
                not_found=not cands,
            )

        if "forbidden" in company:
            return EnrichmentResult(
                reason=REASON_FORBIDDEN, provider_version=self.version, error="provider_forbidden"
            )
        if "flaky" in company:
            return EnrichmentResult(
                reason=REASON_ERROR,
                provider_version=self.version,
                error="provider_unavailable",
                retryable=True,
            )
        if "nobody" in company:
            return result("none", REASON_NOT_FOUND)
        if "conflict" in company:
            return result(
                "conflict",
                REASON_CONFLICT,
                Candidate(email, 0.84, ("claude",), "found", "known_domain"),
                Candidate(
                    f"{local.replace('.', '')}@{domain}",
                    0.80,
                    ("sumble",),
                    "vendor",
                    "known_domain",
                ),
            )
        if "personal" in company:
            gmail = f"{local}@gmail.com"
            return result(
                "agreed",
                REASON_CONSUMER_MAIL,
                Candidate(gmail, 0.93, ("sumble", "claude"), "vendor", "consumer_mail"),
            )
        if "sumble" in company:
            return result(
                "single",
                REASON_SUMBLE_ONLY,
                Candidate(email, SUMBLE_ONLY_CONFIDENCE, ("sumble",), "vendor", "unconfirmed"),
            )
        if "review" in company:
            return result(
                "single",
                REASON_UNCONFIRMED,
                Candidate(email, 0.86, ("claude",), "inferred", "unconfirmed"),
            )
        return result(
            "agreed",
            REASON_AGREED,
            Candidate(email, 0.93, ("sumble", "claude"), "vendor", "known_domain"),
        )


def get_enrichment_provider() -> EnrichmentProvider | None:
    """Resolve the configured provider. Returns None when enrichment is disabled. A real
    provider without its keys (`waterfall` needs SUMBLE_API_KEY and ANTHROPIC_API_KEY, `sumble`
    needs SUMBLE_API_KEY) refuses boot in the API and the worker (`integration_violations`);
    should a process skip that check, this still returns None and the job skips the lead."""
    choice = settings.enrichment_provider
    if choice == "disabled":
        return None
    if choice == "stub":
        return StubEnrichmentProvider()
    if not settings.sumble_api_key.strip():
        return None
    # Lazy: keep httpx clients and the Anthropic SDK off the import path for stub/disabled.
    from app.core.enrichment_waterfall import SumbleOnlyProvider, WaterfallProvider

    if choice == "sumble":
        return SumbleOnlyProvider()
    if choice == "waterfall":
        if not settings.anthropic_api_key.strip():
            return None
        return WaterfallProvider()
    raise ValueError(f"unknown enrichment_provider: {settings.enrichment_provider!r}")
