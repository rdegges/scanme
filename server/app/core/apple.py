import hashlib

import jwt
from jwt import PyJWKClient

from app.config import settings


class AppleAuthError(Exception):
    pass


# PyJWKClient fetches + caches Apple's JWKS and selects the signing key by `kid`.
_jwk_client = PyJWKClient(settings.apple_jwks_url)


def verify_identity_token(identity_token: str, raw_nonce: str) -> dict:
    """Verify a Sign in with Apple identity token via the native nonce round-trip (§6/§18).

    Validates the RS256 signature against Apple's JWKS, checks iss/aud/exp, and
    confirms SHA-256(raw_nonce) matches the token's `nonce` claim. Returns the claims
    (`sub` is the stable user id; `email`/name present only on first authorization).
    """
    try:
        signing_key = _jwk_client.get_signing_key_from_jwt(identity_token)
        claims = jwt.decode(
            identity_token,
            signing_key.key,
            algorithms=["RS256"],
            audience=settings.apple_bundle_id,
            issuer=settings.apple_issuer,
            options={"require": ["exp", "iss", "aud", "sub"]},
        )
    except Exception as exc:  # noqa: BLE001 - surface as a single auth error
        raise AppleAuthError(f"invalid Apple identity token: {exc}") from exc

    expected_nonce = hashlib.sha256(raw_nonce.encode()).hexdigest()
    if claims.get("nonce") != expected_nonce:
        raise AppleAuthError("nonce mismatch")
    return claims
