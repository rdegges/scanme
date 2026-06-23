from collections.abc import AsyncIterator

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import settings

# asyncpg statement caching is disabled so the app keeps working behind a
# transaction-pooling pgbouncer (Render); harmless without one.
_engine_kwargs: dict = {"connect_args": {"statement_cache_size": 0}}
if settings.environment.lower() == "test":
    # NullPool: open a fresh connection per use so pooled connections are never
    # reused across pytest-asyncio's per-test event loops.
    _engine_kwargs["poolclass"] = NullPool
else:
    _engine_kwargs["pool_pre_ping"] = True

engine = create_async_engine(settings.sqlalchemy_url, **_engine_kwargs)

SessionLocal = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)


async def get_db() -> AsyncIterator[AsyncSession]:
    """Non-tenant session for auth/teams/me (tables without RLS).

    One request = one transaction: committed on success, rolled back on error.
    Handlers never commit/rollback themselves.
    """
    async with SessionLocal() as session:
        async with session.begin():
            yield session
