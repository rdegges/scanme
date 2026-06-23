import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import decode_access_token
from app.database import SessionLocal

bearer = HTTPBearer(auto_error=True)


@dataclass
class CurrentUser:
    id: uuid.UUID
    tenant_id: uuid.UUID | None
    role: str | None


async def get_current_user(
    creds: HTTPAuthorizationCredentials = Depends(bearer),
) -> CurrentUser:
    try:
        claims = decode_access_token(creds.credentials)
        if claims.get("type") != "access":
            raise ValueError("wrong token type")
        sub = uuid.UUID(claims["sub"])
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid or expired token") from exc

    tid = claims.get("tenant_id")
    return CurrentUser(
        id=sub,
        tenant_id=uuid.UUID(tid) if tid else None,
        role=claims.get("role"),
    )


def require_tenant(user: CurrentUser = Depends(get_current_user)) -> CurrentUser:
    if user.tenant_id is None:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "no active org; create or select a team first"
        )
    return user


async def get_tenant_db(
    user: CurrentUser = Depends(require_tenant),
) -> AsyncIterator[AsyncSession]:
    """Tenant-scoped session: sets app.current_tenant so RLS confines every query.

    set_config(..., is_local=true) is transaction-local; SET with a bind parameter
    is not valid SQL, so set_config is the correct parameter-safe form.
    """
    async with SessionLocal() as session:
        async with session.begin():
            await session.execute(
                text("SELECT set_config('app.current_tenant', :tid, true)"),
                {"tid": str(user.tenant_id)},
            )
            yield session


def require_role(*roles: str) -> Callable[[CurrentUser], CurrentUser]:
    def checker(user: CurrentUser = Depends(require_tenant)) -> CurrentUser:
        if user.role not in roles:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "insufficient role for this action")
        return user

    return checker
