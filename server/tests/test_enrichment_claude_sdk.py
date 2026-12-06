"""Claude research over the real Anthropic SDK (spec ENR-1). The other enrichment tests fake
`messages.create`, so they cannot see how the SDK serializes the request, parses the reply,
or raises on an HTTP status. Here the real SDK client runs over `httpx2.MockTransport` (this
SDK is built on httpx2, not httpx): no request leaves the process, and the network guard
(enrichment_fakes) still refuses any real transport of either library."""

import json

import anthropic
import httpx2
import pytest

from app.core import enrichment_waterfall
from app.core.enrichment import EnrichmentQuery
from app.core.enrichment_waterfall import (
    CLAUDE_TIMEOUT_SECONDS,
    COMPANY_TOOL,
    PERSON_TOOL,
    SYSTEM_PROMPT,
    ClaudeError,
    ClaudeResearcher,
    company_prompt,
)
from tests.enrichment_fakes import COMPANY, FakeClock, person, refuse_network

pytestmark = pytest.mark.usefixtures("refuse_network")
__all__ = ["refuse_network"]

# Bound before the guard replaces `anthropic.Anthropic` for each test.
_RealAnthropic = anthropic.Anthropic
ANN = EnrichmentQuery("Ann", "Lee", "Acme")
MODEL = "claude-opus-5-5"
BASE = "https://api.anthropic.test"


def _message(content: list[dict], stop_reason: str = "tool_use", searches: int = 0) -> dict:
    return {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": MODEL,
        "content": content,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {
            "input_tokens": 10,
            "output_tokens": 5,
            "server_tool_use": {"web_search_requests": searches},
        },
    }


def _record(name: str, data: dict) -> dict:
    return _message([{"type": "tool_use", "id": "toolu_1", "name": name, "input": data}])


SEARCH_BLOCKS = [
    {"type": "server_tool_use", "id": "srvtoolu_1", "name": "web_search",
     "input": {"query": "acme email format"}},
    {"type": "web_search_tool_result", "tool_use_id": "srvtoolu_1",
     "content": [{"type": "web_search_result", "url": "https://acme.com/press", "title": "Press",
                  "encrypted_content": "enc", "page_age": None}]},
]  # fmt: skip


