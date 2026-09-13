"""Read side of the administration activity history (spec AUDIT-1, ARCH-1)."""

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import activity
from app.database import get_db
from app.deps import CurrentUser, require_role
from app.schemas import AdminActivityOut, AdminActivityPage

router = APIRouter(prefix="/admin-activity", tags=["admin-activity"])


@router.get("", response_model=AdminActivityPage)
async def list_admin_activity(
    limit: int = Query(default=50, ge=1, le=100),
    cursor: str | None = Query(default=None, max_length=256),
    user: CurrentUser = Depends(require_role("admin", "owner")),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    try:
        rows, next_cursor = await activity.list_activity(db, limit=limit, cursor=cursor)
    except ValueError as exc:
        raise HTTPException(422, "invalid cursor") from exc
    return AdminActivityPage(
        items=[AdminActivityOut.model_validate(r) for r in rows], next_cursor=next_cursor
    )
