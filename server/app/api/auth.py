import asyncio
from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core import security
from app.core.apple import AppleAuthError, verify_identity_token
from app.core.email import get_email_provider
from app.database import get_db
from app.deps import CurrentUser, get_current_user
from app.models import AuthRequest, RefreshToken, User
from app.schemas import (
    AppleAuthRequest,
    EmailStartRequest,
    EmailStartResponse,
    EmailVerifyRequest,
    LogoutRequest,
    RefreshRequest,
    TokenResponse,
)

router = APIRouter(prefix="/auth", tags=["auth"])


async def issue_tokens(db: AsyncSession, user: User, device_id: str | None) -> TokenResponse:
    access, expires_in = security.mint_access_token(user.id, user.role)
    raw_refresh = security.generate_refresh_token()
    db.add(
        RefreshToken(
            user_id=user.id,
            token_hash=security.hash_token(raw_refresh),
            device_id=device_id,
            expires_at=security.now() + timedelta(seconds=settings.refresh_token_ttl_seconds),
        )
    )
    await db.flush()
    return TokenResponse(access_token=access, refresh_token=raw_refresh, expires_in=expires_in)


def _email_allowed(email: str) -> bool:
    """Gate sign-in to the company's email domain(s). Empty allowlist = open (dev only).

    In production an empty allowlist is a misconfiguration that would let anyone who can
    receive an OTP sign in — and the first user to authenticate becomes the owner. Fail closed
    with a clear error instead of silently granting an owner land-grab (B6)."""
    domains = [d.strip().lower() for d in settings.allowed_email_domains.split(",") if d.strip()]
    if not domains:
        if settings.is_production:
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "sign-in is not configured: set ALLOWED_EMAIL_DOMAINS",
            )
        return True
    return email.lower().rsplit("@", 1)[-1] in domains


async def _new_user_role(db: AsyncSession) -> str:
    """First user to authenticate owns the deployment; everyone after is a member.

    An xact-scoped advisory lock serializes concurrent first-signups so exactly one user can
    win the owner bootstrap (the lock is held until this request's transaction commits)."""
    await db.execute(text("SELECT pg_advisory_xact_lock(7723391)"))
    count = (await db.execute(select(func.count()).select_from(User))).scalar_one()
    return "owner" if count == 0 else "member"


@router.post("/email/start", response_model=EmailStartResponse)
async def email_start(body: EmailStartRequest, db: AsyncSession = Depends(get_db)):
    if not _email_allowed(str(body.email)):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "this email domain is not permitted")
    email = str(body.email).lower()
    now_ = security.now()
    # Opportunistically purge stale rows (expired or already consumed) so the table can't grow
    # unbounded from OTP traffic (B7).
    await db.execute(
        delete(AuthRequest).where(
            (AuthRequest.expires_at < now_) | (AuthRequest.consumed_at.is_not(None))
        )
    )
    # Throttle: if an unconsumed code was just issued for this email, don't send another —
    # blocks email bombing (B7).
    recent = (
        await db.execute(
            select(AuthRequest.id).where(
                AuthRequest.email == email,
                AuthRequest.consumed_at.is_(None),
                AuthRequest.created_at
                > now_ - timedelta(seconds=settings.otp_resend_interval_seconds),
            )
        )
    ).first()
    if recent is not None:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "an OTP was recently sent to this email; wait before requesting another",
        )
    code = security.generate_otp()
    req = AuthRequest(
        email=email,
        code_hash=security.hash_otp(code),
        expires_at=now_ + timedelta(seconds=settings.otp_ttl_seconds),
    )
    db.add(req)
    await db.flush()
    await get_email_provider().send_otp(req.email, code)
    return EmailStartResponse(auth_request_id=req.id)


