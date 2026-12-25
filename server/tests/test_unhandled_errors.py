"""An unexpected exception is answered with the opaque 500 on a connection that stays open.

Before, the 500 was sent and the exception re-raised to uvicorn, which then closed the
keep-alive connection. Caddy could still send the next request on it, and answered that request
with a 502 that never reached the api (it does not retry a POST)."""

import asyncio
import http.client
import importlib
import json
import logging
import os
import re
from pathlib import Path

import httpx
import pytest
import uvicorn

from app.config import settings
from app.core import auth as identity
from app.main import AnswerUnexpectedErrors
from app.serve import KEEP_ALIVE_SECONDS
from tests.helpers import assert_opaque_500


@pytest.fixture
def boom(monkeypatch):
    async def explode(db, email):
        raise RuntimeError("PRIVATE unexpected failure")

    monkeypatch.setattr(identity, "start_email_code", explode)


async def test_the_500_is_answered_and_not_raised_into_the_server(
    client, boom, caplog, monkeypatch
):
    # A logging config that an earlier test loads disables loggers that already exist (as in
    # test_make_otp.py).
    monkeypatch.setattr(logging.getLogger("app.main"), "disabled", False)
    # `client` raises app exceptions (raise_app_exceptions=True): a re-raise would fail here.
    r = await client.post("/v1/auth/email/start", json={"email": "alice@example.com"})
    assert_opaque_500(r)
    logged = [rec for rec in caplog.records if rec.name == "app.main"]
    assert len(logged) == 1 and logged[0].exc_info is not None
    message = logged[0].getMessage()
    assert "POST /v1/auth/email/start" in message
    assert r.headers["x-request-id"] in message
    # The next request is answered normally.
    assert (await client.get("/health")).status_code == 200


async def test_the_500_is_answered_with_cors_configured(boom, monkeypatch):
    """With CORS on, the catch-all still wraps the whole stack."""
    monkeypatch.setattr(settings, "cors_origins", ["https://partner.example.com"])
    import app.main

    module = importlib.reload(app.main)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=module.app), base_url="http://test"
        ) as client:
            r = await client.post("/v1/auth/email/start", json={"email": "alice@example.com"})
        assert_opaque_500(r)
    finally:
        monkeypatch.undo()
        importlib.reload(app.main)


async def _asgi(app, scope_type="http"):
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    scope = {"type": scope_type, "method": "GET", "path": "/x", "headers": [], "state": {}}
    await AnswerUnexpectedErrors(app)(scope, receive, send)
    return sent


async def test_an_error_after_the_response_started_is_still_raised():
    """That response is incomplete, so the server must close the connection."""

    async def half(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        raise RuntimeError("mid-body")

    with pytest.raises(RuntimeError, match="mid-body"):
        await _asgi(half)


async def test_other_scopes_pass_through():
    async def lifespan(scope, receive, send):
        raise RuntimeError("not http")

    with pytest.raises(RuntimeError, match="not http"):
        await _asgi(lifespan, "lifespan")


@pytest.mark.parametrize("http_impl", ["h11", "httptools"])
async def test_the_keep_alive_connection_survives_an_unhandled_error(boom, http_impl):
    """Real uvicorn, one keep-alive connection: the request after the 500 uses the same socket
    and gets its answer. Before the fix the second request failed (RemoteDisconnected)."""
    from app.main import app

    config = uvicorn.Config(
        app, host="127.0.0.1", port=0, http=http_impl, lifespan="off", log_config=None,
        timeout_keep_alive=KEEP_ALIVE_SECONDS,
    )
    server = uvicorn.Server(config)
    serving = asyncio.create_task(server.serve())
    try:
        for _ in range(500):
            if server.started:
                break
            await asyncio.sleep(0.01)
        assert server.started
        port = server.servers[0].sockets[0].getsockname()[1]

        def two_requests():
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            body = json.dumps({"email": "alice@example.com"})
            headers = {"Content-Type": "application/json"}
            conn.request("POST", "/v1/auth/email/start", body, headers)
            first = conn.getresponse()
            first_body = json.loads(first.read())
            socket_before = conn.sock.getsockname()
            conn.request("POST", "/v1/auth/refresh", json.dumps({"refresh_token": "x"}), headers)
            second = conn.getresponse()
            second.read()
            socket_after = conn.sock.getsockname()
            conn.close()
            return first.status, first_body, first.getheader("connection"), second.status, (
                socket_before == socket_after
            )

        first, first_body, connection, second, same_socket = await asyncio.to_thread(two_requests)
    finally:
        server.should_exit = True
        await serving
    assert (first, first_body) == (500, {"detail": "internal server error"})
    assert connection != "close"
    assert second == 401
    assert same_socket


# deploy/ is outside server/: CI runs from a checkout; in Docker, mount it and set
# SCANME_REPO_ROOT, as for test_toolchain_pins.py.
REPO = Path(os.environ.get("SCANME_REPO_ROOT") or Path(__file__).resolve().parents[2])


@pytest.mark.skipif(
    not (REPO / "deploy").is_dir(),
    reason=f"{REPO / 'deploy'} is not mounted (set SCANME_REPO_ROOT)",
)
def test_caddy_closes_an_idle_api_connection_before_uvicorn_does():
    """Caddy sends a request on a pooled connection that uvicorn may be closing at that moment
    only if uvicorn's idle timeout is the shorter one (app/serve.py)."""
    idle = re.findall(r"^\s*keepalive (\d+)s$", (REPO / "deploy" / "Caddyfile").read_text(), re.M)
    assert idle and all(int(seconds) < KEEP_ALIVE_SECONDS for seconds in idle), idle
