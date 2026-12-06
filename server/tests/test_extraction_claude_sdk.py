"""Badge extraction over the real Anthropic SDK (AI-5062: anthropic 1 -> 2). test_extraction.py
fakes the client object, so it cannot see how the SDK serializes the vision request, which
header carries the key, how it parses the reply, or what it raises for an HTTP status. Here the
real SDK runs over `httpx2.MockTransport`, as in test_enrichment_claude_sdk.py: no request
leaves the process, and `refuse_network` still refuses any real transport.

What a pass proves: the provider builds one SDK client with the configured key, no SDK retries
and its 45 s timeout; sends the image, prompt and forced record_lead tool the way the code
writes them; authenticates with the configured key even when the environment holds other
Anthropic credentials; and maps the reply, refusals, statuses and transport failures to the
ExtractionResult the worker reads. It does not prove that api.anthropic.com accepts the
request; the paid live eval does.
"""

import base64
import json

import anthropic
import httpx2
import pytest

from app.config import settings
from app.core.extraction import _LEAD_TOOL, EXTRACTION_PROMPT, ClaudeExtractionProvider
from tests.enrichment_fakes import refuse_network

pytestmark = pytest.mark.usefixtures("refuse_network")
__all__ = ["refuse_network"]

_RealAnthropic = anthropic.Anthropic  # bound before the guard replaces it
MODEL = "claude-sonnet-4-6"
BASE = "https://api.anthropic.test"
IMAGE = b"\xff\xd8\xff\xe0 not really a jpeg \x00\x01"


def _message(content: list[dict], stop_reason: str = "tool_use") -> dict:
    return {
        "id": "msg_1", "type": "message", "role": "assistant", "model": MODEL,
        "content": content, "stop_reason": stop_reason, "stop_sequence": None,
        "usage": {"input_tokens": 10, "output_tokens": 5},
    }  # fmt: skip


def _lead(data: dict) -> dict:
    return _message([{"type": "tool_use", "id": "toolu_1", "name": "record_lead", "input": data}])


class Api:
    """One scripted reply: a dict is a 200 JSON body, an int a bare status, an exception is
    raised by the transport. Records every request and the kwargs of every client built."""

    def __init__(self, reply):
        self.reply = reply
        self.requests: list[httpx2.Request] = []
        self.built: list[dict] = []

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        if isinstance(self.reply, BaseException):
            raise self.reply
        if isinstance(self.reply, int):
            return httpx2.Response(
                self.reply,
                json={"type": "error", "error": {"type": "x", "message": "PRIVATE body"}},
            )
        return httpx2.Response(200, json=self.reply)

    def build(self, **kwargs):
        self.built.append(kwargs)
        return _RealAnthropic(
            **kwargs, base_url=BASE,
            http_client=httpx2.Client(transport=httpx2.MockTransport(self.handler)),
        )  # fmt: skip


@pytest.fixture
def api(monkeypatch):
    def install(reply) -> Api:
        fake = Api(reply)
        monkeypatch.setattr(anthropic, "Anthropic", fake.build)
        monkeypatch.setattr(settings, "anthropic_api_key", "settings-key")
        return fake

    return install


def _extract(media_type: str = "image/png"):
    return ClaudeExtractionProvider(MODEL).extract(IMAGE, media_type=media_type)


def test_the_vision_request_and_its_reply_over_the_real_sdk(api):
    fake = api(_lead({
        "email": "ana.núñez@fictional.example", "first_name": "Ana", "last_name": "Núñez",
        "full_name": "Ana Núñez", "company": "Ünïcode GmbH", "job_title": None, "country": 7,
        "per_field_confidence": {"email": 0.9, "company": "0.8", "phone": None},
        "overall_confidence": 0.87,
    }))  # fmt: skip
    result = _extract()

    assert fake.built == [{"api_key": "settings-key", "timeout": 45.0, "max_retries": 0}]
    (request,) = fake.requests
    assert str(request.url) == BASE + "/v1/messages"
    assert request.headers["authorization"] == "Bearer settings-key"
    assert "x-api-key" not in request.headers
    body = json.loads(request.content)
    assert body == {
        "model": MODEL,
        "max_tokens": 1024,
        "system": EXTRACTION_PROMPT,
        "tools": [_LEAD_TOOL],
        "tool_choice": {"type": "tool", "name": "record_lead"},
        "messages": [{"role": "user", "content": [
            {"type": "image", "source": {
                "type": "base64", "media_type": "image/png",
                "data": base64.standard_b64encode(IMAGE).decode("ascii"),
            }},
            {"type": "text", "text": "Read this badge or business card."},
        ]}],
    }  # fmt: skip

    assert (result.error, result.refused, result.retryable) == (None, False, False)
    assert result.model_used == MODEL
    assert result.contact() == {
        "email": "ana.núñez@fictional.example", "first_name": "Ana", "last_name": "Núñez",
        "full_name": "Ana Núñez", "company": "Ünïcode GmbH", "job_title": None,
        "country": None, "phone": None,  # a non-string value is dropped, not stringified
    }  # fmt: skip
    assert result.per_field_confidence == {"email": 0.9, "company": 0.8}
    assert result.overall_confidence == 0.87


def test_ambient_anthropic_credentials_never_replace_the_configured_key(api, monkeypatch):
    # anthropic 2 resolves credentials from the environment as well as the constructor. The
    # configured key must be the only one sent, whatever else a host or CI runner exports.
    monkeypatch.setenv("ANTHROPIC_API_KEY", "env-api-key")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "env-auth-token")
    fake = api(_lead({"email": "a@fictional.example", "overall_confidence": 0.9}))
    assert _extract().email == "a@fictional.example"
    (request,) = fake.requests
    assert request.headers.get_list("authorization") == ["Bearer settings-key"]
    assert "x-api-key" not in request.headers
    assert "env-" not in str(request.headers)


@pytest.mark.parametrize(
    "reply",
    [
        _message([], stop_reason="refusal"),
        _message([{"type": "text", "text": "I can't read that."}], stop_reason="end_turn"),
    ],
    ids=["refusal", "no-tool-call"],
)
def test_a_reply_without_the_tool_call_is_a_refusal(api, reply):
    fake = api(reply)
    result = _extract()
    assert len(fake.requests) == 1
    assert (result.refused, result.error, result.retryable) == (True, None, False)
    assert result.contact() == dict.fromkeys(result.contact())


@pytest.mark.parametrize(
    "status,error,retryable",
    [
        (400, "BadRequestError", False),
        (401, "AuthenticationError", False),
        (403, "PermissionDeniedError", False),
        (429, "RateLimitError", True),
        (500, "InternalServerError", True),
        (529, "OverloadedError", True),
    ],
)
def test_an_http_status_maps_to_a_sanitized_result_after_one_request(api, status, error, retryable):
    fake = api(status)
    result = _extract()
    assert (result.error, result.retryable, result.refused) == (error, retryable, False)
    assert len(fake.requests) == 1  # max_retries=0: the worker owns retries
    assert "PRIVATE" not in repr(result)


@pytest.mark.parametrize(
    "exc,error",
    [
        (httpx2.ConnectError("refused"), "APIConnectionError"),
        (httpx2.ReadTimeout("slow"), "APITimeoutError"),
    ],
)
def test_a_transport_failure_is_retryable(api, exc, error):
    fake = api(exc)
    result = _extract()
    assert (result.error, result.retryable) == (error, True)
    assert len(fake.requests) == 1