@router.post("/email/verify", response_model=TokenResponse)
async def email_verify(body: EmailVerifyRequest, db: AsyncSession = Depends(get_db)):
    # Lock the row so concurrent verify attempts serialize and the attempt cap can't be
    # raced past (each parallel guess would otherwise read the same stale `attempts`).
    req = (
        await db.execute(
            select(AuthRequest).where(AuthRequest.id == body.auth_request_id).with_for_update()
        )
    ).scalar_one_or_none()
    if req is None or req.consumed_at is not None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "invalid or used code request")
    if req.expires_at < security.now():
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "code expired")
    if req.attempts >= settings.otp_max_attempts:
        req.consumed_at = security.now()
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "too many attempts")

    if not security.verify_otp(body.code, req.code_hash):
        req.attempts += 1
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "incorrect code")

    req.consumed_at = security.now()
    email = req.email.lower()
    # Defense in depth: re-check the allowlist at verify (the policy may have tightened after
    # this OTP was issued). email_start already gates, so this only matters for that window.
    if not _email_allowed(email):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "this email domain is not permitted")
    user = (await db.execute(select(User).where(User.email == email))).scalar_one_or_none()
    if user is None:
        user = User(email=email, full_name=email.split("@")[0], role=await _new_user_role(db))
        db.add(user)
        await db.flush()

    return await issue_tokens(db, user, body.device_id)


@router.post("/apple", response_model=TokenResponse)
async def apple_auth(body: AppleAuthRequest, db: AsyncSession = Depends(get_db)):
    try:
        # PyJWKClient does synchronous network I/O (JWKS fetch); keep it off the event loop.
        claims = await asyncio.to_thread(verify_identity_token, body.identity_token, body.raw_nonce)
    except AppleAuthError as exc:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, str(exc)) from exc

    apple_sub = claims["sub"]
    # Only trust a verified email for account lookup/creation (prevents linking to an
    # account via an unverified address). Apple sends email_verified as bool or "true".
    email_verified = str(claims.get("email_verified", "false")).lower() == "true"
    email = (claims.get("email") or "").lower() or None
    if not email_verified:
        email = None
    full_name = claims.get("name")

    if email and not _email_allowed(email):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "this email domain is not permitted")

    user = (await db.execute(select(User).where(User.apple_sub == apple_sub))).scalar_one_or_none()
    if user is None and email:
        user = (await db.execute(select(User).where(User.email == email))).scalar_one_or_none()
    if user is None:
        if not email:
            # Apple omits email after the first auth; without a prior record we can't proceed.
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, "first Apple sign-in must include email"
            )
        user = User(
            email=email,
            apple_sub=apple_sub,
            full_name=full_name or email.split("@")[0],
            role=await _new_user_role(db),
        )
        db.add(user)
        await db.flush()
    else:
        if user.apple_sub is None:
            user.apple_sub = apple_sub
        if full_name and not user.full_name:
            user.full_name = full_name

    return await issue_tokens(db, user, body.device_id)


@router.post("/refresh", response_model=TokenResponse)
async def refresh(body: RefreshRequest, db: AsyncSession = Depends(get_db)):
    token_hash = security.hash_token(body.refresh_token)
    row = (
        await db.execute(select(RefreshToken).where(RefreshToken.token_hash == token_hash))
    ).scalar_one_or_none()
    now = security.now()
    if row is None or row.revoked_at is not None or row.expires_at < now:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid refresh token")

    user = (await db.execute(select(User).where(User.id == row.user_id))).scalar_one_or_none()
    # A user deleted out-of-band must lose access immediately, not keep it for the
    # access-token lifetime. Re-read the role each refresh so a role change takes effect.
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "user no longer exists")

    # v1 uses stable, revocable, expiring refresh tokens (no per-use rotation). This meets
    # the offline-flush requirement (concurrent refresh never mutually invalidates) WITHOUT
    # the fan-out of re-minting a fresh 60-day token on every grace-window replay. Single-use
    # rotation with reuse-detection + family revocation is a tracked hardening item.
    access, expires_in = security.mint_access_token(user.id, user.role)
    return TokenResponse(
        access_token=access, refresh_token=body.refresh_token, expires_in=expires_in
    )


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(
    body: LogoutRequest,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    now = security.now()
    if body.all_devices:
        rows = (
            await db.execute(
                select(RefreshToken).where(
                    RefreshToken.user_id == user.id, RefreshToken.revoked_at.is_(None)
                )
            )
        ).scalars()
        for r in rows:
            r.revoked_at = now
    elif body.refresh_token:
        row = (
            await db.execute(
                select(RefreshToken).where(
                    RefreshToken.token_hash == security.hash_token(body.refresh_token)
                )
            )
        ).scalar_one_or_none()
        if row and row.user_id == user.id:
            row.revoked_at = now
