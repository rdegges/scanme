import asyncio
import uuid
from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core import security
from app.core.apple import AppleAuthError, verify_identity_token
from app.core.email import get_email_provider
from app.database import get_db
from app.deps import CurrentUser, get_current_user
from app.models import AuthRequest, Membership, RefreshToken, User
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


async def _active_membership(
    db: AsyncSession, user_id: uuid.UUID
) -> tuple[uuid.UUID | None, str | None]:
    row = (
        await db.execute(
            select(Membership)
            .where(Membership.user_id == user_id)
            .order_by(Membership.created_at.asc())
            .limit(1)
        )
    ).scalar_one_or_none()
    return (row.team_id, row.role) if row else (None, None)


async def _role_for_tenant(
    db: AsyncSession, user_id: uuid.UUID, tenant_id: uuid.UUID
) -> str | None:
    return (
        await db.execute(
            select(Membership.role).where(
                Membership.user_id == user_id, Membership.team_id == tenant_id
            )
        )
    ).scalar_one_or_none()


async def issue_tokens(
    db: AsyncSession,
    user: User,
    tenant_id: uuid.UUID | None,
    role: str | None,
    device_id: str | None,
) -> TokenResponse:
    access, expires_in = security.mint_access_token(user.id, tenant_id, role)
    raw_refresh = security.generate_refresh_token()
    db.add(
        RefreshToken(
            user_id=user.id,
            token_hash=security.hash_token(raw_refresh),
            device_id=device_id,
            tenant_id=tenant_id,
            expires_at=security.now() + timedelta(seconds=settings.refresh_token_ttl_seconds),
        )
    )
    await db.flush()
    return TokenResponse(access_token=access, refresh_token=raw_refresh, expires_in=expires_in)


@router.post("/email/start", response_model=EmailStartResponse)
async def email_start(body: EmailStartRequest, db: AsyncSession = Depends(get_db)):
    code = security.generate_otp()
    req = AuthRequest(
        email=str(body.email).lower(),
        tenant_hint=body.tenant_hint,
        code_hash=security.hash_otp(code),
        expires_at=security.now() + timedelta(seconds=settings.otp_ttl_seconds),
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
    user = (await db.execute(select(User).where(User.email == email))).scalar_one_or_none()
    if user is None:
        user = User(email=email, full_name=email.split("@")[0])
        db.add(user)
        await db.flush()

    tenant_id, role = await _active_membership(db, user.id)
    return await issue_tokens(db, user, tenant_id, role, body.device_id)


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

    user = (await db.execute(select(User).where(User.apple_sub == apple_sub))).scalar_one_or_none()
    if user is None and email:
        user = (await db.execute(select(User).where(User.email == email))).scalar_one_or_none()
    if user is None:
        if not email:
            # Apple omits email after the first auth; without a prior record we can't proceed.
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, "first Apple sign-in must include email"
            )
        user = User(email=email, apple_sub=apple_sub, full_name=full_name or email.split("@")[0])
        db.add(user)
        await db.flush()
    else:
        if user.apple_sub is None:
            user.apple_sub = apple_sub
        if full_name and not user.full_name:
            user.full_name = full_name

    tenant_id, role = await _active_membership(db, user.id)
    return await issue_tokens(db, user, tenant_id, role, body.device_id)


@router.post("/refresh", response_model=TokenResponse)
async def refresh(body: RefreshRequest, db: AsyncSession = Depends(get_db)):
    token_hash = security.hash_token(body.refresh_token)
    row = (
        await db.execute(select(RefreshToken).where(RefreshToken.token_hash == token_hash))
    ).scalar_one_or_none()
    now = security.now()
    if row is None or row.revoked_at is not None or row.expires_at < now:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid refresh token")

    user = (await db.execute(select(User).where(User.id == row.user_id))).scalar_one()
    # Re-validate membership on every refresh: a member removed from the org must lose
    # tenant access immediately, not keep it for the access-token lifetime.
    if row.tenant_id is not None:
        role = await _role_for_tenant(db, user.id, row.tenant_id)
        tenant_id = row.tenant_id if role is not None else None
    else:
        tenant_id, role = None, None

    # v1 uses stable, revocable, expiring refresh tokens (no per-use rotation). This meets
    # the offline-flush requirement (concurrent refresh never mutually invalidates) WITHOUT
    # the fan-out of re-minting a fresh 60-day token on every grace-window replay. Single-use
    # rotation with reuse-detection + family revocation is a tracked M1 hardening item.
    access, expires_in = security.mint_access_token(user.id, tenant_id, role)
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
