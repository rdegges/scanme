from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import company
from app.database import get_db
from app.deps import CurrentUser, get_current_user
from app.models import User
from app.schemas import MeResponse

router = APIRouter(tags=["me"])


@router.get("/me", response_model=MeResponse)
async def me(
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """The current user + their role + the company name (single-tenant: one org per deploy)."""
    u = (await db.execute(select(User).where(User.id == user.id))).scalar_one_or_none()
    if u is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "user not found")
    return MeResponse(
        id=u.id,
        email=u.email,
        full_name=u.full_name,
        role=u.role,
        org_name=(await company.effective(db)).display_name,
    )
