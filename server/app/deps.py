import uuid
from collections.abc import Callable
from dataclasses import dataclass

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.core.security import decode_access_token

bearer = HTTPBearer(auto_error=True)


@dataclass
class CurrentUser:
    id: uuid.UUID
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

    return CurrentUser(id=sub, role=claims.get("role"))


def require_role(*roles: str) -> Callable[[CurrentUser], CurrentUser]:
    def checker(user: CurrentUser = Depends(get_current_user)) -> CurrentUser:
        if user.role not in roles:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "insufficient role for this action")
        return user

    return checker
