from pathlib import Path
from urllib.parse import urlsplit

from fastapi import Request
from fastapi.templating import Jinja2Templates

from app.config import settings
from app.core import company
from app.core.marketo_alert import no_alert_target
from app.core.web_sessions import SESSION_COOKIE, TRANSACTION_COOKIE, csrf_token

ASSET_ROOT = Path(__file__).resolve().parents[1]
templates = Jinja2Templates(directory=ASSET_ROOT / "templates" / "admin")


def page(request: Request, name: str, *, status_code: int = 200, **context):
    # Set by the boundary middleware for every portal request (spec COMP-2); the environment
    # fallback is reached only when that read failed because the database was unreachable.
    current = getattr(request.state, "company", None) or company.fallback()
    privacy = current.privacy_policy_url or ""
    # An environment fallback is still an untrusted link; do not emit javascript: URLs.
    try:
        valid_privacy = urlsplit(privacy).scheme == "https"
    except ValueError:
        valid_privacy = False
    if not valid_privacy:
        privacy = None
    # The masthead carries a sign-out form on every signed-in page, so each page can derive
    # the session-bound CSRF token itself (a page that passes one explicitly wins; same value).
    secret = request.cookies.get(SESSION_COOKIE, "")
    return templates.TemplateResponse(
        request=request,
        name=name,
        status_code=status_code,
        context={
            "company_name": current.display_name,
            "privacy_url": privacy,
            "support_email": current.support_email,
            # The Marketo banner (spec MKT-5 amendment); the template shows it to managers only.
            "marketo_on": settings.marketo_provider != "disabled",
            "marketo_health": getattr(request.state, "marketo_health", None),
            "marketo_health_unreadable": getattr(request.state, "marketo_health_unreadable", False),
            "no_alert_target": no_alert_target(settings),
            **({"csrf_token": csrf_token(secret)} if secret else {}),
            **context,
        },
    )


def set_cookie(response, name: str, value: str, max_age: int) -> None:
    response.set_cookie(
        name,
        value,
        max_age=max_age,
        path="/admin",
        secure=settings.admin_base_url.startswith("https:"),
        httponly=True,
        samesite="lax",
    )


def clear_cookie(response, name: str) -> None:
    response.delete_cookie(
        name,
        path="/admin",
        secure=settings.admin_base_url.startswith("https:"),
        httponly=True,
        samesite="lax",
    )


def error_page(request: Request, status_code: int, message: str | None = None, *, user=None):
    messages = {
        400: "This sign-in has expired or was already used. Start again.",
        401: "Your session ended. Sign in again to continue.",
        403: (
            "Contact your company owner for management access. "
            "Members can still use the iPhone app."
        ),
        404: "This page is unavailable.",
        405: "Use the page's form to continue.",
        409: "This email is already linked to another SSO identity. Contact your company owner.",
        413: "The submitted form is too large. Start again.",
        422: "Check the form and try again.",
        429: "Too many sign-in attempts. Wait before requesting a new code.",
        500: "The portal could not complete this request. Try again.",
        503: "Sign-in is temporarily unavailable. Try again or contact your company owner.",
    }
    response = page(
        request,
        "error.html",
        status_code=status_code,
        title="Access denied" if status_code == 403 else "Unable to continue",
        message=message or messages.get(status_code, messages[500]),
        user=user,
    )
    if status_code == 401:
        clear_cookie(response, SESSION_COOKIE)
    if status_code == 400:
        clear_cookie(response, TRANSACTION_COOKIE)
    return response
