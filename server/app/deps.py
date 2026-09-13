import uuid
from collections.abc import Callable
from dataclasses import dataclass

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import decode_access_token
from app.database import get_db
from app.models import User

bearer = HTTPBearer(auto_error=True)

# The one 401 body a client can rely on to tell "sign in again" from "you were removed".
ACCOUNT_DISABLED = "account_disabled"


@dataclass
class CurrentUser:
    id: uuid.UUID
    role: str


async def get_current_user(
    creds: HTTPAuthorizationCredentials = Depends(bearer),
    db: AsyncSession = Depends(get_db, scope="function"),
) -> CurrentUser:
    """Identity from the token, authority from the database: one primary-key lookup per
    request so a role change or a deactivation applies to the very next call."""
    try:
        claims = decode_access_token(creds.credentials)
        if claims.get("type") != "access":
            raise ValueError("wrong token type")
        sub = uuid.UUID(claims["sub"])
        generation = claims.get("gen", 0)  # a pre-migration token has no claim: 0
        if isinstance(generation, bool) or not isinstance(generation, int):
            raise ValueError("gen claim must be an integer")
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid or expired token") from exc

    user = (await db.execute(select(User).where(User.id == sub))).scalar_one_or_none()
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "user no longer exists")
    if user.disabled_at is not None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, ACCOUNT_DISABLED)
    if generation != user.auth_generation:
        # Minted before a deactivation or account-wide logout; restoring access does not
        # revive it (spec USER-2). The client signs in again.
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid or expired token")
    return CurrentUser(id=user.id, role=user.role)


def require_role(*roles: str) -> Callable[[CurrentUser], CurrentUser]:
    def checker(user: CurrentUser = Depends(get_current_user)) -> CurrentUser:
        if user.role not in roles:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "insufficient role for this action")
        return user

    return checker
