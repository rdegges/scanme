"""OIDC sign-in against a fake identity provider served through an httpx mock transport.

The fake speaks just enough of OpenID Connect for the server: discovery, token exchange
(PKCE public client), JWKS, and userinfo. Every rejection branch in app.core.oidc is
exercised here; the live proof against a real IdP is a deployment step, not a unit test."""

import base64
import json
import time

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from app.config import settings
from app.core import oidc
from tests.helpers import auth, otp_login

ISSUER = "https://idp.example.com/oauth2/default"
CLIENT_ID = "0oa-test-client"
VERIFIER = "v" * 43


def _b64url(n: int) -> str:
    raw = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


class FakeIdP:
    def __init__(self) -> None:
        self.kid = "k1"
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.sub = "00u-alice"
        self.email = "alice@example.com"
        self.email_verified: object = True
        self.name = "Alice Liddell"
        self.claim_overrides: dict = {}
        self.discovery_down = False
        self.token_status = 200
        self.userinfo_sub: str | None = None  # None -> mirrors self.sub
        self.jwks_fetches = 0

    def rotate_key(self) -> None:
        self.kid = "k2"
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    def _jwk(self) -> dict:
        pub = self.key.public_key().public_numbers()
        return {"kty": "RSA", "use": "sig", "alg": "RS256", "kid": self.kid,
                "n": _b64url(pub.n), "e": _b64url(pub.e)}

    def _id_token(self) -> str:
        now = int(time.time())
        claims = {"iss": ISSUER, "aud": CLIENT_ID, "sub": self.sub, "iat": now, "exp": now + 300}
        claims.update(self.claim_overrides)
        pem = self.key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        return jwt.encode(claims, pem, algorithm="RS256", headers={"kid": self.kid})

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/.well-known/openid-configuration"):
            if self.discovery_down:
                raise httpx.ConnectError("idp down", request=request)
            return httpx.Response(200, json={
                "issuer": ISSUER,
                "authorization_endpoint": f"{ISSUER}/v1/authorize",
                "token_endpoint": f"{ISSUER}/v1/token",
                "jwks_uri": f"{ISSUER}/v1/keys",
                "userinfo_endpoint": f"{ISSUER}/v1/userinfo",
            })
        if path.endswith("/v1/keys"):
            self.jwks_fetches += 1
            return httpx.Response(200, json={"keys": [self._jwk()]})
        if path.endswith("/v1/token"):
            form = dict(httpx.QueryParams(request.content.decode()))
            assert form["grant_type"] == "authorization_code"
            assert form["client_id"] == CLIENT_ID
            assert form["redirect_uri"] == settings.oidc_redirect_uri
            assert "client_secret" not in form  # public client
            if form.get("code") != "good-code" or form.get("code_verifier") != VERIFIER:
                return httpx.Response(400, json={"error": "invalid_grant"})
            if self.token_status != 200:
                return httpx.Response(self.token_status, json={"error": "server_error"})
            return httpx.Response(200, json={
                "id_token": self._id_token(), "access_token": "at-" + self.sub,
                "token_type": "Bearer",
            })
        if path.endswith("/v1/userinfo"):
            assert request.headers["Authorization"] == "Bearer at-" + self.sub
            body = {"sub": self.userinfo_sub or self.sub, "name": self.name}
            if self.email is not None:
                body["email"] = self.email
            if self.email_verified is not None:
                body["email_verified"] = self.email_verified
            return httpx.Response(200, json=body)
        return httpx.Response(404)


@pytest.fixture
def idp(monkeypatch):
    fake = FakeIdP()
    monkeypatch.setattr(settings, "oidc_issuer", ISSUER)
    monkeypatch.setattr(settings, "oidc_client_id", CLIENT_ID)
    oidc.reset()
    oidc._client = httpx.AsyncClient(transport=httpx.MockTransport(fake.handler))
    yield fake
    oidc.reset()


async def _sign_in(client, code="good-code", verifier=VERIFIER):
    return await client.post(
        "/v1/auth/oidc", json={"code": code, "code_verifier": verifier, "device_id": "sim"}
    )


async def test_oidc_off_by_default(client):
    assert (await client.get("/v1/auth/config")).json()["oidc"] is None
    r = await _sign_in(client)
    assert r.status_code == 404


