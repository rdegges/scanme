import hashlib
import hmac
import secrets
import uuid
from datetime import UTC, datetime, timedelta

import jwt

from app.config import settings


def now() -> datetime:
    return datetime.now(UTC)


# --- OTP ---
def generate_otp() -> str:
    return f"{secrets.randbelow(1_000_000):06d}"


def hash_otp(code: str) -> str:
    """HMAC the short code with the server secret so a DB leak isn't offline-brute-forceable."""
    return hmac.new(settings.jwt_secret.encode(), code.encode(), hashlib.sha256).hexdigest()


def verify_otp(code: str, code_hash: str) -> bool:
    return hmac.compare_digest(hash_otp(code), code_hash)


# --- refresh tokens (opaque, stored hashed) ---
def generate_refresh_token() -> str:
    return secrets.token_urlsafe(48)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


# --- access JWT ---
def mint_access_token(user_id: uuid.UUID, generation: int = 0) -> tuple[str, int]:
    """The token carries identity and the account's auth generation, nothing else. Role and
    enabled/disabled state are read from the user row on every request, so a change takes
    effect immediately; the generation lets a deactivation or account-wide logout refuse
    tokens minted earlier even after the account is restored."""
    issued = now()
    expires = issued + timedelta(seconds=settings.access_token_ttl_seconds)
    payload = {
        "sub": str(user_id),
        "type": "access",
        "gen": generation,
        "iat": int(issued.timestamp()),
        "exp": int(expires.timestamp()),
    }
    token = jwt.encode(payload, settings.jwt_secret, algorithm=settings.jwt_algorithm)
    return token, settings.access_token_ttl_seconds


def decode_access_token(token: str) -> dict:
    return jwt.decode(token, settings.jwt_secret, algorithms=[settings.jwt_algorithm])
