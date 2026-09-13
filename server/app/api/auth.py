from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import JSONResponse
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core import auth as identity
from app.core import company, oidc, security
from app.database import get_db
from app.deps import ACCOUNT_DISABLED, CurrentUser, get_current_user
from app.models import RefreshToken, User, WebSession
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
async def auth_config(db: AsyncSession = Depends(get_db, scope="function")) -> AuthConfigResponse:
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
    company_ = await company.effective(db)
    return AuthConfigResponse(
        org_name=company_.display_name,
        privacy_policy_url=company_.privacy_policy_url,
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
async def dev_auth(body: DevAuthRequest, db: AsyncSession = Depends(get_db, scope="function")):
    """Local development only: sign in as any allowlisted email with no code and no identity
    provider. Exists only when AUTH_DEV_BYPASS is on AND ENVIRONMENT is development or test;
    the production boot check refuses to start with it on."""
    user = await identity.email_user(db, str(body.email))
    return await issue_tokens(db, user, body.device_id)


def require_oidc() -> None:
    if not settings.oidc_enabled:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "single sign-on is not configured")


@router.post("/oidc", response_model=TokenResponse, dependencies=[Depends(require_oidc)])
async def oidc_auth(body: OIDCAuthRequest, db: AsyncSession = Depends(get_db, scope="function")):
    """Finish an OIDC authorization-code + PKCE flow started from /auth/config."""
    try:
        ident = await oidc.sign_in(body.code, body.code_verifier)
    except oidc.OIDCConfigError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    except oidc.OIDCAuthError as exc:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, str(exc)) from exc
    user = await identity.oidc_user(db, ident)
    return await issue_tokens(db, user, body.device_id)


def require_email_otp() -> None:
    """The email one-time-code routes do not exist on a deployment that turned them off."""
    if not settings.email_otp_enabled:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "email sign-in is disabled")


async def issue_tokens(db: AsyncSession, user: User, device_id: str | None) -> TokenResponse:
    """Every sign-in method ends here, so this is where a deactivated account is refused. The
    row is re-read under lock so token issuance cannot race an admin's deactivation (which
    revokes refresh tokens in its own transaction)."""
    disabled_at, generation = (
        await db.execute(
            select(User.disabled_at, User.auth_generation)
            .where(User.id == user.id)
            .with_for_update()
        )
    ).one()
    if disabled_at is not None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, ACCOUNT_DISABLED)
    access, expires_in = security.mint_access_token(user.id, generation)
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


@router.post(
    "/email/start", response_model=EmailStartResponse, dependencies=[Depends(require_email_otp)]
)
async def email_start(
    body: EmailStartRequest, db: AsyncSession = Depends(get_db, scope="function")
):
    req = await identity.start_email_code(db, str(body.email))
    return EmailStartResponse(auth_request_id=req.id)


@router.post(
    "/email/verify", response_model=TokenResponse, dependencies=[Depends(require_email_otp)]
)
async def email_verify(
    body: EmailVerifyRequest, db: AsyncSession = Depends(get_db, scope="function")
):
    result = await identity.verify_email_code(db, body.auth_request_id, body.code)
    if not isinstance(result, HTTPException):
        try:
            return await issue_tokens(db, result, body.device_id)
        except HTTPException as exc:
            result = exc
    return JSONResponse({"detail": result.detail}, status_code=result.status_code)


@router.post("/refresh", response_model=TokenResponse)
async def refresh(body: RefreshRequest, db: AsyncSession = Depends(get_db, scope="function")):
    token_hash = security.hash_token(body.refresh_token)
    row = (
        await db.execute(select(RefreshToken).where(RefreshToken.token_hash == token_hash))
    ).scalar_one_or_none()
    now = security.now()
    if row is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid refresh token")

    # Serialize against offboarding and account-wide logout on the user row, then re-read the
    # refresh token: a revocation that committed while we waited for the lock must win, and
    # an ORM object loaded before it is not evidence (spec USER-2).
    user = (
        await db.execute(
            select(User)
            .where(User.id == row.user_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    # A user deleted or deactivated out-of-band must lose access immediately, not keep it
    # for the access-token lifetime.
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "user no longer exists")
    if user.disabled_at is not None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, ACCOUNT_DISABLED)
    row = (
        await db.execute(
            select(RefreshToken)
            .where(RefreshToken.token_hash == token_hash)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if row is None or row.revoked_at is not None or row.expires_at <= now:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid refresh token")

    # v1 uses stable, revocable, expiring refresh tokens (no per-use rotation). This meets
    # the offline-flush requirement (concurrent refresh never mutually invalidates) WITHOUT
    # the fan-out of re-minting a fresh 60-day token on every grace-window replay. Single-use
    # rotation with reuse-detection + family revocation is a tracked hardening item.
    access, expires_in = security.mint_access_token(user.id, user.auth_generation)
    return TokenResponse(
        access_token=access, refresh_token=body.refresh_token, expires_in=expires_in
    )


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(
    body: LogoutRequest,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    now = security.now()
    if body.all_devices:
        # Same user lock as browser issuance and offboarding. A login cannot commit
        # an unrevoked session in the middle of account-wide logout. Bumping the generation
        # also ends every access token already out there, not just the refresh tokens.
        account = (
            await db.execute(
                select(User)
                .where(User.id == user.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one()
        account.auth_generation += 1
        await db.execute(
            update(WebSession)
            .where(WebSession.user_id == user.id, WebSession.revoked_at.is_(None))
            .values(revoked_at=now)
        )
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
