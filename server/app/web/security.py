"""Headers and access-log redaction for the browser surface, including error responses."""

import logging

from fastapi import Request
from fastapi.middleware.cors import CORSMiddleware

from app.config import settings
from app.core import company, marketo_sync
from app.core.web_sessions import SESSION_COOKIE, configuration_problems, signed_in_manager
from app.database import SessionLocal
from app.web.views import error_page


class RedactAdminQuery(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        # Uvicorn's access log arguments are (client, method, path+query, version, status).
        # Keep the useful request path/status; never log OIDC codes or state from query strings.
        if isinstance(record.args, tuple) and len(record.args) == 5:
            client, method, target, version, status = record.args
            if isinstance(target, str) and target.split("?", 1)[0].startswith("/admin"):
                record.args = (client, method, target.split("?", 1)[0], version, status)
        return True


logging.getLogger("uvicorn.access").addFilter(RedactAdminQuery())


class ApiOnlyCORS:
    """CORS for the bearer-token API only. The browser portal is same-origin and cookie
    authenticated, so a configured API origin must never be allowed to read its pages (which
    carry CSRF tokens) or answer its preflights. Wraps Starlette's middleware rather than
    reimplementing it."""

    def __init__(self, app, **options):
        self.app = app
        self.cors = CORSMiddleware(app, **options)

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "") if scope["type"] == "http" else ""
        if path == "/admin" or path.startswith("/admin/"):
            await self.app(scope, receive, send)
        else:
            await self.cors(scope, receive, send)


async def _attach_company(request: Request) -> None:
    """Resolve the effective company for every portal page, including error pages for paths no
    route matches, so a saved name (or a deliberately cleared privacy link) is never replaced by
    the environment fallback. Best effort: templates fall back if the database is unreachable."""
    try:
        async with SessionLocal() as db:
            request.state.company = await company.effective(db)
    except Exception:  # noqa: BLE001 — the page still renders, with environment values
        logging.getLogger(__name__).warning("company settings unavailable for a portal page")


async def _attach_marketo_health(request: Request) -> None:
    """The Marketo health for the banner on every portal page (spec MKT-5 amendment). Read only
    with Marketo on and for a live owner or admin session, so a made-up cookie costs one indexed
    lookup, not the health queries. A failed read is flagged, so the banner says the health is
    unknown instead of showing nothing."""
    secret = request.cookies.get(SESSION_COOKIE, "")
    if settings.marketo_provider == "disabled" or not secret:
        return
    try:
        async with SessionLocal() as db:
            if await signed_in_manager(db, secret) is None:
                return
            request.state.marketo_health = await marketo_sync.health(db)
    except Exception as exc:  # noqa: BLE001 — the page still renders, and says health is unknown
        logging.getLogger(__name__).warning(
            "marketo health unavailable for a portal page (%s)", type(exc).__name__
        )
        request.state.marketo_health_unreadable = True


async def browser_boundary(request: Request, call_next):
    path = request.url.path
    if not (path == "/admin" or path.startswith("/admin/")):
        return await call_next(request)
    if not path.startswith("/admin/static/"):
        await _attach_company(request)
    if not settings.admin_portal_enabled:
        response = error_page(request, 404)
    elif configuration_problems(settings):
        response = error_page(request, 503)
    elif len(request.scope.get("query_string", b"")) > 8192:
        response = error_page(request, 400)
    else:
        if not path.startswith("/admin/static/"):
            await _attach_marketo_health(request)
        try:
            response = await call_next(request)
        # Defense in depth: the mounted portal app's own handler normally answers first, so
        # this branch only fires for a failure outside it (e.g. in the mount itself).
        except Exception as exc:  # noqa: BLE001 — no bodies/cookies/provider details in logs
            logging.getLogger(__name__).error("admin request failed (%s)", type(exc).__name__)
            response = error_page(request, 500)
    if path.startswith("/admin/static/") and response.status_code == 200:
        response.headers["Cache-Control"] = "public, max-age=3600"
    else:
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    # no-referrer makes browser form POSTs send Origin: null. Keep same-origin forms
    # verifiable, while suppressing cross-origin referrers and every callback referrer.
    response.headers["Referrer-Policy"] = (
        "no-referrer" if path == "/admin/auth/oidc/callback" else "same-origin"
    )
    response.headers["Content-Security-Policy"] = (
        "default-src 'none'; style-src 'self'; script-src 'self'; img-src 'self'; "
        "connect-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
    )
    return response