async def test_config_publishes_oidc_from_discovery(client, idp):
    body = (await client.get("/v1/auth/config")).json()["oidc"]
    assert body == {
        "issuer": ISSUER,
        "client_id": CLIENT_ID,
        "authorization_endpoint": f"{ISSUER}/v1/authorize",
        "redirect_uri": "scanme://oidc/callback",
        "scopes": ["openid", "profile", "email"],
    }


async def test_config_is_503_when_discovery_is_down(client, idp):
    idp.discovery_down = True
    r = await client.get("/v1/auth/config")
    assert r.status_code == 503
    assert (await _sign_in(client)).status_code == 503


async def test_first_sso_user_becomes_owner_then_member(client, idp):
    r = await _sign_in(client)
    assert r.status_code == 200, r.text
    me = (await client.get("/v1/me", headers=auth(r.json()["access_token"]))).json()
    assert me["email"] == "alice@example.com"
    assert me["full_name"] == "Alice Liddell"
    assert me["role"] == "owner"

    idp.sub, idp.email, idp.name = "00u-bob", "bob@example.com", "Bob"
    r2 = await _sign_in(client)
    me2 = (await client.get("/v1/me", headers=auth(r2.json()["access_token"]))).json()
    assert me2["role"] == "member"


async def test_repeat_sign_in_is_same_user(client, idp):
    a = (await _sign_in(client)).json()["access_token"]
    b = (await _sign_in(client)).json()["access_token"]
    ids = {(await client.get("/v1/me", headers=auth(t))).json()["id"] for t in (a, b)}
    assert len(ids) == 1


async def test_existing_email_code_user_is_linked(client, idp):
    otp = await otp_login(client, "alice@example.com")
    otp_id = (await client.get("/v1/me", headers=auth(otp["access_token"]))).json()["id"]
    r = await _sign_in(client)
    assert r.status_code == 200, r.text
    sso_id = (await client.get("/v1/me", headers=auth(r.json()["access_token"]))).json()["id"]
    assert sso_id == otp_id


async def test_email_linked_to_another_subject_is_conflict(client, idp):
    assert (await _sign_in(client)).status_code == 200
    idp.sub = "00u-impostor"  # same email, different IdP subject
    assert (await _sign_in(client)).status_code == 409


@pytest.mark.parametrize(
    "override",
    [{"iss": "https://evil.example.com"}, {"aud": "other-client"}, {"exp": int(time.time()) - 600}],
)
async def test_bad_id_token_claims_are_rejected(client, idp, override):
    idp.claim_overrides = override
    assert (await _sign_in(client)).status_code == 401


async def test_jwks_is_cached_and_refetched_once_on_rotation(client, idp):
    assert (await _sign_in(client)).status_code == 200
    warm = idp.jwks_fetches
    assert (await _sign_in(client)).status_code == 200
    assert idp.jwks_fetches == warm  # cache hit: no fetch
    idp.rotate_key()  # next token carries an unknown kid
    assert (await _sign_in(client)).status_code == 200
    assert idp.jwks_fetches == warm + 1  # exactly one refetch found k2


async def test_kid_still_unknown_after_refetch_is_401(client, idp):
    orig = idp.handler

    def stale_keys(request):
        r = orig(request)
        if request.url.path.endswith("/v1/keys"):
            return httpx.Response(200, json={"keys": []})
        return r

    oidc.reset()
    oidc._client = httpx.AsyncClient(transport=httpx.MockTransport(stale_keys))
    assert (await _sign_in(client)).status_code == 401
    assert idp.jwks_fetches == 2  # initial fetch + one retry, then gave up


async def test_stale_jwks_expires(client, idp, monkeypatch):
    assert (await _sign_in(client)).status_code == 200
    fetched_at, keys = oidc._jwks
    monkeypatch.setattr(oidc, "_jwks", (fetched_at - oidc._DISCOVERY_TTL_SECONDS - 1, keys))
    before = idp.jwks_fetches
    assert (await _sign_in(client)).status_code == 200
    assert idp.jwks_fetches == before + 1


async def test_bad_code_or_verifier_is_401(client, idp):
    assert (await _sign_in(client, code="stolen")).status_code == 401
    assert (await _sign_in(client, verifier="w" * 43)).status_code == 401


async def test_short_verifier_is_422(client, idp):
    assert (await _sign_in(client, verifier="short")).status_code == 422


