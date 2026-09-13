import logging
from contextlib import asynccontextmanager

from arq import create_pool
from arq.connections import RedisSettings
from fastapi import FastAPI, Request

from app.api import auth, events, export, health, leads, me, stats, uploads, users
from app.config import settings
from app.core.guardrails import check_production_runtime
from app.web.app import web
from app.web.security import ApiOnlyCORS, browser_boundary

# INFO everywhere: locally that includes the console-email OTP; in production the console
# provider is refused at boot, so no code is ever logged there. Render captures stdout.
logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Hold an ARQ pool so handlers can enqueue extraction jobs. Skipped under tests, and
    tolerant of an unreachable Redis (the job row persists and the worker sweep enqueues it) so the
    API still boots for self-host/dev without the worker stack."""
    check_production_runtime(settings)
    app.state.arq_pool = None
    if settings.environment.lower() != "test":
        try:
            app.state.arq_pool = await create_pool(RedisSettings.from_dsn(settings.redis_url))
        except Exception:  # noqa: BLE001
            logging.getLogger(__name__).warning(
                "ARQ pool unavailable; extraction jobs will not be auto-enqueued"
            )
    yield
    if app.state.arq_pool is not None:
        await app.state.arq_pool.close()


app = FastAPI(
    title="scanme",
    version="0.1.0",
    description="Open-source, single-tenant event lead-capture API.",
    lifespan=lifespan,
)
app.middleware("http")(browser_boundary)


@app.middleware("http")
async def prevent_private_response_caching(request: Request, call_next):
    """Tokens, contact data, and exports must never persist in intermediary caches.

    Apply to errors as well: validation bodies can echo submitted contact details.
    """
    response = await call_next(request)
    if request.url.path == "/v1" or request.url.path.startswith("/v1/"):
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


# Only mount CORS when origins are explicitly configured. A native bearer-token API needs no
# browser origins, and shipping allow_origins=["*"] with allow_credentials=True is invalid /
# unsafe — credentials are enabled solely for the configured origins (B8). It never applies
# to the cookie-authenticated /admin surface.
if settings.cors_origins:
    app.add_middleware(
        ApiOnlyCORS,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

# /health is unversioned (infra); everything else is mounted under /v1.
app.include_router(health.router)
for r in (auth.router, me.router, users.router, events.router, leads.router, stats.router,
          export.router, uploads.router):
    app.include_router(r, prefix="/v1")

app.mount("/admin", web)
