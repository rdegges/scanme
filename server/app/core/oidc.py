"""OpenID Connect sign-in (Okta, Entra ID, Google Workspace, any spec-compliant IdP).

The app runs the authorization-code + PKCE flow in a system browser sheet and hands the
resulting `code` + `code_verifier` to the server. The server does the code exchange, checks
the id_token against the IdP's published keys, reads the profile from `/userinfo`, and mints
the ordinary scanme session. The IdP's own tokens live in memory for one request only.

Everything about the IdP comes from `OIDC_ISSUER`'s discovery document, cached for an hour,
so the deployment configures one URL and one client id.
"""

from __future__ import annotations

import asyncio
import hmac
import time
from dataclasses import dataclass
from urllib.parse import quote

import httpx
import jwt
from email_validator import EmailNotValidError, validate_email

from app.config import settings

_HTTP_TIMEOUT = httpx.Timeout(10.0)
_CLOCK_SKEW_SECONDS = 60
_DISCOVERY_TTL_SECONDS = 3600
SCOPES = ("openid", "profile", "email")
# Upstream bodies are parsed defensively: a spec-compliant IdP never sends these shapes, but a
# misconfigured issuer URL (a login page, an empty list) must be a 503/401, never a 500.
_PARSE_ERRORS = (ValueError, KeyError, TypeError, AttributeError)


class OIDCConfigError(Exception):
    """The IdP cannot be reached or its discovery document is unusable (a 503, not a 401)."""


class OIDCAuthError(Exception):
    """The sign-in attempt itself failed: bad code, bad token, unusable profile."""


@dataclass(frozen=True)
class Discovery:
    issuer: str
    authorization_endpoint: str
    token_endpoint: str
    jwks_uri: str
    userinfo_endpoint: str


@dataclass(frozen=True)
class ClientConfig:
    client_id: str
    redirect_uri: str
    audience: str
    client_secret: str = ""
    token_auth_method: str = "none"


def native_client() -> ClientConfig:
    return ClientConfig(
        settings.oidc_client_id, settings.oidc_redirect_uri, settings.oidc_client_id
    )


@dataclass(frozen=True)
class Identity:
    subject: str
    """`<issuer>#<sub>`: a `sub` is only unique within its issuer, so the stored identity
    carries both. Changing OIDC_ISSUER therefore never matches a previous provider's users."""
    email: str
    name: str | None


_client: httpx.AsyncClient | None = None
_discovery: tuple[float, Discovery] | None = None
_jwks: tuple[float, dict[str, dict]] | None = None  # (fetched_at, kid -> JWK)
_refresh_lock: asyncio.Lock | None = None  # single-flight for discovery/JWKS refetches


def _http() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(timeout=_HTTP_TIMEOUT)
    return _client


def reset() -> None:
    """Drop cached discovery/keys and the HTTP client (tests, and a future admin reload)."""
    global _client, _discovery, _jwks, _refresh_lock
    _client = None
    _discovery = None
    _jwks = None
    _refresh_lock = None


def _lock() -> asyncio.Lock:
    global _refresh_lock
    if _refresh_lock is None:
        _refresh_lock = asyncio.Lock()
    return _refresh_lock


def _str(doc: dict, key: str) -> str:
    v = doc[key]
    if not isinstance(v, str) or not v:
        raise ValueError(f"{key} is not a string")
    return v


