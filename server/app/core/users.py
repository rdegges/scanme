"""Team management shared by the native API and the portal (spec USER-1/USER-2).

Exactly one owner at all times. Owners and admins create accounts, edit display names, change
roles, and remove or restore access; only the owner hands ownership to someone else (and
becomes an admin). Nobody edits their own account here.

Removing access revokes refresh tokens and browser sessions and bumps the user's
`auth_generation`, so an access token minted before the removal is refused on its next
request even if the account is later restored (spec USER-2). Restoring access never lowers
the generation: the person signs in again.
"""

import uuid
from dataclasses import dataclass, field

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import activity
from app.core import auth as identity
from app.core.security import now
from app.deps import CurrentUser
from app.models import RefreshToken, User, WebSession

ADMINS = ("admin", "owner")
ASSIGNABLE_ROLES = ("member", "admin")


class UserError(Exception):
    """A refused team change: an HTTP status, a stable detail string, optional extra fields."""

    def __init__(self, status_code: int, detail: str, **extra):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail
        self.extra = extra


@dataclass
class _Effect:
    action: str
    fields: list[str]
    counts: dict[str, int] = field(default_factory=dict)


def display_name(full_name: str | None, email: str) -> str:
    """What teammates see for a user: their name, or their email until they have one."""
    return full_name or email


def _clean_name(full_name: str | None) -> str | None:
    name = (full_name or "").strip()
    if not name:
        return None
    if len(name) > 200 or any(ch < " " or ch == "\x7f" for ch in name):
        raise UserError(422, "full_name must be at most 200 characters")
    return name


def refusal(actor: CurrentUser, target: User, action: str) -> UserError | None:
    """The static part of the permission table (spec section 3), usable before rendering a
    confirmation page: who may act on whom. `update_user` re-checks everything under the lock."""
    if target.id == actor.id:
        if action == "rename":
            return UserError(400, "you cannot rename yourself here")
        return UserError(400, "you cannot change your own role or deactivate yourself")
    if target.role == "owner":
        if actor.role != "owner":
            return UserError(403, "only the owner can change the owner")
        if action == "rename":
            return UserError(400, "the owner's display name is not editable here")
        if action in ("remove", "restore", "role"):
            return UserError(400, "the owner cannot be deactivated or demoted; transfer first")
    if action == "transfer":
        if actor.role != "owner":
            return UserError(403, "only the owner can transfer ownership")
        if target.disabled_at is not None:
            return UserError(400, "cannot make a deactivated user the owner")
    return None


async def create_user(
    db: AsyncSession,
    *,
    actor: CurrentUser,
    email: str,
    full_name: str | None,
    role: str,
    request_id: str,
) -> User:
    """Pre-create a teammate so they arrive with the right name and role (USER-1).

    The same per-email advisory lock as sign-in serializes this against that person's own
    first sign-in, so there is exactly one account either way. An existing address, active or
    disabled, is a 409 that names the account; it is never silently reactivated."""
    email = email.strip().lower()
    if role not in ASSIGNABLE_ROLES:
        raise UserError(422, "role must be member or admin")
    if not identity.email_allowed(email):
        raise UserError(403, "this email domain is not permitted")
    name = _clean_name(full_name)
    await identity.lock_email(db, email)
    existing = (await db.execute(select(User).where(User.email == email))).scalar_one_or_none()
    if existing is not None:
        raise UserError(409, "user_exists", user_id=str(existing.id))
    user = User(email=email, full_name=name, role=role)
    db.add(user)
    await db.flush()
    await activity.record(
        db,
        actor_id=actor.id,
        action="user.created",
        target_type="user",
        target_id=user.id,
        request_id=request_id,
        changed_fields=["email", "role"] + (["full_name"] if name else []),
    )
    return user


