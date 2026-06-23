"""ARQ worker.

M0 ships the worker skeleton so `arq app.worker.WorkerSettings` boots cleanly and
the queue infra is in place. The Claude vision extraction task lands in M1 (§15);
for now it only exposes a `ping` task used to verify the broker connection.
"""

from arq.connections import RedisSettings

from app.config import settings


async def ping(ctx: dict) -> str:
    return "pong"


class WorkerSettings:
    functions = [ping]
    redis_settings = RedisSettings.from_dsn(settings.redis_url)
