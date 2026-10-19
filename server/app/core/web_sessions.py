"""Opaque browser credentials, encrypted short-lived proofs, and bounded expiry."""

import base64
import hashlib
import hmac
import json
from datetime import timedelta
from urllib.parse import urlsplit

from cryptography.fernet import Fernet
from fastapi import HTTPException
from sqlalchemy import delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, settings
from app.core import oidc, security
from app.models import User, WebAuthTransaction, WebSession

TRANSACTION_TTL = 600
IDLE_TTL = 30 * 60
ABSOLUTE_TTL = 12 * 60 * 60
SESSION_COOKIE = "scanme_admin"
TRANSACTION_COOKIE = "scanme_admin_auth"


def configuration_problems(s: Settings) -> list[str]:
    if not s.admin_portal_enabled:
        return []
    problems = []
    try:
        url = urlsplit(s.admin_base_url)
        local = url.hostname in {"localhost", "127.0.0.1", "::1"}
        if (
            not url.hostname
            or url.username
            or url.password
            or url.query
            or url.fragment
            or url.path
            or url.scheme not in {"http", "https"}
            or (
                url.scheme != "https"
                and (not local or s.environment not in {"development", "test"})
            )
        ):
            raise ValueError
        _ = url.port
    except ValueError:
        problems.append("ADMIN_BASE_URL must be an HTTPS origin (local HTTP is development-only)")
    if s.web_oidc_client_id or s.web_oidc_redirect_uri or s.web_oidc_client_secret:
        if not s.web_oidc_enabled:
            problems.append("web OIDC needs OIDC_ISSUER and WEB_OIDC_CLIENT_ID")
        if s.web_oidc_redirect_uri != s.admin_base_url + "/admin/auth/oidc/callback":
            problems.append(
                "WEB_OIDC_REDIRECT_URI must exactly match the configured admin callback"
            )
    method = s.web_oidc_token_auth_method
    if method not in {"none", "client_secret_basic", "client_secret_post"}:
        problems.append("invalid WEB_OIDC_TOKEN_AUTH_METHOD")
    elif (method != "none") != bool(s.web_oidc_client_secret):
        problems.append("web OIDC client secret and token authentication method must agree")
    if not (s.email_otp_enabled or s.web_oidc_enabled):
        problems.append("portal needs an enabled email or browser OIDC sign-in method")
    return problems


def oidc_client() -> oidc.ClientConfig:
    return oidc.ClientConfig(
        settings.web_oidc_client_id,
        settings.web_oidc_redirect_uri,
        settings.web_oidc_client_id,
        settings.web_oidc_client_secret,
        settings.web_oidc_token_auth_method,
    )


async def web_discovery() -> oidc.Discovery:
    discovery = await oidc.get_discovery()
    for endpoint in (
        discovery.authorization_endpoint,
        discovery.token_endpoint,
        discovery.jwks_uri,
        discovery.userinfo_endpoint,
    ):
        try:
            url = urlsplit(endpoint)
            local_http = (
                settings.environment in {"development", "test"}
                and url.scheme == "http"
                and url.hostname in {"localhost", "127.0.0.1", "::1"}
            )
            if (
                not url.hostname
                or url.username
                or url.password
                or url.fragment
                or any(ord(character) < 33 for character in endpoint)
                or (url.scheme != "https" and not local_http)
            ):
                raise ValueError
            _ = url.port
        except ValueError as exc:
            raise oidc.OIDCConfigError("browser identity endpoints must use HTTPS") from exc
    return discovery


def csrf_token(secret: str) -> str:
    return hmac.new(
        settings.jwt_secret.encode(), b"admin-csrf\0" + secret.encode(), hashlib.sha256
    ).hexdigest()


def _cipher() -> Fernet:
    key = hmac.new(
        settings.jwt_secret.encode(), b"admin-auth-encryption-v1", hashlib.sha256
    ).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def protect_payload(payload: dict) -> str:
    return _cipher().encrypt(json.dumps(payload).encode()).decode()


def read_payload(transaction: WebAuthTransaction) -> dict:
    return json.loads(
        _cipher().decrypt(transaction.encrypted_payload.encode(), ttl=TRANSACTION_TTL)
    )


async def create_transaction(db: AsyncSession, payload: str | None = None) -> str:
    # Every anonymous sign-in page view creates a row, so purge expired ones here (as OTP
    # requests do) instead of relying only on the bounded worker sweep to keep up.
    await db.execute(
        delete(WebAuthTransaction).where(WebAuthTransaction.expires_at <= security.now())
    )
    secret = security.generate_refresh_token()
    db.add(
        WebAuthTransaction(
            token_hash=security.hash_token(secret),
            purpose="login",
            encrypted_payload=payload,
            expires_at=security.now() + timedelta(seconds=TRANSACTION_TTL),
        )
    )
    await db.flush()
    return secret


