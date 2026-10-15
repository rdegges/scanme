import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import export, stats
from app.core.request_id import get_request_id
from app.database import get_db
from app.deps import CurrentUser, get_current_user, require_role
from app.models import Event
from app.schemas import EventDashboard, EventStats, LeaderboardResponse, PersonalStats

router = APIRouter(prefix="/events", tags=["stats"])


async def _get_event(db: AsyncSession, event_id: uuid.UUID) -> Event:
    event = (await db.execute(select(Event).where(Event.id == event_id))).scalar_one_or_none()
    if event is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "event not found")
    return event


@router.get("/{event_id}/stats", response_model=EventStats)
async def event_stats(
    event_id: uuid.UUID,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    event = await _get_event(db, event_id)
    return await stats.event_stats(db, event, stats.weights_from_settings())


@router.get("/{event_id}/stats/me", response_model=PersonalStats)
async def my_stats(
    event_id: uuid.UUID,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    event = await _get_event(db, event_id)
    return await stats.personal_stats(db, event, user.id)


@router.get("/{event_id}/leaderboard", response_model=LeaderboardResponse)
async def leaderboard(
    event_id: uuid.UUID,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    event = await _get_event(db, event_id)
    return await stats.leaderboard(db, event, stats.weights_from_settings(), caller_id=user.id)


async def _snapshot(db: AsyncSession = Depends(get_db, scope="function")) -> None:
    # A path-operation dependency, so FastAPI runs it before the auth query starts the
    # request transaction; `begin_snapshot` refuses to run any later.
    await stats.begin_snapshot(db)


@router.get(
    "/{event_id}/dashboard", response_model=EventDashboard, dependencies=[Depends(_snapshot)]
)
async def event_dashboard(
    event_id: uuid.UUID,
    user: CurrentUser = Depends(require_role("admin", "owner")),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """The event overview (portal spec DASH-1). Admin/owner only: hot leads carry attendee
    contact details. Members keep `/stats`."""
    event = await _get_event(db, event_id)
    return await stats.event_dashboard(db, event, stats.weights_from_settings())


@router.get("/{event_id}/dashboard/export", dependencies=[Depends(_snapshot)])
async def export_dashboard(
    event_id: uuid.UUID,
    fmt: str = Query(default="csv", alias="format"),
    user: CurrentUser = Depends(require_role("admin", "owner")),
    db: AsyncSession = Depends(get_db, scope="function"),
    request_id: str = Depends(get_request_id),
):
    """The dashboard as one flat `section,label,value,detail` CSV. The lead export is
    unchanged; this file is a summary, recorded in the activity history by counts only."""
    if fmt != "csv":
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "format must be 'csv'")
    event = await _get_event(db, event_id)
    result = await export.generate_dashboard_csv(db, event, actor=user, request_id=request_id)
    return Response(
        content=result.body, media_type=result.media_type, headers=export.export_headers(result)
    )
