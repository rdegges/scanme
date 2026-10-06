"""Access-token verification against hostile tokens, at the PyJWT seam and at the API.

The happy-path suites only ever present tokens the server minted. These pin what
`decode_access_token` and `get_current_user` must refuse, so a PyJWT upgrade (or a change to
`jwt_algorithm`) that loosens verification fails here instead of in production. Every refusal
at the API must be a 401, never a 500 and never a 200.
"""

import base64
import json
import uuid
import warnings
from datetime import UTC, datetime, timedelta

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from app.config import settings
from app.core.security import decode_access_token, mint_access_token
from tests.helpers import auth, otp_login

_B64URL = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _claims(sub: str, **overrides) -> dict:
    issued = datetime.now(UTC)
    claims = {
        "sub": sub,
        "type": "access",
        "gen": 0,
        "iat": int(issued.timestamp()),
        "exp": int((issued + timedelta(minutes=5)).timestamp()),
    }
    claims.update(overrides)
    return claims


def _sign(claims: dict, key=None, algorithm: str | None = None) -> str:
    return jwt.encode(
        claims,
        settings.jwt_secret if key is None else key,
        algorithm=algorithm or settings.jwt_algorithm,
    )


def _wrong_secret(sub: str) -> str:
    return _sign(_claims(sub), key="not-the-server-secret-not-the-server-secret")


def _alg_none(sub: str) -> str:
    header = _b64(json.dumps({"alg": "none", "typ": "JWT"}).encode())
    payload = _b64(json.dumps(_claims(sub)).encode())
    return f"{header}.{payload}."


def _other_hmac_alg(sub: str) -> str:
    # Same secret, an algorithm outside the allowlist: must be refused, not negotiated.
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", jwt.InsecureKeyLengthWarning)  # short key is the point
        return _sign(_claims(sub), algorithm="HS512")


def _rs256(sub: str) -> str:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    return _sign(_claims(sub), key=pem, algorithm="RS256")


def _expired(sub: str) -> str:
    past = datetime.now(UTC) - timedelta(hours=1)
    return _sign(
        _claims(sub, iat=int(past.timestamp()), exp=int((past + timedelta(minutes=5)).timestamp()))
    )


def _tampered_payload(sub: str) -> str:
    # Re-encode the payload with an elevated claim but keep the original signature.
    header, _, signature = _sign(_claims(sub)).split(".")
    forged = _b64(json.dumps(_claims(sub, role="owner")).encode())
    return f"{header}.{forged}.{signature}"


def _flipped_signature_byte(sub: str) -> str:
    header, payload, signature = _sign(_claims(sub)).split(".")
    raw = bytearray(base64.urlsafe_b64decode(signature + "=" * (-len(signature) % 4)))
    raw[0] ^= 0x01
    return f"{header}.{payload}.{_b64(bytes(raw))}"


def _respell_signature(token: str) -> str:
    """Same signature bytes, different text: an HS256 MAC is 32 bytes, so the last of its
    43 base64url characters carries two unused bits. Flipping one keeps the decoded bytes
    identical. PyJWT >= 2.15 refuses the non-canonical form; 2.13 accepted it, so one token
    verified under several spellings."""
    signing_input, signature = token.rsplit(".", 1)
    assert len(signature) == 43
    last = _B64URL[_B64URL.index(signature[-1]) ^ 0x01]
    return f"{signing_input}.{signature[:-1]}{last}"


def _non_canonical_signature(sub: str) -> str:
    return _respell_signature(_sign(_claims(sub)))


def _junk_segments(sub: str) -> str:
    return "!!!!.!!!!.!!!!"


def _exp_not_an_integer(sub: str) -> str:
    # Correctly signed, but the claim has a JSON shape int() cannot take.
    return _sign(_claims(sub, exp=[9999999999]))


def _nbf_not_an_integer(sub: str) -> str:
    return _sign(_claims(sub, nbf={"at": 0}))


def _wrong_type(sub: str) -> str:
    # Correctly signed and unexpired, but not an access token.
    return _sign(_claims(sub, type="refresh"))


# Refused by PyJWT itself.
HOSTILE = {
    "wrong_secret": _wrong_secret,
    "alg_none": _alg_none,
    "other_hmac_alg": _other_hmac_alg,
    "rs256": _rs256,
    "expired": _expired,
    "tampered_payload": _tampered_payload,
    "flipped_signature_byte": _flipped_signature_byte,
    "non_canonical_signature": _non_canonical_signature,
    "junk_segments": _junk_segments,
    "exp_not_an_integer": _exp_not_an_integer,
    "nbf_not_an_integer": _nbf_not_an_integer,
}
# Plus one PyJWT accepts and get_current_user must refuse.
HOSTILE_AT_API = {**HOSTILE, "wrong_type": _wrong_type}


# --- the PyJWT seam ------------------------------------------------------------------------ #


def test_minted_token_round_trips():
    user_id = uuid.uuid4()
    token, ttl = mint_access_token(user_id, generation=3)
    claims = decode_access_token(token)
    assert claims["sub"] == str(user_id)
    assert claims["type"] == "access"
    assert claims["gen"] == 3
    assert claims["exp"] - claims["iat"] == ttl


@pytest.mark.parametrize("make", HOSTILE.values(), ids=HOSTILE.keys())
def test_decode_refuses_with_a_pyjwt_error(make):
    # A PyJWTError, not a bare TypeError/ValueError: callers that catch only PyJWTError
    # (the OIDC path does) would otherwise surface a 500.
    with pytest.raises(jwt.PyJWTError):
        decode_access_token(make(str(uuid.uuid4())))


def test_non_canonical_signature_decodes_to_the_same_bytes():
    # Guards the fixture: if the respelling stopped yielding an identical MAC, the refusal
    # above would be an ordinary bad-signature refusal and prove nothing about canonical form.
    token = _sign(_claims("x"))
    variant = _respell_signature(token)

    def mac(t: str) -> bytes:
        s = t.rsplit(".", 1)[1]
        return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))

    assert variant != token
    assert mac(variant) == mac(token)


# --- the API seam -------------------------------------------------------------------------- #


async def test_valid_token_is_accepted(client):
    tokens = await otp_login(client, "verify-ok@example.com")
    r = await client.get("/v1/me", headers=auth(tokens["access_token"]))
    assert r.status_code == 200, r.text


@pytest.mark.parametrize("name", HOSTILE_AT_API.keys())
async def test_hostile_token_for_a_real_user_is_401(client, name):
    tokens = await otp_login(client, f"verify-{name.replace('_', '-')}@example.com")
    me = await client.get("/v1/me", headers=auth(tokens["access_token"]))
    sub = me.json()["id"]
    r = await client.get("/v1/me", headers=auth(HOSTILE_AT_API[name](sub)))
    assert r.status_code == 401, r.text
    assert r.json()["detail"] == "invalid or expired token"