async def take_pending_email(db: AsyncSession, secret: str) -> str | None:
    """Detach the email proof from this browser's live sign-in transaction so the next one can
    carry it. Going back to the sign-in page rotates the transaction (and its CSRF token); the
    code that was already sent must survive that, or the resend throttle strands the person.
    A carried proof sits on a "login" row, so it also survives reloads of the sign-in page."""
    if not secret or len(secret) > 128:
        return None
    row = (
        await db.execute(
            select(WebAuthTransaction).where(
                WebAuthTransaction.token_hash == security.hash_token(secret),
                WebAuthTransaction.purpose.in_(("email", "login")),
                WebAuthTransaction.encrypted_payload.is_not(None),
                WebAuthTransaction.expires_at > security.now(),
            )
        )
    ).scalar_one_or_none()
    if row is None:
        return None
    payload = row.encrypted_payload
    await db.delete(row)
    return payload


async def get_transaction(
    db: AsyncSession, secret: str, purpose: str | tuple[str, ...]
) -> WebAuthTransaction:
    purposes = (purpose,) if isinstance(purpose, str) else purpose
    if not secret or len(secret) > 128:
        raise HTTPException(400, "Sign-in expired. Start again.")
    row = (
        await db.execute(
            select(WebAuthTransaction)
            .where(WebAuthTransaction.token_hash == security.hash_token(secret))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if row is None or row.purpose not in purposes or row.expires_at <= security.now():
        raise HTTPException(400, "Sign-in expired. Start again.")
    return row


async def issue_session(db: AsyncSession, user_id, previous_secret: str = "") -> str | None:
    # Same lock as offboarding/account-wide logout. Read columns fresh, never stale ORM state.
    user = (
        await db.execute(
            select(User)
            .where(User.id == user_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    if user.disabled_at is not None or user.role not in {"owner", "admin"}:
        return None
    now = security.now()
    # The browser is replacing its cookie, so whatever session that cookie named is over —
    # including another account's, when someone signs in over a colleague's session on a
    # shared machine. Otherwise the old secret would stay valid for its full 12-hour lifetime.
    if previous_secret:
        previous = (
            await db.execute(
                select(WebSession)
                .where(WebSession.token_hash == security.hash_token(previous_secret))
                .with_for_update()
            )
        ).scalar_one_or_none()
        if previous is not None:
            previous.revoked_at = now
    secret = security.generate_refresh_token()
    db.add(
        WebSession(
            user_id=user.id,
            token_hash=security.hash_token(secret),
            idle_expires_at=now + timedelta(seconds=IDLE_TTL),
            absolute_expires_at=now + timedelta(seconds=ABSOLUTE_TTL),
        )
    )
    await db.flush()
    return secret


async def current_session(db: AsyncSession, secret: str) -> tuple[WebSession, User]:
    if not secret or len(secret) > 128:
        raise HTTPException(401, "Sign in to continue.")
    token_hash = security.hash_token(secret)
    user_id = (
        await db.execute(select(WebSession.user_id).where(WebSession.token_hash == token_hash))
    ).scalar_one_or_none()
    if user_id is None:
        raise HTTPException(401, "Your session ended. Sign in again.")
    # User -> session ordering matches issuance and account revocation.
    user = (
        await db.execute(
            select(User)
            .where(User.id == user_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    row = (
        await db.execute(
            select(WebSession)
            .where(WebSession.token_hash == token_hash)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    now = security.now()
    if (
        row is None
        or user is None
        or row.revoked_at is not None
        or row.idle_expires_at <= now
        or row.absolute_expires_at <= now
    ):
        raise HTTPException(401, "Your session ended. Sign in again.")
    if user.disabled_at is not None or user.role not in {"owner", "admin"}:
        raise HTTPException(403, "Access denied. Contact your company owner for management access.")
    row.idle_expires_at = min(now + timedelta(seconds=IDLE_TTL), row.absolute_expires_at)
    return row, user


async def signed_in_manager(db: AsyncSession, secret: str) -> User | None:
    """The owner or admin a live browser session belongs to, for page chrome only (an error
    page's navigation). Unlike current_session it locks nothing and does not extend the
    session, so it never grants access: every route still calls current_session."""
    if not secret or len(secret) > 128:
        return None
    now = security.now()
    return (
        await db.execute(
            select(User)
            .join(WebSession, WebSession.user_id == User.id)
            .where(
                WebSession.token_hash == security.hash_token(secret),
                WebSession.revoked_at.is_(None),
                WebSession.idle_expires_at > now,
                WebSession.absolute_expires_at > now,
                User.disabled_at.is_(None),
                User.role.in_(("owner", "admin")),
            )
        )
    ).scalar_one_or_none()


async def expire_browser_credentials(db: AsyncSession, batch_size: int = 200) -> int:
    """Remove at most two batches per sweep; expiry enforcement never depends on this job."""
    now = security.now()
    total = 0
    for model, predicate, order in (
        (WebAuthTransaction, WebAuthTransaction.expires_at <= now, WebAuthTransaction.expires_at),
        (
            WebSession,
            or_(
                WebSession.idle_expires_at <= now,
                WebSession.absolute_expires_at <= now,
                WebSession.revoked_at.is_not(None),
            ),
            WebSession.idle_expires_at,
        ),
    ):
        ids = select(model.id).where(predicate).order_by(order).limit(batch_size)
        ids = ids.with_for_update(skip_locked=True)
        result = await db.execute(delete(model).where(model.id.in_(ids)))
        total += result.rowcount
    return total
