"""Claude web research (spec ENR-1): the request shape, the neutral v3 prompts, the turn loop
(pause_turn cap, one nudge, refusal), and the error map. Claude is a fake client; the real SDK
client is replaced by one that fails (see enrichment_fakes)."""

import anthropic
import httpx
import pytest

from app.core.enrichment import EnrichmentQuery
from app.core.enrichment_waterfall import (
    COMPANY_TOOL,
    MAX_PAUSE_RESUMES,
    PERSON_TOOL,
    SYSTEM_PROMPT,
    ClaudeError,
    ClaudeResearcher,
    apply_pattern,
    company_prompt,
    person_prompt,
    unit_confidence,
)
from tests.enrichment_fakes import (
    COMPANY,
    FakeAnthropic,
    FakeClock,
    claude_replies,
    message,
    person,
    refuse_network,
    text,
    tool_use,
)

pytestmark = pytest.mark.usefixtures("refuse_network")
__all__ = ["refuse_network"]

ANN = EnrichmentQuery("Ann", "Lee", "Acme")
MODEL = "claude-opus-5-5"


def research(fake: FakeAnthropic, clock: FakeClock | None = None, budget: float = 200.0):
    clock = clock or FakeClock()
    return ClaudeResearcher(MODEL, client=fake, clock=clock).research(
        ANN, deadline=clock() + budget
    )


def test_two_stage_research_returns_the_person_answer():
    fake = FakeAnthropic(*claude_replies("Ann.Lee@acme.com", 0.93, "found"))
    ans = research(fake)
    assert (ans.provider, ans.email, ans.confidence, ans.method) == (
        "claude",
        "ann.lee@acme.com",
        0.93,
        "found",
    )
    assert ans.domain == "acme.com"
    # Person sources first, then the company research's.
    assert ans.sources == ["https://example.org/ann-lee", "https://acme.com/press"]


def test_request_shape():
    fake = FakeAnthropic(*claude_replies("ann.lee@acme.com", 0.9))
    research(fake)
    company, person_call = fake.calls
    for call, tool, searches in ((company, COMPANY_TOOL, 5), (person_call, PERSON_TOOL, 6)):
        assert call["model"] == MODEL
        assert call["output_config"] == {"effort": "medium"}
        assert call["system"][0]["text"] == SYSTEM_PROMPT
        assert call["system"][0]["cache_control"] == {"type": "ephemeral"}
        web, recorder = call["tools"]
        assert web == {"type": "web_search_20260209", "name": "web_search", "max_uses": searches}
        assert recorder == tool and recorder["strict"] is True
        assert recorder["input_schema"]["additionalProperties"] is False
        assert recorder["input_schema"]["required"] == sorted(tool["input_schema"]["properties"])
        assert "tool_choice" not in call
        assert 0 < call["timeout"] <= 120
    assert company["messages"] == [{"role": "user", "content": company_prompt("Acme")}]
    # The person stage sees the company research and the pattern-derived candidate.
    prompt = person_call["messages"][0]["content"]
    assert 'first="Ann" last="Lee" company="Acme"' in prompt
    assert 'domain="acme.com" pattern="first.last" pattern_confidence=0.90' in prompt
    assert "pattern-derived candidate: ann.lee@acme.com" in prompt


def test_only_the_query_fields_leave_the_deployment():
    fake = FakeAnthropic(*claude_replies("ann.lee@acme.com", 0.9))
    research(fake)
    sent = repr(fake.calls)
    for word in ("Ann", "Lee", "Acme"):
        assert word in sent


def test_prompts_carry_no_event_or_vendor_branding():
    everything = SYSTEM_PROMPT + company_prompt("Acme") + person_prompt(ANN, _co(), "")
    for word in ("Black Hat", "Snyk", "Marketo"):
        assert word not in everything
    # The calibrated v3 failure-mode checks are present.
    assert "keep the address below 0.90" in SYSTEM_PROMPT
    assert "pick the most likely company for a conference attendee" in company_prompt("Acme")


def _co():
    from app.core.enrichment_waterfall import Company

    return Company(domain="acme.com", pattern="first.last", pattern_confidence=0.9)


def test_company_text_is_quoted_like_the_benchmark():
    assert 'badge: "O\'Reilly \\"Media\\" \\\\ x"' in company_prompt('O\'Reilly "Media" \\ x')


@pytest.mark.parametrize("method", ["none", "badge", None])
def test_method_other_than_found_or_inferred_is_no_email(method):
    data = person("ann.lee@acme.com", 0.95)
    data["method"] = method
    fake = FakeAnthropic(
        message(tool_use("record_company", COMPANY)), message(tool_use("record_person", data))
    )
    ans = research(fake)
    assert ans.email is None and ans.method == "none" and ans.domain == "acme.com"