async def get_discovery() -> Discovery:
    global _discovery
    now = time.monotonic()
    if _discovery is not None and now - _discovery[0] < _DISCOVERY_TTL_SECONDS:
        return _discovery[1]
    async with _lock():
        if _discovery is not None and now - _discovery[0] < _DISCOVERY_TTL_SECONDS:
            return _discovery[1]  # another request refreshed while we waited
        issuer = settings.oidc_issuer.rstrip("/")
        url = f"{issuer}/.well-known/openid-configuration"
        try:
            r = await _http().get(url)
            r.raise_for_status()
            doc = r.json()
            disc = Discovery(
                issuer=_str(doc, "issuer"),
                authorization_endpoint=_str(doc, "authorization_endpoint"),
                token_endpoint=_str(doc, "token_endpoint"),
                jwks_uri=_str(doc, "jwks_uri"),
                userinfo_endpoint=_str(doc, "userinfo_endpoint"),
            )
        except (httpx.HTTPError, *_PARSE_ERRORS) as exc:
            if _discovery is not None:
                # The IdP is unreachable but we have served this document before: keep the
                # sign-in screen up on the last-good copy rather than fail every request.
                return _discovery[1]
            raise OIDCConfigError(f"OIDC discovery failed: {exc}") from exc
        # OpenID Connect Discovery 1.0 §4.3: the document's issuer must match the one we asked for.
        if disc.issuer.rstrip("/") != issuer:
            raise OIDCConfigError("OIDC discovery document issuer does not match OIDC_ISSUER")
        _discovery = (time.monotonic(), disc)
        return disc


async def _fetch_jwks(jwks_uri: str) -> dict[str, dict]:
    global _jwks
    async with _lock():
        try:
            r = await _http().get(jwks_uri)
            r.raise_for_status()
            keys = r.json()["keys"]
            by_kid = {
                k["kid"]: k for k in keys if isinstance(k, dict) and isinstance(k.get("kid"), str)
            }
        except (httpx.HTTPError, *_PARSE_ERRORS) as exc:
            raise OIDCConfigError(f"OIDC JWKS fetch failed: {exc}") from exc
        _jwks = (time.monotonic(), by_kid)
        return by_kid


async def _key_for(token: str, disc: Discovery) -> jwt.PyJWK:
    try:
        kid = jwt.get_unverified_header(token).get("kid")
    except jwt.PyJWTError as exc:
        raise OIDCAuthError("id_token is not a JWT") from exc
    if not kid:
        raise OIDCAuthError("id_token has no kid")
    # Keys age out on the same schedule as discovery so a key the IdP has withdrawn stops
    # being trusted within the hour, not only when some other token misses the cache.
    fresh = _jwks is not None and time.monotonic() - _jwks[0] < _DISCOVERY_TTL_SECONDS
    keys = _jwks[1] if fresh and _jwks is not None else await _fetch_jwks(disc.jwks_uri)
    if kid not in keys:
        # Key rotation: refetch once before giving up.
        keys = await _fetch_jwks(disc.jwks_uri)
    if kid not in keys:
        raise OIDCAuthError("id_token signed by an unknown key")
    try:
        return jwt.PyJWK.from_dict(keys[kid])
    except (jwt.PyJWTError, *_PARSE_ERRORS) as exc:
        raise OIDCAuthError("id_token signing key is unusable") from exc


async def _exchange_code(
    disc: Discovery, code: str, code_verifier: str, client: ClientConfig
) -> dict:
    form = {
        "grant_type": "authorization_code",
        "code": code,
        "code_verifier": code_verifier,
        "redirect_uri": client.redirect_uri,
        "client_id": client.client_id,
    }
    auth = None
    if client.token_auth_method == "client_secret_basic":
        auth = httpx.BasicAuth(
            quote(client.client_id, safe=""), quote(client.client_secret, safe="")
        )
    elif client.token_auth_method == "client_secret_post":
        form["client_secret"] = client.client_secret
    elif client.token_auth_method != "none":
        raise OIDCConfigError("unsupported token endpoint authentication method")
    try:
        r = await _http().post(disc.token_endpoint, data=form, auth=auth)
    except httpx.HTTPError as exc:
        raise OIDCConfigError(f"OIDC token endpoint unreachable: {exc}") from exc
    if r.status_code >= 500:
        raise OIDCConfigError(f"OIDC token endpoint returned {r.status_code}")
    if r.status_code != 200:
        raise OIDCAuthError("authorization code was not accepted")
    try:
        body = r.json()
        id_token, access_token = body.get("id_token"), body.get("access_token")
        if not isinstance(id_token, str) or not isinstance(access_token, str):
            raise KeyError("id_token/access_token")
    except _PARSE_ERRORS as exc:
        raise OIDCAuthError("token response is missing id_token or access_token") from exc
    return body


