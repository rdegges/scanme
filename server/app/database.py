import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Annotated

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import settings

# asyncpg statement caching is off so the app can tolerate a pgbouncer; harmless without one.
# deploy/compose.yaml connects to Postgres directly. The Marketo worker's push lock is a
# session-level advisory lock and needs a direct connection (or a session-mode pooler); see
# docs/operations.md#marketo-worker.
_engine_kwargs: dict = {"connect_args": {"statement_cache_size": 0}}
if settings.environment.lower() == "test":
    # NullPool: open a fresh connection per use so pooled connections are never
    # reused across pytest-asyncio's per-test event loops.
    _engine_kwargs["poolclass"] = NullPool
else:
    _engine_kwargs["pool_pre_ping"] = True

engine = create_async_engine(settings.sqlalchemy_url, **_engine_kwargs)

SessionLocal = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

logger = logging.getLogger(__name__)


def after_commit(session: AsyncSession, hook: Callable[[], Awaitable[None]]) -> None:
    """Run `hook` only after this request's transaction has committed (see get_db).

    For work that must not observe or advertise uncommitted state — enqueueing a job whose
    row this transaction creates. Hooks never fail the request: the row is the durable record
    and a worker sweep picks up anything a hook could not hand off."""
    session.info.setdefault("after_commit", []).append(hook)


async def get_db() -> AsyncIterator[AsyncSession]:
    """The single request session factory.

    One request = one transaction: committed on success, rolled back on error.
    Handlers never commit/rollback themselves.

    Inject via ``DbSession`` (never raw ``Depends(get_db)``) so ``scope="function"`` runs the
    commit after the handler returns and BEFORE the response is sent. With FastAPI's default
    dependency scope the commit would run after the response, and a commit-time failure would
    answer 200 for a change that was rolled back — a phone would then believe a queued edit
    had synced.
    """
    async with SessionLocal() as session:
        async with session.begin():
            yield session
        for hook in session.info.pop("after_commit", []):
            try:
                await hook()
            except Exception:  # noqa: BLE001 — logged; the committed row is the durable record
                logger.warning("post-commit hook %s failed", getattr(hook, "__name__", hook))


DbSession = Annotated[AsyncSession, Depends(get_db, scope="function")]