@pytest.mark.parametrize("flag", [False, "false", 0, "yes", "TRUE "])
async def test_email_verified_must_be_exactly_true(client, idp, flag):
    idp.email_verified = flag
    assert (await _sign_in(client)).status_code == 401


async def test_absent_email_verified_is_accepted(client, idp):
    # Entra ID's userinfo asserts no verification flag; the provider is operator-chosen.
    idp.email_verified = None
    assert (await _sign_in(client)).status_code == 200


async def test_missing_email_is_rejected(client, idp):
    idp.email = None
    assert (await _sign_in(client)).status_code == 401


async def test_stored_subject_is_scoped_to_the_issuer(client, idp):
    from sqlalchemy import select

    from app.database import SessionLocal
    from app.models import User

    assert (await _sign_in(client)).status_code == 200
    async with SessionLocal() as db:
        row = (await db.execute(select(User).where(User.email == "alice@example.com"))).scalar_one()
    assert row.oidc_sub == f"{ISSUER}#00u-alice"


async def test_multi_audience_token_requires_matching_azp(client, idp):
    idp.claim_overrides = {"aud": [CLIENT_ID, "other-client"], "azp": "other-client"}
    assert (await _sign_in(client)).status_code == 401
    idp.claim_overrides = {"aud": [CLIENT_ID, "other-client"], "azp": CLIENT_ID}
    assert (await _sign_in(client)).status_code == 200


async def test_malformed_upstream_bodies_are_not_500s(client, idp):
    orig = idp.handler

    def keys_is_a_list(request):
        if request.url.path.endswith("/v1/keys"):
            return httpx.Response(200, json=[])
        return orig(request)

    oidc.reset()
    oidc._client = httpx.AsyncClient(transport=httpx.MockTransport(keys_is_a_list))
    assert (await _sign_in(client)).status_code == 503

    def userinfo_is_null(request):
        if request.url.path.endswith("/v1/userinfo"):
            return httpx.Response(200, json=None)
        return orig(request)

    oidc.reset()
    oidc._client = httpx.AsyncClient(transport=httpx.MockTransport(userinfo_is_null))
    assert (await _sign_in(client)).status_code == 401


async def test_verifier_with_forbidden_characters_is_422(client, idp):
    assert (await _sign_in(client, verifier="v" * 42 + "!")).status_code == 422


async def test_concurrent_first_sign_ins_share_one_user(client, idp):
    import asyncio

    results = await asyncio.gather(*[_sign_in(client) for _ in range(4)])
    assert [r.status_code for r in results] == [200] * 4
    tokens = [r.json()["access_token"] for r in results]
    ids = {(await client.get("/v1/me", headers=auth(t))).json()["id"] for t in tokens}
    assert len(ids) == 1


async def test_userinfo_subject_mismatch_is_rejected(client, idp):
    idp.userinfo_sub = "someone-else"
    assert (await _sign_in(client)).status_code == 401


async def test_domain_allowlist_applies(client, idp, monkeypatch):
    monkeypatch.setattr(settings, "allowed_email_domains", "acme.com")
    assert (await _sign_in(client)).status_code == 403


async def test_token_endpoint_5xx_is_503_not_401(client, idp):
    idp.token_status = 503
    assert (await _sign_in(client)).status_code == 503


async def test_stale_discovery_keeps_serving_while_idp_is_down(client, idp):
    assert (await client.get("/v1/auth/config")).status_code == 200
    oidc._discovery = (oidc._discovery[0] - oidc._DISCOVERY_TTL_SECONDS - 1, oidc._discovery[1])
    idp.discovery_down = True
    r = await client.get("/v1/auth/config")
    assert r.status_code == 200
    assert r.json()["oidc"]["authorization_endpoint"] == f"{ISSUER}/v1/authorize"


async def test_invalid_email_shape_is_rejected(client, idp):
    idp.email = "not-an-email"
    assert (await _sign_in(client)).status_code == 401
    idp.email = "a" * 330 + "@example.com"
    assert (await _sign_in(client)).status_code == 401


async def test_discovery_issuer_mismatch_is_config_error(idp):
    orig = idp.handler

    def handler(request):
        r = orig(request)
        if request.url.path.endswith("openid-configuration"):
            doc = json.loads(r.content)
            doc["issuer"] = "https://other.example.com"
            return httpx.Response(200, json=doc)
        return r

    oidc.reset()
    oidc._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    with pytest.raises(oidc.OIDCConfigError):
        await oidc.get_discovery()