class Api:
    """Scripted Anthropic HTTP replies: a dict is a 200 JSON body, an int a bare status, an
    exception is raised by the transport. Records every request body."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.bodies: list[dict] = []
        self.requests: list[httpx2.Request] = []

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        self.bodies.append(json.loads(request.content))
        assert self.replies, f"unexpected request {len(self.bodies)}"
        reply = self.replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        if isinstance(reply, int):
            return httpx2.Response(
                reply, json={"type": "error", "error": {"type": "x", "message": "PRIVATE"}}
            )
        return httpx2.Response(200, json=reply)

    def client(self) -> anthropic.Anthropic:
        return _RealAnthropic(
            api_key="test-key",
            base_url=BASE,
            max_retries=0,
            http_client=httpx2.Client(transport=httpx2.MockTransport(self.handler)),
        )


def research(api: Api, query: EnrichmentQuery = ANN):
    clock = FakeClock()
    return ClaudeResearcher(MODEL, client=api.client(), clock=clock).research(
        query, deadline=clock() + 200
    )


def test_real_sdk_request_body_and_reply_parsing():
    api = Api(
        _record("record_company", COMPANY),
        _record("record_person", person("Ann.Lee@acme.com", 0.93, "found")),
    )
    ans = research(api)
    assert (ans.email, ans.confidence, ans.method, ans.domain) == (
        "ann.lee@acme.com", 0.93, "found", "acme.com"
    )  # fmt: skip
    assert len(api.bodies) == 2
    for body, tool, searches in ((api.bodies[0], COMPANY_TOOL, 5), (api.bodies[1], PERSON_TOOL, 6)):
        assert body["model"] == MODEL and body["max_tokens"] == 16000
        assert body["output_config"] == {"effort": "medium"}
        assert body["system"] == [
            {"type": "text", "text": SYSTEM_PROMPT, "cache_control": {"type": "ephemeral"}}
        ]
        assert body["tools"] == [
            {"type": "web_search_20260209", "name": "web_search", "max_uses": searches},
            tool,
        ]
        # The per-request timeout is a client option, never part of the body.
        assert "timeout" not in body and "tool_choice" not in body
    assert api.bodies[0]["messages"] == [{"role": "user", "content": company_prompt("Acme")}]
    request = api.requests[0]
    assert str(request.url) == BASE + "/v1/messages"
    # SDK 2.x sends the key as a bearer token and no longer sends x-api-key.
    assert request.headers["authorization"] == "Bearer test-key"
    assert "x-api-key" not in request.headers


def test_real_sdk_pause_turn_round_trips_the_server_search_blocks():
    api = Api(
        _message(SEARCH_BLOCKS, stop_reason="pause_turn", searches=1),
        _record("record_company", COMPANY),
        _record("record_person", person("ann.lee@acme.com", 0.9)),
    )
    assert research(api).email == "ann.lee@acme.com"
    resumed = api.bodies[1]
    assert resumed["tools"][0]["max_uses"] == 4
    assert resumed["messages"][0] == {"role": "user", "content": company_prompt("Acme")}
    # The SDK's parsed blocks go back as the assistant turn, so the server can resume it.
    assistant = resumed["messages"][1]
    assert assistant["role"] == "assistant"
    types = [b["type"] for b in assistant["content"]]
    assert types == ["server_tool_use", "web_search_tool_result"]
    assert assistant["content"][0]["id"] == "srvtoolu_1"
    assert assistant["content"][1]["tool_use_id"] == "srvtoolu_1"


def test_real_sdk_nudge_sends_the_text_turn_back():
    api = Api(
        _message([{"type": "text", "text": "probably ann.lee@acme.com"}], stop_reason="end_turn"),
        _record("record_company", COMPANY),
        _record("record_person", person("ann.lee@acme.com", 0.9)),
    )
    assert research(api).email == "ann.lee@acme.com"
    msgs = api.bodies[1]["messages"]
    assert msgs[1]["role"] == "assistant" and msgs[1]["content"][0]["type"] == "text"
    assert msgs[2]["role"] == "user" and "Call record_company now" in msgs[2]["content"]


def test_real_sdk_refusal_is_no_answer():
    api = Api(_message([], stop_reason="refusal"))
    ans = research(api)
    assert ans.email is None and ans.method == "none" and len(api.bodies) == 1


_REQ = httpx2.Request("POST", BASE + "/v1/messages")


@pytest.mark.parametrize(
    ("reply", "code", "retryable", "forbidden"),
    [
        (401, "claude_forbidden", False, True),
        (403, "claude_forbidden", False, True),
        (400, "claude_http_400", False, False),
        (404, "claude_http_404", False, False),
        (413, "claude_http_413", False, False),
        (408, "claude_unavailable", True, False),
        (429, "claude_unavailable", True, False),
        (500, "claude_unavailable", True, False),
        (529, "claude_unavailable", True, False),
        (httpx2.ReadTimeout("slow", request=_REQ), "claude_timeout", True, False),
        (httpx2.ConnectError("down", request=_REQ), "claude_unavailable", True, False),
    ],
)
def test_real_sdk_errors_map_to_stored_codes(reply, code, retryable, forbidden):
    api = Api(reply)
    with pytest.raises(ClaudeError) as err:
        research(api)
    assert (err.value.code, err.value.retryable, err.value.forbidden) == (
        code, retryable, forbidden
    )  # fmt: skip
    # max_retries=0: one request per attempt; the job owns retries.
    assert len(api.bodies) == 1
    assert "PRIVATE" not in str(err.value) and err.value.__cause__ is None


def test_default_client_is_built_without_sdk_retries(monkeypatch):
    """`_api()` builds the real client itself; check what it asks the SDK for."""
    built: list[dict] = []
    api = Api(
        _record("record_company", COMPANY), _record("record_person", person("a@acme.com", 0.9))
    )

    def build(**kwargs):
        built.append(kwargs)
        return _RealAnthropic(
            **kwargs, base_url=BASE,
            http_client=httpx2.Client(transport=httpx2.MockTransport(api.handler)),
        )  # fmt: skip

    monkeypatch.setattr(anthropic, "Anthropic", build)
    monkeypatch.setattr(enrichment_waterfall.settings, "anthropic_api_key", "settings-key")
    clock = FakeClock()
    researcher = ClaudeResearcher(MODEL, clock=clock)
    assert researcher.research(ANN, deadline=clock() + 200).email == "a@acme.com"
    assert built == [
        {"api_key": "settings-key", "timeout": CLAUDE_TIMEOUT_SECONDS, "max_retries": 0}
    ]
    # One client per researcher, reused across both stages.
    assert len(api.bodies) == 2
    assert api.requests[0].headers["authorization"] == "Bearer settings-key"
    assert "x-api-key" not in api.requests[0].headers


def test_the_guard_refuses_the_sdks_own_transport():
    # A real client with no injected transport reaches httpx2's HTTPTransport, which the guard
    # replaces, so nothing is sent even through a path that bypasses `anthropic.Anthropic`.
    from tests.enrichment_fakes import NetworkRefused

    real = _RealAnthropic(api_key="test-key", base_url=BASE, max_retries=0)
    with pytest.raises(anthropic.APIConnectionError) as err:
        real.messages.create(model=MODEL, max_tokens=1, messages=[{"role": "user", "content": "x"}])
    assert isinstance(err.value.__cause__, NetworkRefused)


def test_a_reply_that_is_not_a_message_is_not_nudged():
    # DEFECT PROOF. A 200 whose body is not a Message (an HTML error page from a proxy) comes
    # back from the SDK as a plain string. `_ask` reads it as a turn that ended without the
    # tool and pays for a nudge on top of it, then stores claude_no_answer. Whatever the code
    # (retryable or not), a reply that is not a Message must fail the attempt after one request.
    class Html(Api):
        def handler(self, request):
            self.requests.append(request)
            self.bodies.append(json.loads(request.content))
            return httpx2.Response(
                200, content=b"<html>502</html>", headers={"content-type": "text/html"}
            )

    api = Html()
    with pytest.raises(ClaudeError):
        research(api)
    assert len(api.bodies) == 1
