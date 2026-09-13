"""Team management for the one company this deployment serves.

Exactly one owner at all times. Owner and admins manage roles and deactivate teammates;
only the owner can hand ownership to someone else (the previous owner becomes an admin).
The rules live in app.core.users, which the portal calls as well.
"""

import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import users as team
from app.core.request_id import get_request_id
from app.database import get_db
from app.deps import CurrentUser, require_role
from app.models import User
from app.schemas import UserCreate, UserOut, UserPatch

router = APIRouter(prefix="/users", tags=["users"])


def _refused(exc: team.UserError):
    if exc.extra:
        return JSONResponse({"detail": exc.detail, **exc.extra}, status_code=exc.status_code)
    raise HTTPException(exc.status_code, exc.detail)


@router.get("", response_model=list[UserOut])
async def list_users(
    user: CurrentUser = Depends(require_role(*team.ADMINS)),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    rows = (await db.execute(select(User).order_by(User.created_at))).scalars().all()
    return [UserOut.model_validate(u) for u in rows]


@router.post("", response_model=UserOut, status_code=status.HTTP_201_CREATED)
async def create_user(
    body: UserCreate,
    actor: CurrentUser = Depends(require_role(*team.ADMINS)),
    db: AsyncSession = Depends(get_db, scope="function"),
    request_id: str = Depends(get_request_id),
):
    """Pre-create a teammate with a name and role. They still prove identity through the
    configured sign-in method; this mints no credentials. `409 user_exists` names an existing
    account (active or disabled) instead of reactivating it."""
    try:
        user = await team.create_user(
            db,
            actor=actor,
            email=str(body.email),
            full_name=body.full_name,
            role=body.role,
            request_id=request_id,
        )
    except team.UserError as exc:
        return _refused(exc)
    return UserOut.model_validate(user)


@router.patch("/{user_id}", response_model=UserOut)
async def patch_user(
    user_id: uuid.UUID,
    body: UserPatch,
    actor: CurrentUser = Depends(require_role(*team.ADMINS)),
    db: AsyncSession = Depends(get_db, scope="function"),
    request_id: str = Depends(get_request_id),
):
    data = body.model_dump(exclude_unset=True)
    try:
        target = await team.update_user(
            db,
            actor=actor,
            target_id=user_id,
            request_id=request_id,
            role=data.get("role"),
            disabled=data.get("disabled"),
            full_name=data.get("full_name"),
        )
    except team.UserError as exc:
        return _refused(exc)
    return UserOut.model_validate(target)
