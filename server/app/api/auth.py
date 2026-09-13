from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core import oidc, security
from app.core.email import get_email_provider
from app.database import get_db
from app.deps import ACCOUNT_DISABLED, CurrentUser, get_current_user
from app.models import AuthRequest, RefreshToken, User
from app.schemas import (
    AuthConfigResponse,
    DevAuthRequest,
    EmailStartRequest,
    EmailStartResponse,
    EmailVerifyRequest,
    LogoutRequest,
    OIDCAuthRequest,
    OIDCPublicConfig,
    RefreshRequest,
    TokenResponse,
)

router = APIRouter(prefix="/auth", tags=["auth"])


@router.get("/config", response_model=AuthConfigResponse)
async def auth_config() -> AuthConfigResponse:
    """Public: the sign-in methods this deployment offers, so the app renders its sign-in
    screen from server config instead of a baked-in build."""
    oidc_cfg = None
    if settings.oidc_enabled:
        try:
            disc = await oidc.get_discovery()
        except oidc.OIDCConfigError as exc:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
        oidc_cfg = OIDCPublicConfig(
            issuer=disc.issuer,
            client_id=settings.oidc_client_id,
            authorization_endpoint=disc.authorization_endpoint,
            redirect_uri=settings.oidc_redirect_uri,
            scopes=list(oidc.SCOPES),
        )
    return AuthConfigResponse(
        org_name=settings.organization_name,
        privacy_policy_url=settings.privacy_policy_url or None,
        email_otp=settings.email_otp_enabled,
        dev_bypass=settings.dev_bypass_enabled,
        oidc=oidc_cfg,
    )


def require_dev_bypass() -> None:
    if not settings.dev_bypass_enabled:
        raise HTTPException(status.HTTP_404_NOT_FOUND)


@router.post(
    "/dev",
    response_model=TokenResponse,
    dependencies=[Depends(require_dev_bypass)],
    include_in_schema=settings.dev_bypass_enabled,
)
async def dev_auth(body: DevAuthRequest, db: AsyncSession = Depends(get_db)):
    """Local development only: sign in as any allowlisted email with no code and no identity
    provider. Exists only when AUTH_DEV_BYPASS is on AND ENVIRONMENT is development or test;
    the production boot check refuses to start with it on."""
    email = str(body.email).lower()
    if not _email_allowed(email):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "this email domain is not permitted")
    user = (await db.execute(select(User).where(User.email == email))).scalar_one_or_none()
    if user is None:
        user = User(email=email, full_name=email.split("@")[0], role=await _new_user_role(db))
        db.add(user)
        await db.flush()
    return await issue_tokens(db, user, body.device_id)


def require_oidc() -> None:
    if not settings.oidc_enabled:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "single sign-on is not configured")


@router.post("/oidc", response_model=TokenResponse, dependencies=[Depends(require_oidc)])
async def oidc_auth(body: OIDCAuthRequest, db: AsyncSession = Depends(get_db)):
    """Finish an OIDC authorization-code + PKCE flow started from /auth/config."""
    try:
        ident = await oidc.sign_in(body.code, body.code_verifier)
    except oidc.OIDCConfigError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    except oidc.OIDCAuthError as exc:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, str(exc)) from exc
    if not _email_allowed(ident.email):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "this email domain is not permitted")

    # Serialize sign-ins for one email so two concurrent first sign-ins cannot both create
    # or both link (the lock is held until this request's transaction commits).
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:email))"), {"email": ident.email})
    user = (
        await db.execute(select(User).where(User.oidc_sub == ident.subject))
    ).scalar_one_or_none()
    if user is None:
        # First SSO sign-in for someone who already used an email code: link, don't duplicate.
        by_email = await db.execute(select(User).where(User.email == ident.email))
        user = by_email.scalar_one_or_none()
        if user is not None and user.oidc_sub is not None:
            raise HTTPException(
                status.HTTP_409_CONFLICT, "this email is already linked to another SSO identity"
            )
    if user is None:
        user = User(
            email=ident.email,
            oidc_sub=ident.subject,
            full_name=ident.name or ident.email.split("@")[0],
            role=await _new_user_role(db),
        )
        db.add(user)
        await db.flush()
    else:
        user.oidc_sub = ident.subject
        if ident.name and not user.full_name:
            user.full_name = ident.name
    return await issue_tokens(db, user, body.device_id)


def require_email_otp() -> None:
    """The email one-time-code routes do not exist on a deployment that turned them off."""
    if not settings.email_otp_enabled:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "email sign-in is disabled")


async def issue_tokens(db: AsyncSession, user: User, device_id: str | None) -> TokenResponse:
    """Every sign-in method ends here, so this is where a deactivated account is refused. The
    row is re-read under lock so token issuance cannot race an admin's deactivation (which
    revokes refresh tokens in its own transaction)."""
    disabled_at = (
        await db.execute(select(User.disabled_at).where(User.id == user.id).with_for_update())
    ).scalar_one()
    if disabled_at is not None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, ACCOUNT_DISABLED)
    access, expires_in = security.mint_access_token(user.id)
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


@router.post(
    "/email/start", response_model=EmailStartResponse, dependencies=[Depends(require_email_otp)]
)
async def email_start(body: EmailStartRequest, db: AsyncSession = Depends(get_db)):
    if not _email_allowed(str(body.email)):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "this email domain is not permitted")
    email = str(body.email).lower()
    disabled = (
        await db.execute(select(User.disabled_at).where(User.email == email))
    ).scalar_one_or_none()
    if disabled is not None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, ACCOUNT_DISABLED)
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


@router.post(
    "/email/verify", response_model=TokenResponse, dependencies=[Depends(require_email_otp)]
)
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


@router.post("/refresh", response_model=TokenResponse)
async def refresh(body: RefreshRequest, db: AsyncSession = Depends(get_db)):
    token_hash = security.hash_token(body.refresh_token)
    row = (
        await db.execute(select(RefreshToken).where(RefreshToken.token_hash == token_hash))
    ).scalar_one_or_none()
    now = security.now()
    if row is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid refresh token")

    user = (await db.execute(select(User).where(User.id == row.user_id))).scalar_one_or_none()
    # A user deleted or deactivated out-of-band must lose access immediately, not keep it
    # for the access-token lifetime.
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "user no longer exists")
    if user.disabled_at is not None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, ACCOUNT_DISABLED)
    if row.revoked_at is not None or row.expires_at <= now:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid refresh token")

    # v1 uses stable, revocable, expiring refresh tokens (no per-use rotation). This meets
    # the offline-flush requirement (concurrent refresh never mutually invalidates) WITHOUT
    # the fan-out of re-minting a fresh 60-day token on every grace-window replay. Single-use
    # rotation with reuse-detection + family revocation is a tracked hardening item.
    access, expires_in = security.mint_access_token(user.id)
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
