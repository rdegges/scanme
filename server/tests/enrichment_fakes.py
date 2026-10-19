"""Offline fakes for the enrichment tests: no test may reach Sumble or Anthropic.

`refuse_network` makes every real httpx and httpx2 transport and every real Anthropic client
fail, so a code path that forgot its injected fake sends nothing and spends no money. The fakes
script Sumble over `httpx.MockTransport` and Claude as an object with `messages.create`.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest


class NetworkRefused(AssertionError):
    pass


@pytest.fixture(autouse=True)
def refuse_network(monkeypatch):
    def refuse(*args, **kwargs):
        raise NetworkRefused("a test tried to open a real network connection")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", refuse)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", refuse)
    # The Anthropic SDK sends through httpx2, not httpx, so the patches above never see it.
    import httpx2

    monkeypatch.setattr(httpx2.HTTPTransport, "handle_request", refuse)
    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", refuse)
    import anthropic

    monkeypatch.setattr(anthropic, "Anthropic", refuse)


class FakeClock:
    """A monotonic clock that only moves when the code under test sleeps (or a test says)."""

    def __init__(self, t: float = 1000.0):
        self.t = t
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.t += seconds


def hits(*pairs: str) -> dict:
    """A search answer of (name, employer) pairs, person ids from 1."""
    people = []
    for i in range(0, len(pairs) - 1, 2):
        people.append(
            {
                "person_id": i // 2 + 1,
                "sumble_url": f"https://sumble.com/p/{i // 2 + 1}",
                "attributes": {
                    "name": pairs[i],
                    "current_employer": {"organization_id": 100 + i, "name": pairs[i + 1]},
                },
            }
        )
    return {"credits_used": 2 * len(people), "status": "succeeded", "people": people}


def revealed(email: str) -> dict:
    return {
        "credits_used": 11,
        "status": "succeeded",
        "people": [{"person_id": 1, "attributes": {"email": email}}],
    }


class SumbleFake:
    """Answers searches with `search` (or `by_search[q]`) and reveals with `reveal`; or, when
    `steps` is set, the Nth request with steps[N] = (status, body). Records every body."""

    def __init__(self, search=None, reveal=None, by_search=None, steps=None):
        self.search = search
        self.reveal = reveal
        self.by_search = by_search or {}
        self.steps = steps
        self.bodies: list[dict] = []
        self.requests: list[httpx.Request] = []

    @property
    def queries(self) -> list[str]:
        return [b["filter"]["search"] for b in self.bodies if "filter" in b]

    @property
    def reveals(self) -> int:
        return sum(1 for b in self.bodies if "people" in b)

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.bodies.append(body)
        self.requests.append(request)
        if self.steps is not None:
            n = len(self.bodies) - 1
            assert n < len(self.steps), f"unexpected request {n + 1}: {body}"
            status, payload = self.steps[n]
            if isinstance(payload, BaseException):
                raise payload
            return httpx.Response(status, json=payload)
        assert request.url.path.endswith("/people"), request.url
        if "filter" in body:
            q = body["filter"]["search"]
            return httpx.Response(200, json=self.by_search.get(q, self.search))
        assert "people" in body, body
        return httpx.Response(200, json=self.reveal)

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)


def tool_use(name: str, data: dict) -> SimpleNamespace:
    return SimpleNamespace(type="tool_use", name=name, input=data, id="toolu_1")


def message(*content, stop_reason: str = "tool_use", searches: int = 0) -> SimpleNamespace:
    return SimpleNamespace(
        content=list(content),
        stop_reason=stop_reason,
        usage=SimpleNamespace(server_tool_use=SimpleNamespace(web_search_requests=searches)),
    )


def text(s: str) -> SimpleNamespace:
    return SimpleNamespace(type="text", text=s)


class FakeAnthropic:
    """`messages.create` returns scripted replies in order (an exception is raised), and
    records each request's keyword arguments."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls: list[dict] = []
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **kwargs):
        self.calls.append(kwargs)
        assert self.replies, f"unexpected Claude request {len(self.calls)}"
        reply = self.replies.pop(0)
        if callable(reply) and not isinstance(reply, SimpleNamespace):
            reply = reply(kwargs)
        if isinstance(reply, BaseException):
            raise reply
        return reply


COMPANY = {
    "domain": "acme.com",
    "pattern": "first.last",
    "pattern_confidence": 0.9,
    "sources": ["https://acme.com/press"],
    "notes": "press releases",
}


def person(email: str, confidence: float, method: str = "inferred", sources=None) -> dict:
    return {
        "person_status": "current",
        "exact_address_seen": method == "found",
        "pattern_examples": 3,
        "conflicting_formats": False,
        "multiple_domains": False,
        "org_size": "medium",
        "name_form": "exact",
        "alternatives": [],
        "email": email,
        "confidence": confidence,
        "last_name": "Lee",
        "method": method,
        "sources": sources if sources is not None else ["https://example.org/ann-lee"],
        "notes": "n",
    }


def claude_replies(email: str, confidence: float, method: str = "inferred", sources=None):
    return (
        message(tool_use("record_company", COMPANY)),
        message(tool_use("record_person", person(email, confidence, method, sources))),
    )
