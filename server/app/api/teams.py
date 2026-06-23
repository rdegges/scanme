import re
import secrets
import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import mint_access_token
from app.database import get_db
from app.deps import CurrentUser, get_current_user
from app.models import Membership, Team, User
from app.schemas import (
    MemberAdd,
    MembershipOut,
    MeResponse,
    TeamCreate,
    TeamCreateResponse,
    TeamOut,
    TeamUpdate,
)

router = APIRouter(tags=["teams"])

ROLE_RANK = {"member": 0, "admin": 1, "owner": 2}


def _slugify(name: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:60] or "team"
    return f"{base}-{secrets.token_hex(3)}"


async def _team_role(db: AsyncSession, user_id: uuid.UUID, team_id: uuid.UUID) -> str | None:
    return (
        await db.execute(
            select(Membership.role).where(
                Membership.user_id == user_id, Membership.team_id == team_id
            )
        )
    ).scalar_one_or_none()


async def _require_team_role(
    db: AsyncSession, user_id: uuid.UUID, team_id: uuid.UUID, minimum: str
) -> str:
    role = await _team_role(db, user_id, team_id)
    if role is None or ROLE_RANK[role] < ROLE_RANK[minimum]:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "insufficient role for this team")
    return role


@router.get("/me", response_model=MeResponse, tags=["me"])
async def me(user: CurrentUser = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    u = (await db.execute(select(User).where(User.id == user.id))).scalar_one_or_none()
    if u is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "user not found")
    rows = (
        await db.execute(
            select(Membership, Team)
            .join(Team, Team.id == Membership.team_id)
            .where(Membership.user_id == user.id)
        )
    ).all()
    return MeResponse(
        id=u.id,
        email=u.email,
        full_name=u.full_name,
        active_tenant_id=user.tenant_id,
        memberships=[
            MembershipOut(team_id=t.id, name=t.name, slug=t.slug, role=m.role) for m, t in rows
        ],
    )


@router.get("/teams", response_model=list[TeamOut])
async def list_teams(
    user: CurrentUser = Depends(get_current_user), db: AsyncSession = Depends(get_db)
):
    rows = (
        (
            await db.execute(
                select(Team)
                .join(Membership, Membership.team_id == Team.id)
                .where(Membership.user_id == user.id)
            )
        )
        .scalars()
        .all()
    )
    return list(rows)


@router.post("/teams", response_model=TeamCreateResponse, status_code=status.HTTP_201_CREATED)
async def create_team(
    body: TeamCreate,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    team = Team(name=body.name, slug=_slugify(body.name))
    db.add(team)
    await db.flush()
    db.add(Membership(user_id=user.id, team_id=team.id, role="owner"))
    await db.flush()
    access, expires_in = mint_access_token(user.id, team.id, "owner")
    return TeamCreateResponse(
        team=TeamOut.model_validate(team), role="owner", access_token=access, expires_in=expires_in
    )


@router.post("/teams/{team_id}/members", status_code=status.HTTP_201_CREATED)
async def add_member(
    team_id: uuid.UUID,
    body: MemberAdd,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await _require_team_role(db, user.id, team_id, "admin")
    if body.role not in ROLE_RANK:
        raise HTTPException(422, "invalid role")
    email = str(body.email).lower()
    target = (await db.execute(select(User).where(User.email == email))).scalar_one_or_none()
    if target is None:
        target = User(email=email, full_name=email.split("@")[0])
        db.add(target)
        await db.flush()
    existing = await _team_role(db, target.id, team_id)
    if existing is None:
        db.add(Membership(user_id=target.id, team_id=team_id, role=body.role))
        await db.flush()
    return {"user_id": str(target.id), "team_id": str(team_id), "role": existing or body.role}


@router.patch("/teams/{team_id}", response_model=TeamOut)
async def update_team(
    team_id: uuid.UUID,
    body: TeamUpdate,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await _require_team_role(db, user.id, team_id, "admin")
    team = (await db.execute(select(Team).where(Team.id == team_id))).scalar_one_or_none()
    if team is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "team not found")
    if body.name is not None:
        team.name = body.name
    if body.leaderboard_enabled is not None:
        team.leaderboard_enabled = body.leaderboard_enabled
    if body.score_weights is not None:
        team.score_weights = body.score_weights
    await db.flush()
    return TeamOut.model_validate(team)


@router.delete("/teams/{team_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_team(
    team_id: uuid.UUID,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await _require_team_role(db, user.id, team_id, "owner")
    team = (await db.execute(select(Team).where(Team.id == team_id))).scalar_one_or_none()
    if team is not None:
        await db.delete(team)