@pytest.mark.parametrize("email", ["", "ann.lee", "ann.lee@[10.0.0.1]", "<a@acme.com>"])
def test_invalid_email_is_no_email(email):
    fake = FakeAnthropic(*claude_replies(email, 0.95))
    assert research(fake).email is None


def test_tool_markup_in_company_fields_is_dropped():
    co = dict(COMPANY, domain="acme.com</parameter>", pattern="<b>first.last</b>")
    fake = FakeAnthropic(
        message(tool_use("record_company", co)),
        message(tool_use("record_person", person("ann.lee@acme.com", 0.9))),
    )
    ans = research(fake)
    assert ans.domain == ""
    prompt = fake.calls[1]["messages"][0]["content"]
    assert 'domain="" pattern=""' in prompt and "pattern-derived" not in prompt


@pytest.mark.parametrize(
    ("raw", "want"),
    [(0.42, 0.42), (1, 1.0), (0, 0.0), (95, 0.95), (95.5, 0.0), (150, 0.0), (-0.1, 0.0),
     ("0.9", 0.0), (None, 0.0), (True, 0.0)],
)  # fmt: skip
def test_unit_confidence(raw, want):
    assert unit_confidence(raw) == want


@pytest.mark.parametrize(
    ("pattern", "first", "last", "want"),
    [
        ("first.last", "Ann", "Lee", "ann.lee@acme.com"),
        ("flast", "Ann", "Lee", "alee@acme.com"),
        ("{first}.{last}", "Ann", "Lee", "ann.lee@acme.com"),
        ("firstname_lastname", "Ann", "Lee", "ann_lee@acme.com"),
        ("first_initiallast", "Ann", "Lee", "alee@acme.com"),
        ("first.last@acme.com", "Ann", "Lee", "ann.lee@acme.com"),
        ("first.last", "Łukasz", "Nowak", "lukasz.nowak@acme.com"),
        ("first.last", "Seán", "O'Brien", "sean.obrien@acme.com"),
        ("first.last", "Ann", "Smith-Jones", "ann.smith-jones@acme.com"),
        ("first", "", "Lee", ""),
        ("first?last", "Ann", "Lee", ""),
        ("..", "Ann", "Lee", ""),
    ],
)
def test_apply_pattern(pattern, first, last, want):
    assert apply_pattern(pattern, first, last, "acme.com") == want


# --- Turn loop ------------------------------------------------------------------------------


def test_pause_turn_is_resumed_with_a_shrinking_search_budget():
    paused = message(text("searching"), stop_reason="pause_turn", searches=3)
    fake = FakeAnthropic(
        paused,
        message(tool_use("record_company", COMPANY)),
        message(tool_use("record_person", person("ann.lee@acme.com", 0.9))),
    )
    assert research(fake).email == "ann.lee@acme.com"
    first, resumed = fake.calls[0], fake.calls[1]
    assert first["tools"][0]["max_uses"] == 5 and resumed["tools"][0]["max_uses"] == 2
    assert resumed["messages"][-1] == {"role": "assistant", "content": paused.content}


def test_pause_turn_resumes_are_capped():
    paused = message(text("searching"), stop_reason="pause_turn", searches=9)
    fake = FakeAnthropic(*[paused] * (MAX_PAUSE_RESUMES + 1))
    with pytest.raises(ClaudeError) as err:
        research(fake)
    assert err.value.code == "claude_too_many_resumes" and not err.value.retryable
    assert len(fake.calls) == MAX_PAUSE_RESUMES + 1
    # The search budget never drops to zero: the history holds search blocks.
    assert all(c["tools"][0]["max_uses"] == 1 for c in fake.calls[1:])


def test_one_nudge_then_give_up():
    ended = message(text("I think it is ann.lee@acme.com"), stop_reason="end_turn")
    fake = FakeAnthropic(
        ended,
        message(tool_use("record_company", COMPANY)),
        message(tool_use("record_person", person("ann.lee@acme.com", 0.9))),
    )
    assert research(fake).email == "ann.lee@acme.com"
    nudge = fake.calls[1]["messages"][-1]
    assert nudge["role"] == "user" and "Call record_company now" in nudge["content"]
    fake = FakeAnthropic(ended, ended)
    with pytest.raises(ClaudeError) as err:
        research(fake)
    assert err.value.code == "claude_no_answer" and len(fake.calls) == 2


@pytest.mark.parametrize("stage", [0, 1])
def test_refusal_is_no_answer_not_an_error(stage):
    replies = list(claude_replies("ann.lee@acme.com", 0.95))
    replies[stage] = message(stop_reason="refusal")
    fake = FakeAnthropic(*replies[: stage + 1])
    ans = research(fake)
    assert ans.email is None and ans.method == "none"


