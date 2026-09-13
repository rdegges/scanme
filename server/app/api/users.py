"""Team management for the one company this deployment serves.

Exactly one owner at all times. Owner and admins manage roles and deactivate teammates;
only the owner can hand ownership to someone else (the previous owner becomes an admin).
"""

import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import now
from app.database import get_db
from app.deps import CurrentUser, require_role
from app.models import RefreshToken, User, WebSession
from app.schemas import UserOut, UserPatch

router = APIRouter(prefix="/users", tags=["users"])

_ADMINS = ("admin", "owner")


@router.get("", response_model=list[UserOut])
async def list_users(
    user: CurrentUser = Depends(require_role(*_ADMINS)),
    db: AsyncSession = Depends(get_db),
):
    rows = (await db.execute(select(User).order_by(User.created_at))).scalars().all()
    return [UserOut.model_validate(u) for u in rows]


@router.patch("/{user_id}", response_model=UserOut)
async def patch_user(
    user_id: uuid.UUID,
    body: UserPatch,
    actor: CurrentUser = Depends(require_role(*_ADMINS)),
    db: AsyncSession = Depends(get_db),
):
    # Lock the target row so two admins cannot race a demotion or a deactivation (the lock
    # is held until this request's transaction commits). A transfer also locks the actor's
    # row below, and the database enforces one owner with a partial unique index.
    target = (
        await db.execute(select(User).where(User.id == user_id).with_for_update())
    ).scalar_one_or_none()
    if target is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "user not found")
    if target.id == actor.id:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "you cannot change your own role or deactivate yourself"
        )
    if target.role == "owner" and actor.role != "owner":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "only the owner can change the owner")

    if body.role is not None and body.role != target.role:
        if body.role == "owner":
            if actor.role != "owner":
                raise HTTPException(
                    status.HTTP_403_FORBIDDEN, "only the owner can transfer ownership"
                )
            if target.disabled_at is not None:
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST, "cannot make a deactivated user the owner"
                )
            # Re-read the actor under lock: two transfers from the same owner (two devices,
            # a double tap) must not both pass the role check above.
            actor_role = (
                await db.execute(select(User.role).where(User.id == actor.id).with_for_update())
            ).scalar_one()
            if actor_role != "owner":
                raise HTTPException(
                    status.HTTP_403_FORBIDDEN, "only the owner can transfer ownership"
                )
            # Transfer: exactly one owner, always. The previous owner keeps admin rights.
            await db.execute(update(User).where(User.id == actor.id).values(role="admin"))
            target.role = "owner"
        elif target.role == "owner":
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "the owner cannot be demoted; transfer ownership to someone else first",
            )
        else:
            target.role = body.role

    if body.disabled is not None:
        if body.disabled and target.role == "owner":
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "the owner cannot be deactivated")
        if body.disabled and target.disabled_at is None:
            target.disabled_at = now()
            await db.execute(
                update(WebSession)
                .where(WebSession.user_id == target.id, WebSession.revoked_at.is_(None))
                .values(revoked_at=now())
            )
            # Every device signs out: refresh tokens die with the account.
            await db.execute(
                update(RefreshToken)
                .where(RefreshToken.user_id == target.id, RefreshToken.revoked_at.is_(None))
                .values(revoked_at=now())
            )
        elif not body.disabled:
            target.disabled_at = None

    try:
        await db.flush()
    except IntegrityError as exc:
        # The partial unique index on role='owner' is the last line of defense.
        if "app_user_one_owner" in str(exc.orig):
            raise HTTPException(status.HTTP_409_CONFLICT, "there is already an owner") from exc
        raise
    return UserOut.model_validate(target)
