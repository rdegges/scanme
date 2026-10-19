"""Live enrichment check (spec ENR-1). Run by hand: `make enrichment-live`. Never run by CI.

It sends one query, a test badge (a first name, a last name, and a company), to Sumble people
search and to Claude web research at the same time, the way the waterfall provider does, then
runs the code-only gate and the decision on the two answers. Use your own name and employer, or
those of a person who agreed to the lookup. Never use an attendee's data. The script reads no
other input, so no lead can be sent by mistake. It costs Sumble credits and Claude tokens.

What exit 0 proves: on the date run, both keys work and both legs returned a parsed address
for the test badge within the deadline. It does not prove accuracy: the one query proves
nothing about how often either provider finds the right address. It calls the legs and
decide() directly, so it does not exercise get_enrichment_provider, the settings wiring, or
WaterfallProvider's outer deadline and failure mapping.

Inputs come from the process environment: ENRICHMENT_LIVE_FIRST_NAME,
ENRICHMENT_LIVE_LAST_NAME, ENRICHMENT_LIVE_COMPANY, SUMBLE_API_KEY, and ANTHROPIC_API_KEY
(required), SUMBLE_BASE_URL and ENRICHMENT_MODEL_ID (optional). A missing input exits 1; so does
a provider error on either leg, or a leg with no address (a Sumble 400/404/422, a Claude
refusal). The output shows the decision, each leg's outcome, and the candidates.
"""

import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

# Make `app` importable however this script is invoked (server/ on the path).
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.enrichment import DEFAULT_DEADLINE_SECONDS, EnrichmentQuery, is_writable
from app.core.enrichment_waterfall import (
    CLAUDE_TIMEOUT_SECONDS,
    ClaudeError,
    ClaudeResearcher,
    _sumble_answer,
    decide,
)
from app.core.sumble import SumbleClient, SumbleError

QUERY_ENV = (
    "ENRICHMENT_LIVE_FIRST_NAME",
    "ENRICHMENT_LIVE_LAST_NAME",
    "ENRICHMENT_LIVE_COMPANY",
)
DEFAULT_BASE_URL = "https://api.sumble.com/v9"
DEFAULT_MODEL = "claude-opus-5-5"


def main() -> int:
    required = (*QUERY_ENV, "SUMBLE_API_KEY", "ANTHROPIC_API_KEY")
    missing = [k for k in required if not os.environ.get(k, "").strip()]
    if missing:
        print("missing: " + ", ".join(missing), file=sys.stderr)
        return 1
    base_url = os.environ.get("SUMBLE_BASE_URL", "").strip() or DEFAULT_BASE_URL
    if not base_url.startswith("https://"):
        print("SUMBLE_BASE_URL must be an https:// URL", file=sys.stderr)
        return 1
    model = os.environ.get("ENRICHMENT_MODEL_ID", "").strip() or DEFAULT_MODEL
    query = EnrichmentQuery(*(os.environ[k].strip() for k in QUERY_ENV))

    import anthropic

    sumble = SumbleClient(os.environ["SUMBLE_API_KEY"], base_url)
    claude = ClaudeResearcher(
        model,
        client=anthropic.Anthropic(
            api_key=os.environ["ANTHROPIC_API_KEY"], timeout=CLAUDE_TIMEOUT_SECONDS, max_retries=0
        ),
    )
    print(f"query: {query.first_name} {query.last_name} / {query.company}; model {model}")
    start = time.monotonic()
    deadline = start + DEFAULT_DEADLINE_SECONDS

    def timed(fn, *args, **kwargs):
        t = time.monotonic()
        try:
            return fn(*args, **kwargs), None, time.monotonic() - t
        except (SumbleError, ClaudeError) as exc:
            return None, f"{exc.code} (retryable={exc.retryable})", time.monotonic() - t

    with ThreadPoolExecutor(max_workers=2) as pool:
        legs = {
            "sumble": pool.submit(timed, _sumble_answer, sumble, query, deadline),
            "claude": pool.submit(timed, claude.research, query, deadline=deadline),
        }
        outcomes = {name: leg.result() for name, leg in legs.items()}

    failed = False
    answers = []
    for name, (answer, error, seconds) in outcomes.items():
        if error:
            failed = True
            print(f"{name}: FAILED {error} after {seconds:.1f}s")
            continue
        if not answer.email:
            failed = True
            print(f"{name}: FAILED no address for the test badge")
            continue
        answers.append(answer)
        print(
            f"{name}: {answer.email} (confidence {answer.confidence:.2f}, method {answer.method}, "
            f"company domain {answer.domain or '-'}, {len(answer.sources)} sources) "
            f"in {seconds:.1f}s"
        )
    if failed:
        print("FAIL: a provider leg failed")
        return 1

    result = decide(answers, "live-check")
    print(
        f"decision: {result.decision} ({result.reason}); best {result.email or '-'} at "
        f"{result.confidence:.2f}; writable: {is_writable(result)}"
    )
    for c in result.candidates:
        print(f"  candidate {c.email} {c.confidence:.2f} {'+'.join(c.providers)} {c.gate}")
    print(f"PASS: both legs answered and parsed in {time.monotonic() - start:.1f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