def test_deadline_stops_new_requests():
    clock = FakeClock()

    def slow(kwargs):
        clock.t += 199
        return message(tool_use("record_company", COMPANY))

    fake = FakeAnthropic(slow)
    with pytest.raises(ClaudeError) as err:
        research(fake, clock=clock, budget=200)
    assert err.value.code == "claude_timeout" and err.value.retryable and len(fake.calls) == 1


def test_bad_tool_input_is_an_error():
    fake = FakeAnthropic(message(tool_use("record_company", "not a dict")))  # type: ignore[arg-type]
    with pytest.raises(ClaudeError):
        research(fake)


# --- Error map ------------------------------------------------------------------------------

_REQ = httpx.Request("POST", "https://api.anthropic.test/v1/messages")


def _status(code: int) -> anthropic.APIStatusError:
    return anthropic.APIStatusError(
        "boom with private body", response=httpx.Response(code, request=_REQ), body=None
    )


@pytest.mark.parametrize(
    ("exc", "code", "retryable", "forbidden"),
    [
        (_status(401), "claude_forbidden", False, True),
        (_status(403), "claude_forbidden", False, True),
        (_status(429), "claude_unavailable", True, False),
        (_status(500), "claude_unavailable", True, False),
        (_status(529), "claude_unavailable", True, False),
        (_status(400), "claude_http_400", False, False),
        (anthropic.APITimeoutError(request=_REQ), "claude_timeout", True, False),
        (anthropic.APIConnectionError(request=_REQ), "claude_unavailable", True, False),
        (RuntimeError("private"), "claude_error", False, False),
    ],
)
def test_error_map(exc, code, retryable, forbidden):
    fake = FakeAnthropic(exc)
    with pytest.raises(ClaudeError) as err:
        research(fake)
    assert (err.value.code, err.value.retryable, err.value.forbidden) == (
        code,
        retryable,
        forbidden,
    )
    assert "private" not in str(err.value)


def test_the_real_sdk_client_is_refused():
    with pytest.raises(AssertionError, match="real network"):
        ClaudeResearcher(MODEL).research(ANN, deadline=1e12)


# --- Badge details as hints ------------------------------------------------------------------

HINTED = EnrichmentQuery(
    "Ann", "Lee", "Acme", job_title="CISO", city="Austin", state="TX", country="US",
    linkedin_url="https://www.linkedin.com/in/annlee",
)  # fmt: skip
_HINT_HEADER = (
    "Details from the badge (may be incomplete or misread; use them to pick the right person, "
    "never as proof of an address):"
)


def _person_request(query: EnrichmentQuery) -> str:
    fake = FakeAnthropic(*claude_replies("ann.lee@acme.com", 0.9))
    clock = FakeClock()
    ClaudeResearcher(MODEL, client=fake, clock=clock).research(query, deadline=clock() + 200)
    return fake.calls[1]["messages"][0]["content"]


def test_hints_render_in_the_person_prompt():
    prompt = _person_request(HINTED)
    assert _HINT_HEADER in prompt
    for line in ('  job title: "CISO"', '  city: "Austin"', '  state: "TX"', '  country: "US"',
                 '  LinkedIn URL: "https://www.linkedin.com/in/annlee"'):  # fmt: skip
        assert line in prompt
    assert "strong evidence of who the person is" in prompt
    # The hints sit between the badge line and the company research.
    assert prompt.index("Badge as scanned") < prompt.index(_HINT_HEADER)
    assert prompt.index(_HINT_HEADER) < prompt.index("Company research already done")


def test_absent_hints_are_omitted_and_the_prompt_is_the_benchmarks():
    assert _HINT_HEADER not in _person_request(ANN)
    partial = _person_request(EnrichmentQuery("Ann", "Lee", "Acme", country="DE"))
    assert '  country: "DE"' in partial
    for label in ("job title:", "city:", "state:", "LinkedIn URL:", "strong evidence"):
        assert label not in partial
    co = _co()
    assert person_prompt(ANN, co, "") == person_prompt(
        EnrichmentQuery("Ann", "Lee", "Acme", job_title=None, city=None), co, ""
    )


def test_hints_stay_out_of_the_company_stage():
    fake = FakeAnthropic(*claude_replies("ann.lee@acme.com", 0.9))
    clock = FakeClock()
    ClaudeResearcher(MODEL, client=fake, clock=clock).research(HINTED, deadline=clock() + 200)
    assert fake.calls[0]["messages"] == [{"role": "user", "content": company_prompt("Acme")}]