async def _verify_id_token(
    disc: Discovery, id_token: str, client: ClientConfig, nonce: str | None
) -> dict:
    key = await _key_for(id_token, disc)
    try:
        claims = jwt.decode(
            id_token,
            key.key,
            algorithms=["RS256"],
            audience=client.audience,
            issuer=disc.issuer,
            leeway=_CLOCK_SKEW_SECONDS,
            options={"require": ["exp", "iat", "sub"]},
        )
    except jwt.PyJWTError as exc:
        raise OIDCAuthError(f"id_token rejected: {exc.__class__.__name__}") from exc
    # Core §3.1.3.7: with several audiences the authorized party must be this client.
    aud = claims.get("aud")
    azp = claims.get("azp")
    if isinstance(aud, list) and len(aud) > 1 and azp != client.client_id:
        raise OIDCAuthError("id_token authorized party is not this client")
    if azp is not None and azp != client.client_id:
        raise OIDCAuthError("id_token authorized party is not this client")
    if not isinstance(claims.get("sub"), str):
        raise OIDCAuthError("id_token sub is not a string")
    if nonce is not None:
        actual = claims.get("nonce")
        if not isinstance(actual, str) or not hmac.compare_digest(actual.encode(), nonce.encode()):
            raise OIDCAuthError("id_token nonce does not match this sign-in")
    return claims


async def _userinfo(disc: Discovery, access_token: str) -> dict:
    try:
        r = await _http().get(
            disc.userinfo_endpoint, headers={"Authorization": f"Bearer {access_token}"}
        )
    except httpx.HTTPError as exc:
        raise OIDCConfigError(f"OIDC userinfo unreachable: {exc}") from exc
    if r.status_code != 200:
        raise OIDCAuthError("userinfo request was not accepted")
    try:
        info = r.json()
    except ValueError as exc:
        raise OIDCAuthError("userinfo is not JSON") from exc
    if not isinstance(info, dict):
        raise OIDCAuthError("userinfo is not an object")
    return info


async def sign_in(
    code: str, code_verifier: str, *, client: ClientConfig | None = None, nonce: str | None = None
) -> Identity:
    """Complete the code flow and return a verified identity, or raise."""
    client = client or native_client()
    disc = await get_discovery()
    tokens = await _exchange_code(disc, code, code_verifier, client)
    claims = await _verify_id_token(disc, tokens["id_token"], client, nonce)
    # The code-flow id_token is thin on some IdPs (Okta omits email unless the org enables
    # it), so the profile comes from /userinfo. Its `sub` must be the token's `sub` (Core §5.3.2).
    info = await _userinfo(disc, tokens["access_token"])
    if info.get("sub") != claims["sub"]:
        raise OIDCAuthError("userinfo subject does not match id_token")
    # Email and its verification flag are read from the same source, so a verified flag in
    # one document can never vouch for an address that came from the other.
    source = info if isinstance(info.get("email"), str) and info["email"].strip() else claims
    email = source.get("email")
    if not isinstance(email, str) or not email.strip():
        raise OIDCAuthError("identity provider returned no email")
    try:
        email = validate_email(email.strip(), check_deliverability=False).normalized.lower()
    except EmailNotValidError as exc:
        raise OIDCAuthError("identity provider returned an invalid email") from exc
    verified = source.get("email_verified")
    # Absent means the provider does not assert verification (Entra ID's userinfo); anything
    # present must be exactly true.
    if verified is not None and verified is not True and str(verified).lower() != "true":
        raise OIDCAuthError("identity provider reports the email as unverified")
    name = info.get("name") or claims.get("name")
    return Identity(
        subject=f"{disc.issuer}#{claims['sub']}",
        email=email,
        name=name if isinstance(name, str) and name else None,
    )
