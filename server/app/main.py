import logging
from contextlib import asynccontextmanager

from arq import create_pool
from arq.connections import RedisSettings
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.api import (
    admin_activity,
    auth,
    company,
    events,
    export,
    health,
    leads,
    me,
    stats,
    uploads,
    users,
)
from app.config import settings
from app.core.guardrails import check_production_runtime
from app.core.marketo import install_log_redaction
from app.core.marketo_alert import no_alert_target
from app.core.request_id import HEADER as REQUEST_ID_HEADER
from app.core.request_id import get_request_id, request_id_middleware
from app.web.app import web
from app.web.security import ApiOnlyCORS, browser_boundary

# INFO everywhere: locally that includes the console-email OTP; in production the console
# provider is refused at boot, so no code is ever logged there. Docker captures stdout.
logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
)
# Marketo traffic loggers only (spec MKT-1); the console-email line above stays readable.
# uvicorn configures its own handler before it imports this module (`python -m app.serve`,
# compose's `uvicorn app.main:app`), so that handler is covered here too.
install_log_redaction(logging.getLogger("uvicorn"))


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Hold an ARQ pool so handlers can enqueue extraction jobs. Skipped under tests, and
    tolerant of an unreachable Redis (the job row persists and the worker sweep enqueues it) so the
    API still boots for self-host/dev without the worker stack."""
    check_production_runtime(settings)
    if no_alert_target(settings):
        logging.getLogger(__name__).warning(
            "MARKETO_PROVIDER=live and ALERT_WEBHOOK_URL is not set: nothing alerts when the "
            "Marketo sync stalls or fails"
        )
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
app.middleware("http")(request_id_middleware)


@app.exception_handler(Exception)
async def unhandled_error(request: Request, exc: Exception):
    """The 500 body for an unexpected exception. It is built outside the other middleware, so
    the correlation ID and the no-store rule are re-applied here. AnswerUnexpectedErrors below
    sends it; Starlette's own 500 path calls it only if that middleware fails itself."""
    return JSONResponse(
        {"detail": "internal server error"},
        status_code=500,
        headers={
            REQUEST_ID_HEADER: get_request_id(request),
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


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


class AnswerUnexpectedErrors:
    """Answer an unexpected exception with the 500 above, log its traceback, and do not raise
    it any further.

    Starlette's ServerErrorMiddleware sends the 500 and then re-raises, and uvicorn closes the
    connection when an exception reaches it after a response. That closed connection is still
    in Caddy's keep-alive pool for a moment, and Caddy does not retry a POST that fails on it, so
    the next request (maybe another person's) got a 502 and never reached the api. Caught here,
    the connection stays open. This is the outermost middleware, so every response passes
    through it. An exception after the response started is raised as before: that response is
    incomplete, and the connection must close."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started = False

        async def tracked(message):
            nonlocal started
            started = started or message["type"] == "http.response.start"
            await send(message)

        try:
            await self.app(scope, receive, tracked)
        except Exception as exc:
            if started:
                raise
            request = Request(scope, receive)
            # The path only: a query string can hold a sign-in code or state.
            logging.getLogger(__name__).exception(
                "unhandled error in %s %s (%s %s)",
                scope["method"], scope["path"], REQUEST_ID_HEADER, get_request_id(request),
            )
            response = await unhandled_error(request, exc)
            await response(scope, receive, send)


# Added last, so it wraps every other middleware, CORS included.
app.add_middleware(AnswerUnexpectedErrors)

# /health is unversioned (infra); everything else is mounted under /v1.
app.include_router(health.router)
for r in (auth.router, me.router, users.router, events.router, leads.router, stats.router,
          export.router, uploads.router, admin_activity.router, company.router):
    app.include_router(r, prefix="/v1")

app.mount("/admin", web)
