import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import stats
from app.database import get_db
from app.deps import CurrentUser, get_current_user
from app.models import Event
from app.schemas import EventStats, LeaderboardResponse, PersonalStats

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
