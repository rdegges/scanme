"""Identity policy shared by native token and browser session sign-in.

Expected email verification failures are returned, not raised: attempt counters and
consumed proofs must commit even when the transport returns a 4xx response.
"""

import uuid
from datetime import timedelta

from fastapi import HTTPException, status
from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core import oidc, security
from app.core.email import EmailDeliveryError, get_email_provider
from app.deps import ACCOUNT_DISABLED
from app.models import AuthRequest, User

# The 503 body when the mail server did not take the code (docs/api.md). Clients show it as is.
EMAIL_NOT_SENT = (
    "could not send the sign-in code; try again later, or ask your administrator to check the "
    "mail server settings"
)


async def lock_email(db: AsyncSession, email: str) -> None:
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:email))"), {"email": email})


def email_allowed(email: str) -> bool:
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


async def new_user_role(db: AsyncSession) -> str:
    """First user to authenticate owns the deployment; everyone after is a member.

    An xact-scoped advisory lock serializes concurrent first-signups so exactly one user can
    win the owner bootstrap (the lock is held until this request's transaction commits)."""
    await db.execute(text("SELECT pg_advisory_xact_lock(7723391)"))
    count = (await db.execute(select(func.count()).select_from(User))).scalar_one()
    return "owner" if count == 0 else "member"


async def email_user(db: AsyncSession, email: str) -> User:
    email = email.lower()
    if not email_allowed(email):
        raise HTTPException(403, "this email domain is not permitted")
    await lock_email(db, email)
    user = (await db.execute(select(User).where(User.email == email))).scalar_one_or_none()
    if user is None:
        user = User(email=email, full_name=email.split("@")[0], role=await new_user_role(db))
        db.add(user)
        await db.flush()
    return user


async def oidc_user(db: AsyncSession, ident: oidc.Identity) -> User:
    if not email_allowed(ident.email):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "this email domain is not permitted")

    # Serialize sign-ins for one email so two concurrent first sign-ins cannot both create
    # or both link (the lock is held until this request's transaction commits).
    await lock_email(db, ident.email)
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
            role=await new_user_role(db),
        )
        db.add(user)
        await db.flush()
    else:
        user.oidc_sub = ident.subject
        if ident.name and not user.full_name:
            user.full_name = ident.name
    return user


async def start_email_code(db: AsyncSession, email: str) -> AuthRequest:
    if not email_allowed(email):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "this email domain is not permitted")
    email = email.lower()
    disabled = (
        await db.execute(select(User.disabled_at).where(User.email == email))
    ).scalar_one_or_none()
    if disabled is not None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, ACCOUNT_DISABLED)
    await lock_email(db, email)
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
    # A failed send rolls back to the savepoint, so it stores no code and the next start for
    # this address is not throttled: nothing reached the inbox. The portal returns its error
    # page, which commits the request transaction, so a rollback of the whole request is not
    # enough here.
    try:
        async with db.begin_nested():
            db.add(req)
            await db.flush()
            await get_email_provider().send_otp(req.email, code)
    except EmailDeliveryError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, EMAIL_NOT_SENT) from exc
    return req


async def code_pending(db: AsyncSession, auth_request_id: uuid.UUID, email: str) -> bool:
    """True while the code sent for this proof can still sign this email in: unconsumed,
    unexpired, and with guesses left. Used to route a repeat request back to that code."""
    req = (
        await db.execute(select(AuthRequest).where(AuthRequest.id == auth_request_id))
    ).scalar_one_or_none()
    return (
        req is not None
        and req.email == email.lower()
        and req.consumed_at is None
        and req.expires_at > security.now()
        and req.attempts < settings.otp_max_attempts
    )


async def verify_email_code(
    db: AsyncSession, auth_request_id: uuid.UUID, code: str
) -> User | HTTPException:
    # Email -> proof -> user is also the order used by resend/purge and account linking.
    # A resend right at expiry must not deadlock against a verifier holding the proof row.
    email = (
        await db.execute(select(AuthRequest.email).where(AuthRequest.id == auth_request_id))
    ).scalar_one_or_none()
    if email is None:
        return HTTPException(status.HTTP_400_BAD_REQUEST, "invalid or used code request")
    await lock_email(db, email)
    # Lock the row so concurrent verify attempts serialize and the attempt cap can't be
    # raced past (each parallel guess would otherwise read the same stale `attempts`).
    req = (
        await db.execute(
            select(AuthRequest)
            .where(AuthRequest.id == auth_request_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if req is None or req.consumed_at is not None:
        return HTTPException(status.HTTP_400_BAD_REQUEST, "invalid or used code request")
    if req.expires_at <= security.now():
        return HTTPException(status.HTTP_400_BAD_REQUEST, "code expired")
    if req.attempts >= settings.otp_max_attempts:
        req.consumed_at = security.now()
        return HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "too many attempts")

    if not security.verify_otp(code, req.code_hash):
        req.attempts += 1
        return HTTPException(status.HTTP_401_UNAUTHORIZED, "incorrect code")

    req.consumed_at = security.now()
    email = req.email.lower()
    # Defense in depth: re-check the allowlist at verify (the policy may have tightened after
    # this OTP was issued). email_start already gates, so this only matters for that window.
    try:
        return await email_user(db, email)
    except HTTPException as exc:
        return exc