async def update_user(
    db: AsyncSession,
    *,
    actor: CurrentUser,
    target_id: uuid.UUID,
    request_id: str,
    role: str | None = None,
    disabled: bool | None = None,
    full_name: str | None = None,
) -> User:
    """Apply a role change, access removal/restore, ownership transfer, or rename under the
    target's row lock. Raises UserError; the caller maps it to its transport."""
    if role == "owner" and disabled:
        raise UserError(400, "cannot transfer ownership and remove access in one request")
    effects: list[_Effect] = []
    # Lock the target row so two admins cannot race a demotion or a deactivation (the lock
    # is held until this request's transaction commits). A transfer also locks the actor's
    # row below, and the database enforces one owner with a partial unique index.
    # populate_existing: a caller may already hold this row in the session (the portal loads
    # it for the confirmation page); the locked read must reflect what committed while we
    # waited for the lock, not the pre-lock copy, or every guard below runs on stale state.
    target = (
        await db.execute(
            select(User)
            .where(User.id == target_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if target is None:
        raise UserError(404, "user not found")
    # One permission table (spec section 3): the same static checks the portal runs before it
    # offers a confirmation page, now against the row as it is under the lock.
    requested: list[str] = []
    if full_name is not None:
        requested.append("rename")
    if role is not None and role != target.role:
        requested.append("transfer" if role == "owner" else "role")
    if disabled is True:
        requested.append("remove")
    elif disabled is False:
        requested.append("restore")
    for action in requested or ["role"]:
        refused = refusal(actor, target, action)
        if refused is not None:
            raise refused

    if full_name is not None:
        name = _clean_name(full_name)
        if name is None:
            raise UserError(422, "full_name must be 1-200 characters")
        if name != target.full_name:
            target.full_name = name
            effects.append(_Effect("user.renamed", ["full_name"]))

    if role is not None and role != target.role:
        if role == "owner":
            # Re-read the actor under lock: two transfers from the same owner (two devices,
            # a double tap) must not both pass the role check above.
            actor_role = (
                await db.execute(select(User.role).where(User.id == actor.id).with_for_update())
            ).scalar_one()
            if actor_role != "owner":
                raise UserError(403, "only the owner can transfer ownership")
            # Transfer: exactly one owner, always. The previous owner keeps admin rights.
            await db.execute(update(User).where(User.id == actor.id).values(role="admin"))
            target.role = "owner"
            effects.append(_Effect("user.ownership_transferred", ["role"]))
        else:
            target.role = role
            effects.append(_Effect("user.role_changed", ["role"]))

    if disabled is not None:
        if disabled and target.disabled_at is None:
            target.disabled_at = now()
            # Every access token minted so far dies with the account, even if it is later
            # restored: the generation only ever moves forward.
            target.auth_generation += 1
            sessions = await db.execute(
                update(WebSession)
                .where(WebSession.user_id == target.id, WebSession.revoked_at.is_(None))
                .values(revoked_at=now())
            )
            # Every device signs out: refresh tokens die with the account.
            tokens = await db.execute(
                update(RefreshToken)
                .where(RefreshToken.user_id == target.id, RefreshToken.revoked_at.is_(None))
                .values(revoked_at=now())
            )
            effects.append(
                _Effect(
                    "user.deactivated",
                    ["disabled_at"],
                    {
                        "web_sessions_revoked": sessions.rowcount,
                        "refresh_tokens_revoked": tokens.rowcount,
                    },
                )
            )
        elif not disabled and target.disabled_at is not None:
            target.disabled_at = None
            effects.append(_Effect("user.reactivated", ["disabled_at"]))

    try:
        await db.flush()
    except IntegrityError as exc:
        # The partial unique index on role='owner' is the last line of defense.
        if "app_user_one_owner" in str(exc.orig):
            raise UserError(409, "there is already an owner") from exc
        raise
    for effect in effects:
        await activity.record(
            db,
            actor_id=actor.id,
            action=effect.action,
            target_type="user",
            target_id=target.id,
            request_id=request_id,
            changed_fields=effect.fields,
            counts=effect.counts,
        )
    return target
