"""Disposable HTTP portal and a separate synthetic OIDC provider; no hosted resources."""

import base64
import hashlib
import secrets
import socket
import threading
import time
from contextlib import contextmanager
from urllib.parse import parse_qs, urlencode

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse

from app.config import settings
from app.core import oidc
from tests.test_auth_oidc import FakeIdP


@contextmanager
def http_server(application):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    url = f"http://127.0.0.1:{sock.getsockname()[1]}"
    server = uvicorn.Server(uvicorn.Config(application, log_config=None, lifespan="off"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started:
            if not thread.is_alive() or time.monotonic() > deadline:
                raise RuntimeError("synthetic test application failed to start")
            time.sleep(0.01)
        yield url
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        sock.close()
        if thread.is_alive():
            raise RuntimeError("synthetic test application did not stop")


@contextmanager
def synthetic_portal(monkeypatch):
    from app.main import app

    provider = FastAPI()
    fake = FakeIdP()
    fake.email = "owner@example.com"
    fake.name = "Morgan Example"
    codes = {}

    @provider.get("/.well-known/openid-configuration")
    async def discovery():
        return {
            "issuer": issuer,
            "authorization_endpoint": issuer + "/authorize",
            "token_endpoint": issuer + "/token",
            "jwks_uri": issuer + "/keys",
            "userinfo_endpoint": issuer + "/userinfo",
        }

    @provider.get("/authorize")
    async def authorize(request: Request):
        params = dict(request.query_params)
        assert params["client_id"] == settings.web_oidc_client_id
        assert params["redirect_uri"] == settings.web_oidc_redirect_uri
        assert params["code_challenge_method"] == "S256"
        assert params["nonce"] and params["state"]
        code = secrets.token_urlsafe(24)
        codes[code] = params
        return RedirectResponse(
            params["redirect_uri"]
            + "?"
            + urlencode(
                {
                    "code": code,
                    "state": params["state"],
                }
            ),
            status_code=303,
        )

    @provider.post("/token")
    async def token(request: Request):
        form = {k: v[0] for k, v in parse_qs((await request.body()).decode()).items()}
        params = codes.pop(form.get("code"), None)
        if params is None:
            return JSONResponse({"error": "invalid_grant"}, status_code=400)
        challenge = base64.urlsafe_b64encode(
            hashlib.sha256(form["code_verifier"].encode()).digest()
        )
        assert challenge.rstrip(b"=").decode() == params["code_challenge"]
        assert form["client_id"] == params["client_id"]
        assert form["redirect_uri"] == params["redirect_uri"]
        fake.claim_overrides = {"iss": issuer, "aud": params["client_id"], "nonce": params["nonce"]}
        return {"id_token": fake._id_token(), "access_token": "synthetic-provider-token"}

    @provider.get("/keys")
    async def keys():
        return {"keys": [fake._jwk()]}

    @provider.get("/userinfo")
    async def userinfo(request: Request):
        assert request.headers["authorization"] == "Bearer synthetic-provider-token"
        return {"sub": fake.sub, "email": fake.email, "name": fake.name, "email_verified": True}

    oidc.reset()
    with http_server(provider) as issuer, http_server(app) as base:
        monkeypatch.setattr(settings, "admin_portal_enabled", True)
        monkeypatch.setattr(settings, "admin_base_url", base)
        monkeypatch.setattr(settings, "oidc_issuer", issuer)
        monkeypatch.setattr(settings, "web_oidc_client_id", "synthetic-browser")
        monkeypatch.setattr(settings, "web_oidc_redirect_uri", base + "/admin/auth/oidc/callback")
        monkeypatch.setattr(settings, "web_oidc_client_secret", "")
        monkeypatch.setattr(settings, "web_oidc_token_auth_method", "none")
        try:
            yield base
        finally:
            oidc.reset()
