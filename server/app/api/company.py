"""Company settings for the one company this deployment serves (spec COMP-1/COMP-2)."""

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import activity, company
from app.core.request_id import get_request_id
from app.database import get_db
from app.deps import CurrentUser, get_current_user, require_role
from app.schemas import CompanyOut, CompanyPatch

router = APIRouter(prefix="/company", tags=["company"])


def _out(value: company.Company) -> CompanyOut:
    return CompanyOut(**value.__dict__)


@router.get("", response_model=CompanyOut)
async def get_company(
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """Every teammate may read the effective settings; the app shows them in Settings."""
    return _out(await company.effective(db))


@router.patch("", response_model=CompanyOut)
async def patch_company(
    body: CompanyPatch,
    user: CurrentUser = Depends(require_role("admin", "owner")),
    db: AsyncSession = Depends(get_db, scope="function"),
    request_id: str = Depends(get_request_id),
):
    """Only submitted fields change; an explicit null clears an optional field. A stale
    `expected_revision` is a 409 `company_changed` carrying the current revision."""
    changes = body.model_dump(exclude_unset=True)
    expected = changes.pop("expected_revision")
    if not changes:
        raise HTTPException(422, "no fields to update")
    try:
        clean = company.validate(changes)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    try:
        value, changed = await company.update(
            db, actor_id=user.id, expected_revision=expected, changes=clean
        )
    except company.CompanyChanged as exc:
        return JSONResponse(
            {"detail": "company_changed", "current_revision": exc.current_revision},
            status_code=409,
        )
    await activity.record(
        db,
        actor_id=user.id,
        action="company.updated",
        target_type="company",
        target_id=None,
        request_id=request_id,
        changed_fields=changed,
    )
    return _out(value)
