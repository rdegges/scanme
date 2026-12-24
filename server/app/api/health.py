from fastapi import APIRouter
from fastapi.responses import JSONResponse
from sqlalchemy import text

from app.database import engine

router = APIRouter(tags=["health"])


@router.get("/health")
async def health() -> JSONResponse:
    """Liveness + readiness in one probe. The compose `healthcheck` of the dev and production
    stacks gates on this, so a lost database must fail it, not report ok."""
    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
    except Exception:  # noqa: BLE001
        return JSONResponse(status_code=503, content={"status": "degraded", "db": "down"})
    return JSONResponse(content={"status": "ok", "db": "ok"})
