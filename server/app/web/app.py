import asyncio
import base64
import hashlib
import hmac
import logging
import math
import uuid
from datetime import date, datetime, time
from urllib.parse import parse_qsl, urlencode
from zoneinfo import ZoneInfo, available_timezones

from botocore.exceptions import ClientError
from cryptography.fernet import InvalidToken
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import EmailStr, TypeAdapter, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.config import settings
from app.core import (
    auth,
    company,
    consent,
    enrichment_jobs,
    idempotency,
    lead_views,
    marketo,
    marketo_alert,
    marketo_assets,
    marketo_sync,
    oidc,
    security,
    stats,
    storage,
    storage_usage,
)
from app.core import events as configuration
from app.core import export as exports
from app.core import leads as corrections
from app.core import photo_cleanup as cleanup
from app.core import users as team
from app.core import web_sessions as sessions
from app.core.marketo import MarketoError
from app.core.qualifiers import answered
from app.core.request_id import get_request_id
from app.database import SessionLocal, get_db
from app.deps import CurrentUser
from app.models import Event, EventCustomField, ExtractionJob, Lead, PhotoCleanup, User
from app.schemas import EmailStartRequest, LeadEnrichmentOut
from app.web.views import ASSET_ROOT, clear_cookie, error_page, page, set_cookie

web = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
web.mount("/static", StaticFiles(directory=ASSET_ROOT / "static" / "admin"), name="admin-static")


@web.middleware("http")
async def sanitize_unexpected_errors(request: Request, call_next):
    # Catch inside the mounted application's ServerErrorMiddleware, before it sends
    # its own response and re-raises an exception (which could contain form values).
    try:
        return await call_next(request)
    except Exception as exc:  # noqa: BLE001
        logging.getLogger(__name__).error("admin request failed (%s)", type(exc).__name__)
        return error_page(request, 500)


async def _navigating_user(request: Request) -> User | None:
    """Who an error page may show the portal navigation to. Any doubt, including a database
    that is down, shows the signed-out page instead."""
    try:
        async with SessionLocal() as db:
            return await sessions.signed_in_manager(db, session_secret(request))
    except Exception:  # noqa: BLE001 — chrome only; never turn an error page into a 500
        return None


@web.exception_handler(StarletteHTTPException)
async def http_error(request: Request, exc: StarletteHTTPException):
    # Every page read that finds no live session lands here, so this is the one place that
    # sends a signed-out browser to sign-in instead of a dead end (the sign-in page says the
    # session ended). A form post keeps its 401 page: a redirect would drop what was typed.
    if exc.status_code == 401 and request.method in ("GET", "HEAD"):
        response = RedirectResponse("/admin/auth/sign-in?ended=1", status_code=303)
        clear_cookie(response, sessions.SESSION_COOKIE)
        return response
    # Do not reflect request values or provider exception messages. A signed-in manager keeps
    # the navigation; a session or sign-in failure (401, 400) is by definition signed out.
    user = None if exc.status_code in (400, 401) else await _navigating_user(request)
    if exc.detail == "csrf_failed":
        return error_page(
            request,
            403,
            "This request could not be verified. Reopen the form and try again.",
            user=user,
        )
    if exc.detail == "email_taken":
        return error_page(
            request,
            409,
            "Another lead in this event already uses that email. Go back and change it.",
            user=user,
        )
    return error_page(request, exc.status_code, user=user)


@web.exception_handler(RequestValidationError)
async def validation_error(request: Request, exc: RequestValidationError):
    return error_page(request, 422, user=await _navigating_user(request))


class Refused(Exception):
    """A rendered refusal (422/409 page) raised out of the request so the transaction rolls
    back: a handler that *returned* the page would commit whatever the refused operation had
    already assigned."""

    def __init__(self, response):
        self.response = response


@web.exception_handler(Refused)
async def refused(request: Request, exc: Refused):
    return exc.response


class FormData(dict):
    """A parsed form that also keeps repeated names (checkbox groups) in order."""

    def __init__(self, entries):
        super().__init__(entries)
        self._entries = list(entries)

    def getlist(self, name: str) -> list[str]:
        return [v for k, v in self._entries if k == name]


async def checked_form(request: Request, secret: str, *, multi: bool = False) -> dict[str, str]:
    """Parse and check a portal form. Forms hold at most 12 fields, except a `multi` form (the
    lead correction form: one control per question, and checkbox groups repeat a name), which
    may hold 512 entries; every form stays under 16 KiB. A save over either limit is refused (422
    or 413) and nothing is written; an event's 40 active questions with realistic answers stay
    well under both."""
    # Exactly one Origin, and it must match: a second header riding along (via a splitting
    # intermediary) must not pass on the strength of the first, as with `state` on the callback.
    if request.headers.getlist("origin") != [settings.admin_base_url]:
        raise HTTPException(403, "csrf_failed")
    if request.headers.get("sec-fetch-site") not in {None, "same-origin", "none"}:
        raise HTTPException(403, "csrf_failed")
    if (
        request.headers.get("content-type", "").split(";", 1)[0]
        != "application/x-www-form-urlencoded"
    ):
        raise HTTPException(422)
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > 16_384:
            raise HTTPException(413)
    try:
        entries = parse_qsl(
            body.decode(),
            max_num_fields=512 if multi else 12,
            keep_blank_values=True,
            errors="strict",
        )
    except (ValueError, UnicodeError) as exc:
        raise HTTPException(422) from exc
    data = FormData(entries) if multi else dict(entries)
    if not multi and len(data) != len(entries):
        raise HTTPException(422)
    actual = data.get("csrf_token", "")
    if not secret or not hmac.compare_digest(actual.encode(), sessions.csrf_token(secret).encode()):
        raise HTTPException(403, "csrf_failed")
    return data


def transaction_secret(request: Request) -> str:
    return request.cookies.get(sessions.TRANSACTION_COOKIE, "")


def session_secret(request: Request) -> str:
    return request.cookies.get(sessions.SESSION_COOKIE, "")


def login_page(request: Request, secret: str, *, status_code=200, error=None, notice=None):
    return page(
        request,
        "login.html",
        status_code=status_code,
        csrf_token=sessions.csrf_token(secret),
        oidc_enabled=settings.web_oidc_enabled,
        email_enabled=settings.email_otp_enabled,
        error=error,
        notice=notice,
    )


@web.get("/auth/sign-in")
async def sign_in(request: Request, db: AsyncSession = Depends(get_db, scope="function")):
    # A code this browser already asked for rides along, so "start again" cannot strand it.
    pending = await sessions.take_pending_email(db, transaction_secret(request))
    secret = await sessions.create_transaction(db, pending)
    ended = request.query_params.get("ended") == "1"
    response = login_page(
        request, secret, notice="Your session ended. Sign in again." if ended else None
    )
    set_cookie(response, sessions.TRANSACTION_COOKIE, secret, sessions.TRANSACTION_TTL)
    return response


@web.get("/")
async def home(request: Request, db: AsyncSession = Depends(get_db, scope="function")):
    """Events is the default landing page (spec §4); `/admin/` renders it in place so a
    bookmark, an expiry probe, and the sign-in redirect all land on the same page."""
    return await events_page(request, db)


@web.post("/auth/email/start")
async def email_start(request: Request, db: AsyncSession = Depends(get_db, scope="function")):
    secret = transaction_secret(request)
    data = await checked_form(request, secret)
    # A double submit, or a repeat request from a browser already on the code step, must not
    # 400 (which clears the cookie and orphans the code): both purposes are valid here.
    transaction = await sessions.get_transaction(db, secret, ("login", "email"))
    if not settings.email_otp_enabled:
        raise HTTPException(404)
    try:
        email = str(EmailStartRequest(email=data.get("email", "")).email)
    except ValidationError:
        return login_page(
            request, secret, status_code=422, error="Enter a valid work email address."
        )
    try:
        proof = await auth.start_email_code(db, email)
    except HTTPException as exc:
        if exc.status_code == 429 and await _resume_pending_code(db, transaction, email):
            return RedirectResponse("/admin/auth/email/code?resumed=1", status_code=303)
        wait = _wait_phrase(settings.otp_resend_interval_seconds)
        messages = {
            403: "This email domain is not permitted. Use your company email address.",
            401: "This account cannot sign in. Contact your company owner.",
            429: f"A code was sent to this address less than {wait} ago. "
            f"Wait {wait}, then request another.",
        }
        return login_page(
            request,
            secret,
            status_code=exc.status_code,
            error=messages.get(exc.status_code, "Sign-in is temporarily unavailable."),
        )
    transaction.purpose = "email"
    transaction.encrypted_payload = sessions.protect_payload({"auth_request_id": str(proof.id)})
    return RedirectResponse("/admin/auth/email/code", status_code=303)


def _wait_phrase(seconds: int) -> str:
    if seconds == 60:
        return "a minute"
    if seconds % 60 == 0:
        return f"{seconds // 60} minutes"
    return f"{seconds} second{'s' if seconds != 1 else ''}"


async def _resume_pending_code(db: AsyncSession, transaction, email: str) -> bool:
    """Send the browser back to the code it already holds instead of the throttle error. Only
    the transaction that requested the code carries its id, so another browser typing the same
    address gets the throttle message and no path to the pending code."""
    if not transaction.encrypted_payload:
        return False
    try:
        proof_id = uuid.UUID(sessions.read_payload(transaction)["auth_request_id"])
    except (InvalidToken, ValueError, KeyError, TypeError):
        return False
    if not await auth.code_pending(db, proof_id, email):
        return False
    transaction.purpose = "email"
    return True


@web.get("/auth/email/code")
async def email_code(request: Request, db: AsyncSession = Depends(get_db, scope="function")):
    secret = transaction_secret(request)
    await sessions.get_transaction(db, secret, "email")
    if not settings.email_otp_enabled:
        raise HTTPException(404)
    resumed = request.query_params.get("resumed") == "1"
    return code_page(
        request,
        secret,
        notice="We already sent a code to this address. Enter that code." if resumed else None,
    )


def code_page(request: Request, secret: str, *, status_code=200, error=None, notice=None):
    return page(
        request,
        "code.html",
        status_code=status_code,
        csrf_token=sessions.csrf_token(secret),
        # The carried payload's read TTL is TRANSACTION_TTL, so the page cannot outlive it.
        code_ttl=_wait_phrase(min(settings.otp_ttl_seconds, sessions.TRANSACTION_TTL)),
        # Local development prints codes to the api log (`make otp`); no email is sent.
        code_in_log=settings.email_provider == "console" and settings.environment == "development",
        error=error,
        notice=notice,
    )


async def complete_sign_in(request: Request, db: AsyncSession, user: User):
    secret = await sessions.issue_session(db, user.id, session_secret(request))
    if secret is None:
        response = error_page(request, 403)
        clear_cookie(response, sessions.SESSION_COOKIE)
    else:
        response = RedirectResponse("/admin/", status_code=303)
        set_cookie(response, sessions.SESSION_COOKIE, secret, sessions.ABSOLUTE_TTL)
    clear_cookie(response, sessions.TRANSACTION_COOKIE)
    return response


@web.post("/auth/email/verify")
async def email_verify(request: Request, db: AsyncSession = Depends(get_db, scope="function")):
    secret = transaction_secret(request)
    data = await checked_form(request, secret)
    transaction = await sessions.get_transaction(db, secret, "email")
    if not settings.email_otp_enabled:
        raise HTTPException(404)
    code = data.get("code", "").strip()
    if len(code) != 6 or not code.isascii() or not code.isdigit():
        return code_page(
            request, secret, status_code=422, error="Enter the six-digit code from your email."
        )
    try:
        payload = sessions.read_payload(transaction)
        proof_id = uuid.UUID(payload["auth_request_id"])
    except (InvalidToken, ValueError, KeyError):
        await db.delete(transaction)
        return error_page(request, 400)
    result = await auth.verify_email_code(db, proof_id, code)
    if isinstance(result, HTTPException):
        if result.status_code == 401 and result.detail == "incorrect code":
            return code_page(
                request, secret, status_code=401, error="That code was not accepted. Try again."
            )
        await db.delete(transaction)
        response = error_page(request, result.status_code)
        clear_cookie(response, sessions.TRANSACTION_COOKIE)
        return response
    await db.delete(transaction)
    await db.flush()  # consume the proof/context before issuing a management session
    return await complete_sign_in(request, db, result)


@web.post("/auth/oidc/start")
async def oidc_start(request: Request, db: AsyncSession = Depends(get_db, scope="function")):
    secret = transaction_secret(request)
    await checked_form(request, secret)
    transaction = await sessions.get_transaction(db, secret, "login")
    if not settings.web_oidc_enabled:
        raise HTTPException(404)
    try:
        discovery = await sessions.web_discovery()
    except oidc.OIDCConfigError:
        return error_page(request, 503)
    state = security.generate_refresh_token()
    nonce = security.generate_refresh_token()
    verifier = security.generate_refresh_token()
    transaction.purpose = "oidc"
    transaction.encrypted_payload = sessions.protect_payload(
        {
            "state": state,
            "nonce": nonce,
            "verifier": verifier,
            "client_id": settings.web_oidc_client_id,
            "redirect_uri": settings.web_oidc_redirect_uri,
            "issuer": settings.oidc_issuer,
        }
    )
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=")
    query = urlencode(
        {
            "response_type": "code",
            "client_id": settings.web_oidc_client_id,
            "redirect_uri": settings.web_oidc_redirect_uri,
            "scope": " ".join(oidc.SCOPES),
            "state": state,
            "nonce": nonce,
            "code_challenge": challenge.decode(),
            "code_challenge_method": "S256",
            "response_mode": "query",
        }
    )
    separator = "&" if "?" in discovery.authorization_endpoint else "?"
    # A form redirect to another origin is blocked by form-action 'self' in Chromium.
    # Render a local handoff document; a local script enhances its ordinary SSO link.
    return page(
        request,
        "oidc_redirect.html",
        authorization_url=discovery.authorization_endpoint + separator + query,
    )


@web.get("/auth/oidc/callback")
async def oidc_callback(request: Request, db: AsyncSession = Depends(get_db, scope="function")):
    transaction = await sessions.get_transaction(db, transaction_secret(request), "oidc")
    if not settings.web_oidc_enabled:
        raise HTTPException(404)
    try:
        payload = sessions.read_payload(transaction)
    except (InvalidToken, ValueError):
        await db.delete(transaction)
        return error_page(request, 400)
    params = request.query_params
    valid_state = len(params.getlist("state")) == 1 and hmac.compare_digest(
        params["state"].encode(), payload["state"].encode()
    )
    if not valid_state:
        raise HTTPException(400)
    # A valid browser-bound callback consumes the transaction even on provider/identity failure.
    await db.delete(transaction)
    await db.flush()
    if (
        len(params.getlist("code")) != 1
        or not 1 <= len(params["code"]) <= 4096
        or "error" in params
        or payload["client_id"] != settings.web_oidc_client_id
        or payload["redirect_uri"] != settings.web_oidc_redirect_uri
        or payload["issuer"] != settings.oidc_issuer
        or ("iss" in params and params["iss"] != settings.oidc_issuer)
    ):
        return error_page(request, 400)
    try:
        await sessions.web_discovery()
        identity = await oidc.sign_in(
            params["code"],
            payload["verifier"],
            client=sessions.oidc_client(),
            nonce=payload["nonce"],
        )
        user = await auth.oidc_user(db, identity)
    except oidc.OIDCConfigError:
        return error_page(request, 503)
    except oidc.OIDCAuthError:
        return error_page(request, 401, "SSO could not verify this sign-in. Start again.")
    except HTTPException as exc:
        return error_page(request, exc.status_code)
    return await complete_sign_in(request, db, user)


# --- Company (spec COMP-1/COMP-2) --------------------------------------------------------- #

_TIMEZONES = sorted(available_timezones())  # the zone database does not change per request


def _company_page(
    request: Request,
    user: User,
    current: company.Company,
    *,
    values: dict,
    expected_revision: int,
    status_code: int = 200,
    error: str | None = None,
    marketo_connection: marketo_sync.ConnectionSummary,
    programs: marketo_assets.Summary | None,
    conflict: company.Company | None = None,
    saved: bool = False,
    refresh: str | None = None,
):
    # On a conflict, say which of the colleague's values differ from what the admin typed, so
    # "save again to replace them" is an informed choice rather than a diff by eye.
    differs = set()
    if conflict is not None:
        for field in company.EDITABLE:
            mine = values.get(field)
            theirs = getattr(conflict, field)
            if field in company.BOOLEAN:
                if bool(mine) != bool(theirs):
                    differs.add(field)
            elif (str(mine or "")).strip() != str(theirs or ""):
                differs.add(field)
    return page(
        request,
        "company.html",
        status_code=status_code,
        user=user,
        csrf_token=sessions.csrf_token(session_secret(request)),
        current=current,
        values=values,
        expected_revision=expected_revision,
        error=error,
        conflict=conflict,
        differs=differs,
        public_fields=company.PUBLIC,
        # A re-rendered form (conflict or validation error) holds unsaved entries: the
        # unsaved-changes warning must be armed from the start, not wait for another keystroke.
        dirty=conflict is not None or error is not None,
        saved=saved,
        timezones=_TIMEZONES,
        marketo_connection=marketo_connection,
        simulated=marketo_connection.provider == "stub",
        first_seen_local=_human(marketo_connection.first_seen_at, current.default_timezone),
        fields_checked_local=_human(
            marketo_connection.fields_checked_at, current.default_timezone
        ),
        programs=programs,
        programs_as_of=_human(programs and programs.refreshed_at, current.default_timezone),
        programs_stop=programs and programs.stop and marketo_assets.stop_message(programs.stop),
        programs_stopped_at=_human(programs and programs.stopped_at, current.default_timezone),
        folder_depth=marketo_assets.FOLDER_DEPTH,
        refresh=refresh if refresh in _REFRESH_OUTCOMES else None,
        cooldown_minutes=marketo_assets.COOLDOWN_SECONDS // 60,
    )


# What "Refresh list" can answer (marketo_assets.request_refresh); anything else shows nothing.
_REFRESH_OUTCOMES = frozenset({"queued", "cooldown", "unavailable", "off"})


_COMPANY_LABELS = {
    "display_name": "Company name",
    "privacy_policy_url": "Privacy policy URL",
    "support_email": "Support email",
    "default_timezone": "Default time zone",
}
# Core's refusals name the field by its key ("privacy_policy_url must be ..."), which suits the
# API; the form says the same thing in its own field labels.
_COMPANY_ERRORS = {
    "display_name": "Enter a company name of 1 to 200 characters.",
    "privacy_policy_url": (
        "Enter a privacy policy URL that starts with https://, or leave it empty."
    ),
    "support_email": "Enter a valid support email address, or leave it empty.",
    "default_timezone": "Choose a default time zone from the list, for example Europe/London.",
}


def _company_error(message: str) -> str:
    field = message.split(" ", 1)[0]
    if field in _COMPANY_LABELS and message.endswith("unsupported control characters"):
        return f"Remove the hidden or control characters from {_COMPANY_LABELS[field]}."
    return _COMPANY_ERRORS.get(field, "Check the form and try again.")


def _company_values(current: company.Company) -> dict:
    return {field: getattr(current, field) for field in company.EDITABLE}


@web.get("/company")
async def company_page(request: Request, db: AsyncSession = Depends(get_db, scope="function")):
    if not session_secret(request):  # a bookmarked page after expiry goes to sign-in, like home
        return RedirectResponse("/admin/auth/sign-in", status_code=303)
    _, user = await sessions.current_session(db, session_secret(request))
    current = await company.effective(db)
    # The flash names the revision it saved; a stale or forged link shows nothing.
    return _company_page(
        request,
        user,
        current,
        values=_company_values(current),
        expected_revision=current.revision,
        marketo_connection=await marketo_sync.connection_summary(db),
        programs=await marketo_assets.summary(db),
        saved=current.revision > 0
        and request.query_params.get("saved") == str(current.revision),
        refresh=request.query_params.get("refresh"),
    )


@web.post("/company")
async def company_save(
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    request_id: str = Depends(get_request_id),
):
    secret = session_secret(request)
    data = await checked_form(request, secret)
    _, user = await sessions.current_session(db, secret)
    try:
        expected = int(data.get("expected_revision", ""))
    except ValueError as exc:
        raise HTTPException(400) from exc
    # Every field is submitted every time (an unchecked box is simply absent), so this is a
    # full save of the form as the admin saw it; the revision check keeps it from clobbering
    # a colleague's newer save.
    changes = {
        field: data.get(field, "") for field in company.EDITABLE if field not in company.BOOLEAN
    }
    for field in company.BOOLEAN:
        changes[field] = data.get(field) == "on"  # an unchecked box is simply absent
    current = await company.effective(db)
    try:
        saved = await company.save(
            db,
            actor_id=user.id,
            request_id=request_id,
            expected_revision=expected,
            changes=changes,
        )
    except ValueError as exc:
        # Keep the revision the admin saw: a corrected resubmit must still be checked against
        # a colleague's save that landed in between, not quietly upgraded past it.
        return _company_page(
            request,
            user,
            current,
            values=changes,
            expected_revision=expected,
            marketo_connection=await marketo_sync.connection_summary(db),
            programs=await marketo_assets.summary(db),
            status_code=422,
            error=_company_error(str(exc)),
        )
    except company.CompanyChanged:
        # Saving again from the conflict page deliberately replaces the colleague's values.
        return _company_page(
            request,
            user,
            current,
            values=changes,
            expected_revision=current.revision,
            marketo_connection=await marketo_sync.connection_summary(db),
            programs=await marketo_assets.summary(db),
            status_code=409,
            conflict=current,
        )
    return RedirectResponse(f"/admin/company?saved={saved.revision}", status_code=303)


@web.post("/company/marketo-programs/refresh")
async def company_refresh_programs(request: Request):
    """Refresh list: queue a program cache refresh on the Marketo worker. It calls Redis, not
    Marketo, and holds no transaction while it does."""
    secret = session_secret(request)
    await checked_form(request, secret)
    async with SessionLocal() as db, db.begin():
        await _manager(request, db)
    outcome = await marketo_assets.request_refresh()
    return RedirectResponse(f"/admin/company?refresh={outcome}#programs-title", status_code=303)


# --- Events (spec EVT-1/EVT-2/EVT-3) ------------------------------------------------------- #

_EVENT_FORM_FIELDS = (
    "name",
    "starts_at",
    "ends_at",
    "timezone",
    "location",
    "description",
    "campaign_name",
)


async def _manager(request: Request, db: AsyncSession) -> User:
    _, user = await sessions.current_session(db, session_secret(request))
    return user


async def _event_or_404(db: AsyncSession, event_id: uuid.UUID) -> Event:
    event = (await db.execute(select(Event).where(Event.id == event_id))).scalar_one_or_none()
    if event is None:
        raise HTTPException(404)
    return event


def _event_changes(data: dict) -> dict:
    """Form fields to a change set: blank optional text clears; dates are calendar days."""
    changes: dict = {}
    for field in _EVENT_FORM_FIELDS:
        value = (data.get(field) or "").strip()
        if field in ("ends_at", "location", "description", "campaign_name"):
            changes[field] = value or None
        else:
            changes[field] = value
    for field in ("starts_at", "ends_at"):
        if changes.get(field):
            try:
                changes[field] = date.fromisoformat(changes[field])
            except ValueError as exc:
                raise configuration.EventInvalid(f"{field} must be a date (YYYY-MM-DD)") from exc
    if not changes["starts_at"]:
        raise configuration.EventInvalid("Enter a start date.")
    changes["leaderboard_enabled"] = data.get("leaderboard_enabled") == "on"
    changes["auto_enrich"] = data.get("auto_enrich") == "on"
    return changes


def _event_differs(values: dict, current: Event) -> set[str]:
    """Which of the admin's entries differ from the row a colleague saved, so the conflict
    panel can point at them instead of leaving six values to eyeball (spec EVT-3)."""
    def text(value):
        return (value or "").strip() or None

    differs = set()
    if text(values.get("name")) != current.name:
        differs.add("name")
    dates = (
        text(values.get("starts_at")),
        text(values.get("ends_at")),
        text(values.get("timezone")) or current.timezone,
    )
    if dates != (
        current.starts_at.isoformat(),
        current.ends_at.isoformat() if current.ends_at else None,
        current.timezone,
    ):
        differs.add("dates")
    for field in ("location", "description"):
        if text(values.get(field)) != getattr(current, field):
            differs.add(field)
    if text(values.get("campaign_name")) != configuration.campaign_for(current):
        differs.add("campaign_name")
    if bool(values.get("leaderboard_enabled")) != current.leaderboard_enabled:
        differs.add("leaderboard_enabled")
    if bool(values.get("auto_enrich")) != current.auto_enrich:
        differs.add("auto_enrich")
    return differs


def _event_form(
    request: Request,
    user: User,
    *,
    mode: str,
    values: dict,
    event: Event | None = None,
    source: Event | None = None,
    expected_revision: int | None = None,
    status_code: int = 200,
    error: str | None = None,
    conflict: Event | None = None,
    saved: bool = False,
    armed: bool = True,
    program: marketo_assets.PickerProgram | None = None,
    linked: tuple[uuid.UUID | None, str | None] | None = None,
):
    return page(
        request,
        "event_form.html",
        status_code=status_code,
        user=user,
        csrf_token=sessions.csrf_token(session_secret(request)),
        mode=mode,
        values=values,
        event=event,
        source=source,
        expected_revision=expected_revision,
        error=error,
        conflict=conflict,
        differs=_event_differs(values, conflict) if conflict is not None else set(),
        conflict_campaign=conflict and configuration.campaign_for(conflict),
        # With a program set and Checked, the campaign is its name and the field is read-only.
        program_campaign=event and configuration.program_campaign(event),
        sfdc_campaign=event and configuration.sfdc_campaign_name(event),
        saved=saved,
        # A re-rendered form (conflict or error) holds unsaved entries: arm the warning. A
        # refused Archive or Restore shows the current values, so it holds none (`armed`).
        dirty=armed and (conflict is not None or error is not None),
        timezones=_TIMEZONES,
        consent_basis=configuration.DEFAULT_CONSENT_BASIS,
        notice_version=configuration.DEFAULT_NOTICE_VERSION,
        form_token=uuid.uuid4(),
        enrichment_provider=settings.enrichment_provider,
        program=program,
        linked=linked,
    )


def _event_dates(event: Event) -> str:
    """Calendar days as people write them: "May 3, 2027", "May 3–5, 2027"."""
    start, end = event.starts_at, event.ends_at
    if end is None or end == start:
        return f"{start:%b} {start.day}, {start.year}"
    if (start.year, start.month) == (end.year, end.month):
        return f"{start:%b} {start.day}–{end.day}, {start.year}"
    if start.year == end.year:
        return f"{start:%b} {start.day} – {end:%b} {end.day}, {start.year}"
    return f"{start:%b} {start.day}, {start.year} – {end:%b} {end.day}, {end.year}"


def _zone_name(timezone: str, on: date) -> str:
    """An IANA zone as people say it, for example "Los Angeles time (PDT)" on that day."""
    abbreviation = datetime.combine(on, time(12), ZoneInfo(timezone)).strftime("%Z")
    if abbreviation.startswith(("+", "-")):
        abbreviation = f"UTC{abbreviation}"  # a zone with no letters: "+04" reads as UTC+04
    if timezone.startswith("Etc/"):
        return abbreviation  # "Etc/GMT+5" names no place, and its sign reads backwards
    city = timezone.rsplit("/", 1)[-1].replace("_", " ")
    return abbreviation if city == abbreviation else f"{city} time ({abbreviation})"


def _human_time(value: datetime, timezone: str) -> str:
    """A moment in the event's zone: "May 4, 2027, 10:05 AM Los Angeles time (PDT)"."""
    local = value.astimezone(ZoneInfo(timezone))
    clock = local.strftime("%I:%M %p").lstrip("0")
    zone = _zone_name(timezone, local.date())
    return f"{local:%b} {local.day}, {local.year}, {clock} {zone}"


def _marketo_target(event: Event) -> str | None:
    """The event's Marketo program as the last passing Check saw it, for example "Visited Booth
    in evt_261118_example_summit (4821)"; None until a Check has read the program."""
    if event.marketo_program_id is None or not event.marketo_program_name:
        return None
    target = f"{event.marketo_program_name} ({event.marketo_program_id})"
    status = event.marketo_member_status
    return f"{status} in {target}" if status else target


def _event_values(event: Event) -> dict:
    return {
        "name": event.name,
        "starts_at": event.starts_at.isoformat(),
        "ends_at": event.ends_at.isoformat() if event.ends_at else "",
        "timezone": event.timezone,
        "location": event.location or "",
        "description": event.description or "",
        "campaign_name": configuration.campaign_for(event) or "",
        "leaderboard_enabled": event.leaderboard_enabled,
        "auto_enrich": event.auto_enrich,
    }


@web.get("/events")
async def events_page(request: Request, db: AsyncSession = Depends(get_db, scope="function")):
    if not session_secret(request):
        return RedirectResponse("/admin/auth/sign-in", status_code=303)
    user = await _manager(request, db)
    rows = (await db.execute(select(Event).order_by(Event.starts_at.desc()))).scalars().all()
    counts = await configuration.review_counts(db)
    reviews = {e.id: counts.get(e.id, 0) for e in rows}
    return page(
        request,
        "events.html",
        user=user,
        active=[e for e in rows if e.status == "active"],
        archived=[e for e in rows if e.status == "archived"],
        reviews=reviews,
        event_dates=_event_dates,
        zone_name=_zone_name,
        marketo_target=_marketo_target,
        from_marketo=marketo.connection_fingerprint(settings) is not None,
        campaign_for=configuration.campaign_for,
        sfdc_campaign=configuration.sfdc_campaign_name,
        saved={"archived": "Event archived.", "restored": "Event restored."}.get(
            request.query_params.get("saved", "")
        ),
    )


@web.get("/events/new")
async def event_new(request: Request, db: AsyncSession = Depends(get_db, scope="function")):
    if not session_secret(request):
        return RedirectResponse("/admin/auth/sign-in", status_code=303)
    user = await _manager(request, db)
    defaults = await company.effective(db)
    values = {
        "name": "",
        "starts_at": "",
        "ends_at": "",
        "timezone": defaults.default_timezone,
        "location": "",
        "description": "",
        "campaign_name": "",
        "leaderboard_enabled": defaults.default_leaderboard_enabled,
        "auto_enrich": False,
    }
    raw = request.query_params.get("program")
    if raw is None or marketo.connection_fingerprint(settings) is None:
        return _event_form(request, user, mode="new", values=values)
    # New from Marketo: the program's name, and the program; the dates stay for the admin
    # (Marketo's event programs carry none).
    program_id = _program_id(raw)
    program = (
        await marketo_assets.new_event_program(db, program_id)
        if isinstance(program_id, int)
        else None
    )
    if program is None:
        return _event_form(
            request, user, mode="new", values=values, status_code=404, error=_NOT_LISTED
        )
    # The program is the campaign (events.campaign_for): stored now, and after a passing Check
    # the program's name as Check read it.
    values |= {
        "name": program.name[:200],
        "campaign_name": program.name[:200],
        "marketo_program_id": str(program.program_id),
    }
    linked = await marketo_sync.linked_event(db, program.program_id)
    return _event_form(
        request,
        user,
        mode="new",
        values=values,
        program=program,
        linked=linked,
        status_code=409 if linked else 200,
    )


_NOT_LISTED = "That program is not in the Marketo program list. Choose one from New from Marketo."


@web.get("/events/new/marketo")
async def event_new_from_marketo(
    request: Request, db: AsyncSession = Depends(get_db, scope="function")
):
    """New from Marketo: the listed programs no event has yet. Read-only; no Marketo call."""
    if not session_secret(request):
        return RedirectResponse("/admin/auth/sign-in", status_code=303)
    user = await _manager(request, db)
    q = request.query_params.get("q", "").strip()[:100]
    programs = await marketo_assets.new_event_programs(db, q=q)
    if programs is None:
        raise HTTPException(404)
    defaults = await company.effective(db)
    return page(
        request,
        "event_from_marketo.html",
        user=user,
        simulated=settings.marketo_provider == "stub",
        programs=programs,
        as_of=_human(programs.refreshed_at, defaults.default_timezone),
        limit=marketo_assets.PICKER_LIMIT,
        q=q,
    )


@web.post("/events/new")
async def event_create(
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    request_id: str = Depends(get_request_id),
):
    secret = session_secret(request)
    data = await checked_form(request, secret)
    user = await _manager(request, db)
    values = {f: data.get(f, "") for f in _EVENT_FORM_FIELDS}
    values["leaderboard_enabled"] = data.get("leaderboard_enabled") == "on"
    values["auto_enrich"] = data.get("auto_enrich") == "on"
    # From New from Marketo: the event is created with its program. Ignored with Marketo off.
    raw_program = data.get("marketo_program_id", "").strip()
    if raw_program and marketo.connection_fingerprint(settings) is not None:
        values["marketo_program_id"] = raw_program
    try:
        form_token = uuid.UUID(data.get("form_token", ""))
    except ValueError as exc:
        raise HTTPException(400) from exc
    # A one-shot token: a double click or a browser retry lands on the first event instead of
    # creating a second (the same table lead ingest uses).
    try:
        claimed = await idempotency.claim(
            db, form_token, "create:" + "|".join(f"{f}={values[f]}" for f in values)
        )
    except idempotency.IdempotencyConflict as exc:
        raise HTTPException(exc.status_code) from exc
    with_program = "marketo_program_id" in values
    if claimed.is_replay:
        event_id = claimed.replay_body["event_id"]
        return RedirectResponse(
            f"/admin/events/{event_id}/marketo?created=1"
            if with_program
            else f"/admin/events/{event_id}?saved=1",
            status_code=303,
        )
    actor = CurrentUser(id=user.id, role=user.role)
    try:
        changes = _event_changes(data)
        event = await configuration.create(
            db,
            actor=actor,
            request_id=request_id,
            changed_fields=list(changes),
            **changes,
        )
        if with_program:
            # The same save as the event's Marketo page, in the same transaction: a program
            # another event has (or takes first, concurrently) refuses the whole create.
            await marketo_sync.set_marketo_settings(
                db,
                actor=actor,
                request_id=request_id,
                event_id=event.id,
                program_id=_program_id(values["marketo_program_id"]),
                member_status=None,
                hot_member_status=None,
                dry_run=False,
                enabled=False,
            )
    except configuration.EventInvalid as exc:
        await idempotency.release(db, claimed.receipt_id)
        return _event_form(
            request,
            user,
            mode="new",
            values=values,
            status_code=422,
            error=str(exc),
            program=await _shown_program(db, values),
        )
    except marketo_sync.MarketoSettingsInvalid as exc:
        # Raised, so the event row and the token's claim roll back with the refusal.
        linked = isinstance(exc, marketo_sync.ProgramLinked)
        raise Refused(
            _event_form(
                request,
                user,
                mode="new",
                values=values,
                status_code=409 if linked else 422,
                error=None if linked else str(exc),
                program=await _shown_program(db, values),
                linked=(exc.event_id, exc.event_name) if linked else None,
            )
        ) from None
    await idempotency.finish(db, claimed.receipt_id, 303, {"event_id": str(event.id)})
    if with_program:
        return RedirectResponse(f"/admin/events/{event.id}/marketo?created=1", status_code=303)
    return RedirectResponse(f"/admin/events/{event.id}?saved=1", status_code=303)


async def _shown_program(db: AsyncSession, values: dict):
    """The listed program a re-rendered New form names, when it still is one."""
    program_id = _program_id(values.get("marketo_program_id", ""))
    if not isinstance(program_id, int):
        return None
    return await marketo_assets.new_event_program(db, program_id)


@web.get("/events/{event_id}")
async def event_overview(
    event_id: uuid.UUID, request: Request, db: AsyncSession = Depends(get_db, scope="function")
):
    if not session_secret(request):
        return RedirectResponse("/admin/auth/sign-in", status_code=303)
    user = await _manager(request, db)
    event = await _event_or_404(db, event_id)
    summary = await stats.event_stats(db, event, stats.weights_from_settings())
    fields = await configuration.active_fields(db, event.id)  # one ordering rule everywhere
    return page(
        request,
        "event_overview.html",
        user=user,
        event=event,
        dates=_event_dates(event),
        zone=_zone_name(event.timezone, event.starts_at),
        counted=_human_time(summary.computed_at, event.timezone),
        summary=summary,
        review_count=await configuration.review_count(db, event.id),
        fields=fields,
        marketo_target=_marketo_target(event),
        saved=request.query_params.get("saved") == "1",
    )


@web.get("/events/{event_id}/settings")
async def event_settings(
    event_id: uuid.UUID, request: Request, db: AsyncSession = Depends(get_db, scope="function")
):
    if not session_secret(request):
        return RedirectResponse("/admin/auth/sign-in", status_code=303)
    user = await _manager(request, db)
    event = await _event_or_404(db, event_id)
    return _event_form(
        request,
        user,
        mode="settings",
        values=_event_values(event),
        event=event,
        expected_revision=event.configuration_revision,
        saved=request.query_params.get("saved") == str(event.configuration_revision),
    )


@web.post("/events/{event_id}/settings")
async def event_settings_save(
    event_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    request_id: str = Depends(get_request_id),
):
    secret = session_secret(request)
    data = await checked_form(request, secret)
    user = await _manager(request, db)
    event = await _event_or_404(db, event_id)
    try:
        expected = int(data.get("expected_revision", ""))
    except ValueError as exc:
        raise HTTPException(400) from exc
    action = data.get("action", "save")
    actor = CurrentUser(id=user.id, role=user.role)
    values = {f: data.get(f, "") for f in _EVENT_FORM_FIELDS}
    values["leaderboard_enabled"] = data.get("leaderboard_enabled") == "on"
    values["auto_enrich"] = data.get("auto_enrich") == "on"
    try:
        if action == "archive":
            changes = {"status": "archived"}
        elif action == "restore":
            changes = {"status": "active"}
        elif action == "save":
            try:
                changes = _event_changes(data)
            except configuration.EventInvalid:
                # Staleness is reported before validation on both transports (PR 4 rule):
                # the lock raises EventChanged first when a colleague saved in between.
                await configuration.lock_event(db, event.id, expected_revision=expected)
                raise
        else:
            raise HTTPException(422)
        updated = await configuration.update(
            db,
            actor=actor,
            request_id=request_id,
            event_id=event.id,
            expected_revision=expected,
            changes=changes,
        )
    except configuration.EventChanged:
        current = await _event_or_404(db, event_id)
        return _event_form(
            request,
            user,
            mode="settings",
            values=values if action == "save" else _event_values(current),
            event=current,
            expected_revision=current.configuration_revision,
            status_code=409,
            conflict=current,
            armed=(action == "save"),
        )
    except configuration.EventInvalid as exc:
        return _event_form(
            request,
            user,
            mode="settings",
            values=values,
            event=event,
            expected_revision=expected,
            status_code=422,
            error=str(exc),
        )
    if action in ("archive", "restore"):
        done = "archived" if action == "archive" else "restored"
        return RedirectResponse(f"/admin/events?saved={done}", status_code=303)
    return RedirectResponse(
        f"/admin/events/{event.id}/settings?saved={updated.configuration_revision}", status_code=303
    )


@web.get("/events/{event_id}/duplicate")
async def event_duplicate_form(
    event_id: uuid.UUID, request: Request, db: AsyncSession = Depends(get_db, scope="function")
):
    if not session_secret(request):
        return RedirectResponse("/admin/auth/sign-in", status_code=303)
    user = await _manager(request, db)
    source = await _event_or_404(db, event_id)
    values = {
        "name": "",
        "starts_at": "",
        "ends_at": "",
        "timezone": source.timezone,
        "location": source.location or "",
        "description": source.description or "",
        "campaign_name": "",  # cleared by default: a new event is usually a new campaign
        "leaderboard_enabled": source.leaderboard_enabled,
        "auto_enrich": source.auto_enrich,
    }
    return _event_form(
        request,
        user,
        mode="duplicate",
        values=values,
        source=source,
        expected_revision=source.configuration_revision,
    )


@web.post("/events/{event_id}/duplicate")
async def event_duplicate(
    event_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    request_id: str = Depends(get_request_id),
):
    secret = session_secret(request)
    data = await checked_form(request, secret)
    user = await _manager(request, db)
    source = await _event_or_404(db, event_id)
    try:
        expected = int(data.get("expected_revision", ""))
    except ValueError as exc:
        raise HTTPException(400) from exc
    values = {f: data.get(f, "") for f in _EVENT_FORM_FIELDS}
    values["leaderboard_enabled"] = data.get("leaderboard_enabled") == "on"
    values["auto_enrich"] = data.get("auto_enrich") == "on"
    try:
        form_token = uuid.UUID(data.get("form_token", ""))
    except ValueError as exc:
        raise HTTPException(400) from exc
    # A one-shot token: a double click or a browser retry replays the first result instead of
    # creating a second event (the same table lead ingest uses).
    payload = f"duplicate:{source.id}:" + "|".join(f"{f}={values[f]}" for f in values)
    try:
        claimed = await idempotency.claim(db, form_token, payload)
    except idempotency.IdempotencyConflict as exc:
        raise HTTPException(exc.status_code) from exc
    if claimed.is_replay:
        return RedirectResponse(
            f"/admin/events/{claimed.replay_body['event_id']}?saved=1", status_code=303
        )
    try:
        try:
            changes = _event_changes(data)
        except configuration.EventInvalid:
            # Staleness first, as on the settings form: a colleague's newer setup is the
            # thing to show, not a date typo on a copy of the old one.
            await configuration.lock_event(db, source.id, expected_revision=expected)
            raise
        timezone = changes["timezone"] or None
        # The form shows location, description, and the leaderboard switch pre-filled from the
        # source; whatever the admin submits is what the copy gets.
        event, _ = await configuration.duplicate(
            db,
            actor=CurrentUser(id=user.id, role=user.role),
            source_id=source.id,
            source_revision=expected,
            name=changes["name"],
            starts_at=changes["starts_at"],
            ends_at=changes["ends_at"],
            timezone=timezone,
            campaign_name=changes["campaign_name"],
            location=changes["location"],
            description=changes["description"],
            leaderboard_enabled=changes["leaderboard_enabled"],
            auto_enrich=changes["auto_enrich"],
            consent_basis=configuration.DEFAULT_CONSENT_BASIS,
            notice_version=configuration.DEFAULT_NOTICE_VERSION,
            request_id=request_id,
            changed_fields=[f for f in _EVENT_FORM_FIELDS] + ["leaderboard_enabled", "auto_enrich"],
        )
    except configuration.EventChanged:
        await idempotency.release(db, claimed.receipt_id)
        current = await _event_or_404(db, event_id)
        return _event_form(
            request,
            user,
            mode="duplicate",
            values=values,
            source=current,
            expected_revision=current.configuration_revision,
            status_code=409,
            conflict=current,
        )
    except configuration.EventInvalid as exc:
        await idempotency.release(db, claimed.receipt_id)
        return _event_form(
            request,
            user,
            mode="duplicate",
            values=values,
            source=source,
            expected_revision=expected,
            status_code=422,
            error=str(exc),
        )
    await idempotency.finish(db, claimed.receipt_id, 303, {"event_id": str(event.id)})
    return RedirectResponse(f"/admin/events/{event.id}?saved=1", status_code=303)


# --- Questions (spec FORM-1/FORM-2) --------------------------------------------------------- #

_FIELD_TYPES = (
    ("text", "Text"),
    ("number", "Number"),
    ("single_select", "Single choice"),
    ("multi_select", "Multiple choice"),
    ("boolean", "Yes / no"),
)


def _options_from_form(raw: str) -> list[str]:
    return [line.strip() for line in raw.replace("\r", "").split("\n") if line.strip()]



async def _questions_page(
    request: Request,
    db: AsyncSession,
    user: User,
    event: Event,
    *,
    status_code: int = 200,
    error: str | None = None,
    conflict: bool = False,
    saved: bool = False,
    draft: dict | None = None,
    row_draft: dict | None = None,
    restored: EventCustomField | None = None,
):
    everything = (
        await db.execute(
            select(EventCustomField)
            .where(EventCustomField.event_id == event.id)
            .order_by(EventCustomField.sort_order.asc(), EventCustomField.key.asc())
        )
    ).scalars().all()
    active = [f for f in everything if f.deleted_at is None and f.scope == "lead"]
    retired = [f for f in everything if f.deleted_at is not None and f.scope == "lead"]
    return page(
        request,
        "event_questions.html",
        status_code=status_code,
        user=user,
        event=event,
        active=active,
        retired=retired,
        field_types=_FIELD_TYPES,
        csrf_token=sessions.csrf_token(session_secret(request)),
        error=error,
        conflict=conflict,
        saved=saved,
        draft=draft or {"label": "", "field_type": "text", "options": "", "required": False},
        row_draft=row_draft,
        restored=restored,
        # Only the form holding the refused entries is armed: the Add form after a refused add,
        # the edited row after a refused edit (the template checks row_draft per row).
        add_dirty=draft is not None,
    )


@web.get("/events/{event_id}/questions")
async def event_questions(
    event_id: uuid.UUID, request: Request, db: AsyncSession = Depends(get_db, scope="function")
):
    if not session_secret(request):
        return RedirectResponse("/admin/auth/sign-in", status_code=303)
    user = await _manager(request, db)
    event = await _event_or_404(db, event_id)
    restored = None
    try:
        restored_id = uuid.UUID(request.query_params.get("restored", ""))
    except ValueError:
        restored_id = None
    if restored_id is not None:
        restored = (
            await db.execute(
                select(EventCustomField).where(
                    EventCustomField.id == restored_id, EventCustomField.event_id == event.id
                )
            )
        ).scalar_one_or_none()
    return await _questions_page(
        request,
        db,
        user,
        event,
        saved=request.query_params.get("saved") == str(event.configuration_revision),
        restored=restored,
    )


@web.post("/events/{event_id}/questions")
async def event_questions_save(
    event_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    request_id: str = Depends(get_request_id),
):
    secret = session_secret(request)
    data = await checked_form(request, secret)
    user = await _manager(request, db)
    event = await _event_or_404(db, event_id)
    try:
        expected = int(data.get("expected_revision", ""))
    except ValueError as exc:
        raise HTTPException(400) from exc
    action = data.get("action", "")
    actor = CurrentUser(id=user.id, role=user.role)
    field_id: uuid.UUID | None = None
    if data.get("field_id"):
        try:
            field_id = uuid.UUID(data["field_id"])
        except ValueError as exc:
            raise HTTPException(422) from exc
    typed = {
        "label": data.get("label", ""),
        "field_type": data.get("field_type", "text"),
        "options": data.get("options", ""),
        "required": data.get("required") == "on",
    }
    # A refused add re-fills the Add form; a refused edit re-fills its own row, never the other.
    draft = typed if action == "add" else None
    row_draft = {**typed, "field_id": str(field_id)} if action == "edit" and field_id else None
    restored_id: uuid.UUID | None = None
    try:
        # Staleness first, for every action: a stale form's "Move up" on a question a colleague
        # retired, or on one that is now first, is a conflict to show, not a 404 or a "Saved".
        await configuration.lock_event(db, event.id, expected_revision=expected)
        if action == "add":
            label = typed["label"].strip()
            key = configuration.slug(label)
            if not key:
                # The phone applies the same rule (CustomFieldKey.slug) before it lets a rep add
                # a question, so the two sides agree on what can be a column name.
                raise configuration.EventInvalid(
                    "Enter a question with at least one Latin letter or digit; the export "
                    "column name is derived from it."
                )
            fields = await configuration.active_fields(db, event.id)
            is_select = typed["field_type"] in ("single_select", "multi_select")
            field, was_restored = await configuration.add_field(
                db,
                actor=actor,
                request_id=request_id,
                event_id=event.id,
                expected_revision=expected,
                key=key,
                label=label,
                field_type=typed["field_type"],
                # The textarea is always on the form; only choice questions have options.
                options=(_options_from_form(typed["options"]) or None) if is_select else None,
                required=typed["required"],
                scope="lead",
                sort_order=configuration.next_sort_order(fields),
            )
            if was_restored:
                restored_id = field.id
        elif action == "edit" and field_id is not None:
            await configuration.update_field(
                db,
                actor=actor,
                request_id=request_id,
                event_id=event.id,
                field_id=field_id,
                expected_revision=expected,
                label=data.get("label"),
                required=data.get("required") == "on",
                options=_options_from_form(data["options"]) if "options" in data else None,
            )
        elif action in ("move_up", "move_down") and field_id is not None:
            order = [f.id for f in await configuration.active_fields(db, event.id)]
            i = order.index(field_id) if field_id in order else -1
            j = i - 1 if action == "move_up" else i + 1
            if i < 0:
                raise HTTPException(404)
            if 0 <= j < len(order):
                order[i], order[j] = order[j], order[i]
                await configuration.reorder_fields(
                    db,
                    actor=actor,
                    request_id=request_id,
                    event_id=event.id,
                    expected_revision=expected,
                    field_ids=order,
                )
            else:
                # Already first or last (the button is disabled, but a form can be replayed):
                # nothing changed, so no "Saved" flash either.
                return RedirectResponse(f"/admin/events/{event.id}/questions", status_code=303)
        elif action == "retire" and field_id is not None:
            await configuration.retire_field(
                db,
                actor=actor,
                request_id=request_id,
                event_id=event.id,
                field_id=field_id,
                expected_revision=expected,
            )
        elif action == "restore" and field_id is not None:
            await configuration.restore_field(
                db,
                actor=actor,
                request_id=request_id,
                event_id=event.id,
                field_id=field_id,
                expected_revision=expected,
            )
        else:
            raise HTTPException(422)
    except configuration.EventChanged:
        current = await _event_or_404(db, event_id)
        raise Refused(
            await _questions_page(
                request,
                db,
                user,
                current,
                status_code=409,
                conflict=True,
                draft=draft,
                row_draft=row_draft,
            )
        ) from None
    except configuration.EventNotFound as exc:
        raise HTTPException(404) from exc
    except (configuration.EventInvalid, configuration.FieldConflict) as exc:
        raise Refused(
            await _questions_page(
                request,
                db,
                user,
                event,
                status_code=422 if isinstance(exc, configuration.EventInvalid) else 409,
                error=str(exc),
                draft=draft,
                row_draft=row_draft,
            )
        ) from None
    updated = await _event_or_404(db, event_id)
    saved_query = f"?saved={updated.configuration_revision}"
    if restored_id is not None:
        saved_query += f"&restored={restored_id}"
    return RedirectResponse(f"/admin/events/{event.id}/questions{saved_query}", status_code=303)


# --- Leads (spec LEAD-1 / EXP-1) ------------------------------------------------------------ #

_LEAD_FIELDS = (
    "first_name",
    "last_name",
    "email",
    "company",
    "job_title",
    "phone_raw",
    "country",
    "linkedin_url",
    "notes",
)
_LEAD_FIELD_LABELS = {
    "first_name": "First name",
    "last_name": "Last name",
    "email": "Email",
    "company": "Company",
    "job_title": "Job title",
    "phone_raw": "Phone",
    "country": "Country",
    "linkedin_url": "LinkedIn URL",
    "notes": "Notes",
}
_REVIEW_CHOICES = ("all", "open", "done")
_SHOW_CHOICES = ("primary", "duplicates")
_FILTER_KEYS = ("review", "captured_by", "hot", "source", "from", "to", "show", "limit")


def _local(value: datetime | None, timezone: str) -> str:
    """A moment for a table cell, whose column header names the zone (`_zone_place`):
    "Oct 18, 11:41 PM", with the year only when it is not this year."""
    if value is None:
        return ""
    local = value.astimezone(ZoneInfo(timezone))
    clock = local.strftime("%I:%M %p").lstrip("0")
    year = "" if local.year == datetime.now(ZoneInfo(timezone)).year else f", {local.year}"
    return f"{local:%b} {local.day}{year}, {clock}"


def _human(value: datetime | None, timezone: str) -> str:
    """`_human_time` for a moment that may be missing ("")."""
    return "" if value is None else _human_time(value, timezone)


def _zone_place(timezone: str) -> str:
    """The zone for a column header over many days, for example "Los Angeles time": the
    daylight-saving abbreviation can differ from row to row, so it is left out."""
    if timezone.startswith("Etc/") or "/" not in timezone:
        return _zone_name(timezone, date.today())  # a fixed offset, or UTC: no place to name
    return f"{timezone.rsplit('/', 1)[-1].replace('_', ' ')} time"


async def _session_and_manager(request: Request, db: AsyncSession):
    return await sessions.current_session(db, session_secret(request))


def _lead_filters(params, search: str) -> corrections.Filters:
    """Filters live in the URL (they name no attendee); the search term comes from the session."""
    review = params.get("review", "all")
    if review not in _REVIEW_CHOICES:
        raise HTTPException(422)
    captured_by = None
    if params.get("captured_by"):
        try:
            captured_by = uuid.UUID(params["captured_by"])
        except ValueError as exc:
            raise HTTPException(422) from exc
    source = params.get("source") or None
    if source is not None and source not in corrections.SOURCES:
        raise HTTPException(422)
    dates = {}
    for key in ("from", "to"):
        raw = (params.get(key) or "").strip()
        if raw:
            try:
                dates[key] = date.fromisoformat(raw)
            except ValueError as exc:
                raise configuration.EventInvalid(
                    "Enter capture dates as YYYY-MM-DD."
                ) from exc
    show = params.get("show", "primary")
    if show not in _SHOW_CHOICES:
        raise HTTPException(422)
    if params.get("hot", "") not in ("", "1"):
        raise HTTPException(422)
    return corrections.Filters(
        q=search,
        review=review,
        captured_by=captured_by,
        hot=params.get("hot") == "1",
        source=source,
        date_from=dates.get("from"),
        date_to=dates.get("to"),
        duplicates=show == "duplicates",
    )


def _filter_query(params, **override) -> str:
    """The current filters as a query string (never the search term, never the cursor)."""
    kept = {k: params.get(k) for k in _FILTER_KEYS if params.get(k)}
    kept.update({k: v for k, v in override.items() if v})
    return ("?" + urlencode(kept)) if kept else ""


def _page_limit(params) -> int:
    try:
        return max(1, min(int(params.get("limit", corrections.PAGE_DEFAULT)), corrections.PAGE_MAX))
    except ValueError as exc:
        raise HTTPException(422) from exc


@web.get("/events/{event_id}/leads")
async def event_leads(
    event_id: uuid.UUID, request: Request, db: AsyncSession = Depends(get_db, scope="function")
):
    if not session_secret(request):
        return RedirectResponse("/admin/auth/sign-in", status_code=303)
    row, user = await _session_and_manager(request, db)
    event = await _event_or_404(db, event_id)
    search = (row.filters or {}).get(str(event.id), {}).get("q", "")
    params = request.query_params
    error = None
    try:
        filters = _lead_filters(params, search)
        result = await corrections.list_page(
            db, event, filters, cursor=params.get("cursor"), limit=_page_limit(params)
        )
    except (configuration.EventInvalid, corrections.LeadInvalid) as exc:
        error = str(exc)
        filters = corrections.Filters(q=search)
        result = await corrections.list_page(db, event, filters, limit=_page_limit(params))
    capturer_ids = await corrections.capturers(db, event)
    names = await lead_views.user_names(
        db, [lead.captured_by for lead in result.rows] + capturer_ids
    )
    return page(
        request,
        "leads.html",
        status_code=422 if error else 200,
        user=user,
        event=event,
        rows=[
            {
                "lead": lead,
                "name": _lead_name(lead),
                "captured_by": names.get(lead.captured_by, "Unknown"),
                "captured_local": _local(lead.captured_at, event.timezone),
            }
            for lead in result.rows
        ],
        result=result,
        filters=filters,
        search=search,
        error=error,
        capturers=sorted(
            ((cid, names.get(cid, "Unknown")) for cid in capturer_ids), key=lambda c: c[1]
        ),
        sources=corrections.SOURCES,
        query=_filter_query(params),
        next_query=_filter_query(params, cursor=result.next_cursor) if result.next_cursor else None,
        refreshed_local=_human(result.refreshed_at, event.timezone),
        zone_place=_zone_place(event.timezone),
        csrf_token=sessions.csrf_token(session_secret(request)),
        deleted=params.get("deleted") == "1",
    )


@web.post("/events/{event_id}/leads/search")
async def event_leads_search(
    event_id: uuid.UUID, request: Request, db: AsyncSession = Depends(get_db, scope="function")
):
    """The search term is posted, held in the server session, and never placed in a URL or an
    access log (spec §4). The other filters ride along in the redirect."""
    secret = session_secret(request)
    data = await checked_form(request, secret)
    row, _ = await _session_and_manager(request, db)
    event = await _event_or_404(db, event_id)
    term = "" if data.get("clear") else (data.get("q") or "").strip()[: corrections.SEARCH_MAX]
    filters = dict(row.filters or {})
    if term:
        filters[str(event.id)] = {"q": term}
    else:
        filters.pop(str(event.id), None)
    row.filters = filters
    return RedirectResponse(
        f"/admin/events/{event.id}/leads" + _filter_query(data), status_code=303
    )


async def _lead_or_404(db: AsyncSession, lead_id: uuid.UUID) -> Lead:
    lead = (await db.execute(select(Lead).where(Lead.id == lead_id))).scalar_one_or_none()
    if lead is None:
        raise HTTPException(404)
    return lead


def _answer_from_form(field: EventCustomField, data: dict):
    """One question's answer from the form, typed like the phone stores it; None clears."""
    name = f"cf_{field.id}"
    if field.field_type == "multi_select":
        chosen = [
            v for v in data.getlist(name) if v in (field.options or [])
        ] if hasattr(data, "getlist") else []
        return chosen or None
    raw = (data.get(name) or "").strip()
    if not raw:
        return None
    if field.field_type == "number":
        try:
            number = float(raw)
        except ValueError as exc:
            raise corrections.LeadInvalid(f"Enter a number for {field.label}.") from exc
        if not math.isfinite(number) or abs(number) >= 1e15:
            raise corrections.LeadInvalid(f"Enter a number for {field.label}.")
        return int(number) if number.is_integer() else number
    if field.field_type == "boolean":
        if raw not in ("yes", "no"):
            raise corrections.LeadInvalid(f"Choose Yes or No for {field.label}.")
        return raw == "yes"
    if field.field_type == "single_select":
        if raw not in (field.options or []):
            raise corrections.LeadInvalid(f"Choose one of the options for {field.label}.")
        return raw
    if len(raw) > corrections.MAX_ANSWER:
        raise corrections.LeadInvalid(
            f"{field.label} must be at most {corrections.MAX_ANSWER} characters."
        )
    return raw


# Why the last badge read failed, in plain words, by the worker's error code prefix.
_EXTRACTION_PROBLEMS = (
    (
        "extraction_provider_unavailable",
        "No AI badge reader is set up on this server yet. The photo is kept and is read once "
        "one is set up.",
    ),
    ("photo_detached", "The photo was removed before it could be read."),
    ("provider_init_failed", "The AI badge reader is not set up correctly on this server."),
    ("image_fetch_failed", "The photo could not be loaded from storage."),
    ("writeback_failed", "The result could not be saved."),
    ("attempt_cut_off", "Reading the photo took too long and was stopped."),
)
_EXTRACTION_FALLBACK = "The AI badge reader did not answer."
_CONSENT_DECISIONS = {
    "granted": "Granted",
    "declined": "Declined",
    "pending": "Waiting for the attendee",
    "not_asked": "Not asked",
}


def _extraction_summary(lead: Lead, job: ExtractionJob | None) -> str:
    """The badge read in plain words: what happened, why it failed, and the AI's confidence
    only while someone still has to check the details."""
    state = lead.extraction_state
    if state is None:
        return "Not used"
    if state == "pending":
        return "Reading the badge photo now."
    reason = None
    if job is not None and job.state == "refused":
        reason = "The AI could not read this badge." + (
            " Enter the details by hand." if lead.needs_review else ""
        )
    elif job is not None and job.error:
        reason = next(
            (text for code, text in _EXTRACTION_PROBLEMS if job.error.startswith(code)),
            _EXTRACTION_FALLBACK,
        )
    if state == "failed":
        return f"Could not read the badge photo. {reason or _EXTRACTION_FALLBACK}"
    if reason:
        return reason
    if not lead.needs_review:
        return "Read from the badge photo."
    confidence = (
        f" The AI was {lead.overall_confidence * 100:.0f}% sure."
        if lead.overall_confidence is not None
        else ""
    )
    return f"Read from the badge photo. Check the details.{confidence}"


# The email lookup's reason codes (app.core.enrichment, app.core.enrichment_jobs) as one plain
# sentence each, worded like the iPhone app's lead screen.
_LOOKUP_REASONS = {
    "providers_agree": "Sumble and Claude independently returned the same address.",
    "low_confidence": "The match is not strong enough to add it for you.",
    "single_provider": "Only one source found it. Check it before you use it.",
    "sumble_only": "Only Sumble found it. Check it before you use it.",
    "unconfirmed_domain": (
        "The email domain does not match the company. Check it before you use it."
    ),
    "providers_disagree": "The sources found different emails. Check it before you use it.",
    "consumer_mail": "Only a personal email turned up, so it was not added.",
    "email_in_use": "Another lead at this event already has this email.",
    "email_present": "The lead already had an email, so this one was not added.",
    "rep_edited": "A teammate cleared the email by hand, so this one was not added.",
    "not_primary": "This lead is a duplicate, so the email was not added.",
    "input_changed": "The name or company changed during the lookup, so its answer was not used.",
    "daily_cap": "Waiting: the daily lookup limit is reached.",
    "provider_forbidden": "The lookup service did not answer.",
    "provider_error": "The lookup service did not answer.",
    "not_found": "No source found a work email.",
}
_PROVIDER_NAMES = {"sumble": "Sumble", "claude": "Claude"}
_HIDDEN_BEST_REASONS = (
    "providers_agree",
    "low_confidence",
    "single_provider",
    "sumble_only",
    "unconfirmed_domain",
    "providers_disagree",
    None,
)


def _providers_phrase(providers: list[str]) -> str | None:
    """Provider names as people say them ("Sumble and Claude"), or None for none. Order is
    kept and repeats are dropped."""
    keys = dict.fromkeys(p.strip().lower() for p in providers if p.strip())
    names = [_PROVIDER_NAMES.get(k, k.capitalize()) for k in keys]
    if len(names) < 2:
        return names[0] if names else None
    return ", ".join(names[:-1]) + " and " + names[-1]


def _lookup_card(view: LeadEnrichmentOut | None) -> dict | None:
    """What the read-only Work email lookup card shows, or None for no card: the lead never
    had a lookup, or it was skipped (nothing was sent). The address, its confidence, and its
    providers show only while there is an address to show; the view already hides a personal
    one."""
    if view is None or view.state == "skipped":
        return None
    reason = _LOOKUP_REASONS.get(view.reason or "")
    candidate = False
    if view.state in ("queued", "running"):
        label, tone = "Looking up…", ""
        if view.reason != "daily_cap":
            reason = "This can take a minute."
    elif view.state == "not_found":
        label, tone = "Not found", ""
        reason = reason or _LOOKUP_REASONS["not_found"]
    elif view.state == "failed":
        label, tone = "Couldn’t finish", "review"
        reason = reason or _LOOKUP_REASONS["provider_error"]
    elif view.state in ("done", "no_change"):
        if view.written and view.email:
            label, tone, candidate = "Found and saved", "ok", True
            if view.reason == "providers_agree":
                reason = None  # the card's footnote already says the sources agreed
        elif view.email:
            label, tone, candidate = "Needs your review", "review", True
            if view.reason == "providers_agree":
                # The address this lookup wrote was changed afterwards.
                reason = "Sumble and Claude returned this address. The email was changed later."
        elif view.reason == "consumer_mail":
            label, tone = "Not found", ""
        else:
            label, tone = "Not found", ""
            # The view hid the best candidate (a personal address) under a decision reason.
            if view.reason in _HIDDEN_BEST_REASONS:
                reason = "The strongest answer was a personal email, so nothing was added."
    else:
        return None  # a state this portal does not know
    percent = None
    if candidate and view.confidence is not None:
        percent = math.floor(min(max(view.confidence, 0.0), 1.0) * 100 + 0.5)
    return {
        "label": label,
        "tone": tone,
        "email": view.email if candidate else None,
        "percent": percent,
        "providers": _providers_phrase(view.providers) if candidate else None,
        "reason": reason,
        "simulated": view.simulated,
    }


def _chosen_options(value) -> list[str]:
    """A multiple-choice answer as its trimmed options. The phone stores a comma-joined string
    (options cannot contain commas); the API also accepts a list."""
    items = value.split(",") if isinstance(value, str) else value
    if not isinstance(items, list):
        return []
    return [text for text in (str(item).strip() for item in items) if text]


async def _lead_page(
    request: Request,
    db: AsyncSession,
    user: User,
    lead: Lead,
    *,
    values: dict | None = None,
    answers: dict | None = None,
    status_code: int = 200,
    error: str | None = None,
    conflict: Lead | None = None,
    saved: bool = False,
):
    event = await _event_or_404(db, lead.event_id)
    fields = (
        await db.execute(
            select(EventCustomField)
            .where(EventCustomField.event_id == event.id, EventCustomField.scope == "lead")
            .order_by(EventCustomField.sort_order.asc(), EventCustomField.key.asc())
        )
    ).scalars().all()
    active = [f for f in fields if f.deleted_at is None]
    stored = {
        cv.event_custom_field_id: cv.value
        for cv in (await lead_views.custom_values_by_lead(db, [lead.id])).get(lead.id, [])
    }
    retired_answers = [
        (f, corrections.as_text(stored[f.id]))
        for f in fields
        if f.deleted_at is not None and f.id in stored
    ]
    names = await lead_views.user_names(db, [lead.captured_by, lead.updated_by])
    photo = await _photo_state(lead)
    job = (
        await db.execute(
            select(ExtractionJob)
            .where(ExtractionJob.lead_id == lead.id)
            .order_by(ExtractionJob.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    _, decision = consent.effective(lead.consent_method, lead.consent_decision)
    pipeline = (await marketo_sync.lead_pipelines(db, [lead.id])).get(lead.id)
    lookup = (await enrichment_jobs.lead_enrichments(db, [lead])).get(lead.id)
    current_values = {name: getattr(lead, name) or "" for name in _LEAD_FIELDS}
    current_values["hot_flag"] = lead.hot_flag
    current_values["needs_review"] = lead.needs_review
    shown = values if values is not None else current_values
    shown_answers = dict(answers if answers is not None else stored)
    for f in active:
        if f.field_type == "multi_select" and f.id in shown_answers:
            # Exact membership: a substring test on "GenAI" would also tick "AI".
            shown_answers[f.id] = _chosen_options(shown_answers[f.id])
    differs = set()
    if conflict is not None:
        for name in _LEAD_FIELDS:
            if ((shown.get(name) or "").strip() or None) != (getattr(conflict, name) or None):
                differs.add(name)
        for flag in ("hot_flag", "needs_review"):
            if bool(shown.get(flag)) != getattr(conflict, flag):
                differs.add(flag)
    return page(
        request,
        "lead_detail.html",
        status_code=status_code,
        user=user,
        event=event,
        lead=lead,
        lead_name=_lead_name(lead),
        values=shown,
        answers=shown_answers,
        active=active,
        missing_required_fields=[
            f for f in active if f.required and not answered(stored.get(f.id))
        ],
        retired_answers=retired_answers,
        field_labels=_LEAD_FIELD_LABELS,
        fields_order=_LEAD_FIELDS,
        captured_by_name=names.get(lead.captured_by, "Unknown"),
        updated_by_name=names.get(lead.updated_by) if lead.updated_by else None,
        # Human times in the event's zone, like the event pages; the zone is in the text.
        captured_local=_human_time(lead.captured_at, event.timezone) if lead.captured_at else "",
        updated_local=_human_time(lead.updated_at, event.timezone) if lead.updated_at else "",
        expected_updated_at=corrections.iso((conflict or lead).updated_at),
        conflict=conflict,
        differs=differs,
        error=error,
        saved=saved,
        photo=photo,
        # Browsers cannot show every image type a phone may upload (HEIC, for one): only offer
        # the inline view for the types the photo route serves inline, by the minted key.
        photo_inline=lead.image_object_key is not None
        and lead.image_object_key.rpartition(".")[2].lower() in ("jpg", "jpeg", "png", "webp"),
        extraction=_extraction_summary(lead, job),
        consent_decision=_CONSENT_DECISIONS.get(decision, decision.replace("_", " ")),
        consent_local=(
            _human_time(lead.consent_timestamp, event.timezone) if lead.consent_timestamp else ""
        ),
        dirty=error is not None or conflict is not None,
        as_text=corrections.as_text,
        csrf_token=sessions.csrf_token(session_secret(request)),
        marketo_shown=pipeline is not None or event.marketo_enabled,
        pipeline=pipeline,
        pipeline_local={
            "last_attempt": _human(pipeline.last_attempt_at, event.timezone) if pipeline else "",
            "updated": _human(pipeline.updated_at, event.timezone) if pipeline else "",
            "warnings": [
                (code, _human(as_of, event.timezone)) for code, as_of in pipeline.warnings
            ]
            if pipeline
            else [],
        },
        state_labels=_MARKETO_STATES,
        hold_labels=_HOLD_LABELS,
        simulated=settings.marketo_provider == "stub",
        lookup=_lookup_card(lookup),
    )


@web.get("/leads/{lead_id}")
async def lead_detail(
    lead_id: uuid.UUID, request: Request, db: AsyncSession = Depends(get_db, scope="function")
):
    if not session_secret(request):
        return RedirectResponse("/admin/auth/sign-in", status_code=303)
    user = await _manager(request, db)
    lead = await _lead_or_404(db, lead_id)
    return await _lead_page(
        request,
        db,
        user,
        lead,
        saved=request.query_params.get("saved") == corrections.iso(lead.updated_at),
    )


@web.post("/leads/{lead_id}")
async def lead_save(
    lead_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    request_id: str = Depends(get_request_id),
):
    secret = session_secret(request)
    data = await checked_form(request, secret, multi=True)
    user = await _manager(request, db)
    lead = await _lead_or_404(db, lead_id)
    values = {name: (data.get(name) or "") for name in _LEAD_FIELDS}
    values["hot_flag"] = data.get("hot_flag") == "on"
    values["needs_review"] = data.get("needs_review") == "on"
    fields = [
        f for f in await configuration.active_fields(db, lead.event_id) if f.scope == "lead"
    ]
    actor = CurrentUser(id=user.id, role=user.role)
    answers_shown: dict = {}
    try:
        # Read every answer before any check can refuse the form: each refusal page must show
        # them all again, or its next save would erase the stored answers.
        custom_values = []
        first_problem: corrections.LeadInvalid | None = None
        for f in fields:
            try:
                answer = _answer_from_form(f, data)
            except corrections.LeadInvalid as exc:
                first_problem = first_problem or exc
                answers_shown[f.id] = data.get(f"cf_{f.id}")
                continue
            answers_shown[f.id] = answer
            if answer is not None:
                custom_values.append({"field_id": f.id, "key": f.key, "value": answer})
        try:
            expected = datetime.fromisoformat(data.get("expected_updated_at", ""))
        except ValueError as exc:
            # A form without its precondition is not a sign-in problem: say so on the form.
            raise corrections.LeadInvalid(
                "This form lost track of the version it was built from. Reload the lead and "
                "try again."
            ) from exc
        # Only changed core fields travel (spec LEAD-1); a blanked field is an explicit clear.
        changes: dict = {}
        for name in _LEAD_FIELDS:
            entered = values[name].strip() or None
            if entered != (getattr(lead, name) or None):
                changes[name] = entered
        if values["email"].strip():
            try:
                TypeAdapter(EmailStr).validate_python(values["email"].strip())
            except ValidationError as exc:
                raise corrections.LeadInvalid("Enter a valid email address.") from exc
        for flag in ("hot_flag", "needs_review"):
            if values[flag] != getattr(lead, flag):
                changes[flag] = values[flag]
        if first_problem is not None:
            raise first_problem
        updated = await corrections.correct(
            db,
            actor=actor,
            request_id=request_id,
            lead_id=lead.id,
            expected_updated_at=expected,
            changes=changes,
            custom_values=custom_values if fields else None,
        )
    except corrections.LeadChanged:
        current = await _lead_or_404(db, lead_id)
        await db.refresh(current)
        raise Refused(
            await _lead_page(
                request,
                db,
                user,
                current,
                values=values,
                answers=answers_shown,
                status_code=409,
                conflict=current,
            )
        ) from None
    except corrections.EmailRace as exc:
        raise HTTPException(409, "email_taken") from exc
    except corrections.LeadInvalid as exc:
        raise Refused(
            await _lead_page(
                request,
                db,
                user,
                lead,
                values=values,
                answers=answers_shown,
                status_code=409 if isinstance(exc, corrections.EmailTaken) else 422,
                error=str(exc),
            )
        ) from None
    except corrections.LeadNotFound as exc:
        raise HTTPException(404) from exc
    return RedirectResponse(
        f"/admin/leads/{lead.id}?saved={corrections.iso(updated.updated_at)}", status_code=303
    )


@web.post("/leads/{lead_id}/delete")
async def lead_delete(
    lead_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    request_id: str = Depends(get_request_id),
):
    secret = session_secret(request)
    data = await checked_form(request, secret)
    user = await _manager(request, db)
    lead = await _lead_or_404(db, lead_id)
    event = await _event_or_404(db, lead.event_id)
    if data.get("confirm") != "1":
        # Irreversible: confirm on a page that names the lead, itself a POST (spec §4).
        return page(
            request,
            "lead_confirm.html",
            user=user,
            event=event,
            lead=lead,
            lead_name=_lead_name(lead),
            csrf_token=sessions.csrf_token(secret),
        )
    try:
        await corrections.remove(
            db, actor=CurrentUser(id=user.id, role=user.role), request_id=request_id, lead=lead
        )
    except corrections.LeadNotFound as exc:
        raise HTTPException(404) from exc
    return RedirectResponse(f"/admin/events/{event.id}/leads?deleted=1", status_code=303)


_PHOTO_STORAGE_DOWN = "Photo storage did not respond. Try again in a moment."
# Inline display only for types every browser renders; anything else is still downloadable.
_PHOTO_INLINE = {"jpg": "image/jpeg", "png": "image/png", "webp": "image/webp"}


def _photo_extension(data: bytes) -> str | None:
    """The photo's file extension, read from its bytes: the phone's declared content type is
    not verified, and inline display must only ever serve a real image."""
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data[4:8] == b"ftyp" and data[8:12] in (b"heic", b"heix", b"mif1", b"msf1", b"heim"):
        return "heic"
    return None


async def _photo_state(lead: Lead) -> str | None:
    """Whether the lead's original is still in storage: "stored", "missing", or "unavailable"
    (storage did not answer in time). One HEAD, bounded so a slow store cannot hold the page."""
    if not lead.image_object_key:
        return None
    try:
        size = await asyncio.wait_for(
            asyncio.to_thread(storage.object_size, lead.image_object_key), timeout=5
        )
    except Exception:  # noqa: BLE001 — never expose credentials or storage details
        return "unavailable"
    return "missing" if size is None else "stored"


@web.get("/leads/{lead_id}/photo")
async def lead_photo(
    lead_id: uuid.UUID, request: Request, db: AsyncSession = Depends(get_db, scope="function")
):
    """Download the original photo through the same bounded reader the API uses, or with
    `?inline=1` show it on the lead page. Distinct messages for a missing original, an
    oversized object, and a storage failure (spec LEAD-1)."""
    if not session_secret(request):
        return RedirectResponse("/admin/auth/sign-in", status_code=303)
    user = await _manager(request, db)
    lead = await _lead_or_404(db, lead_id)
    if not lead.image_object_key:
        return error_page(
            request, 404, "No original photo is attached to this lead.", user=user
        )
    try:
        data = await asyncio.to_thread(storage.get_object, lead.image_object_key)
    except storage.ObjectTooLarge:
        return error_page(
            request, 413, "The original photo is larger than the download limit.", user=user
        )
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code")
        if code in {"NoSuchKey", "NotFound", "404"}:
            return error_page(
                request,
                404,
                "The original photo is no longer stored; it may have been cleaned up.",
                user=user,
            )
        return error_page(request, 503, _PHOTO_STORAGE_DOWN, user=user)
    except Exception:  # noqa: BLE001 — never expose credentials or storage details
        return error_page(request, 503, _PHOTO_STORAGE_DOWN, user=user)
    sniffed = _photo_extension(data)
    # An unrecognised format keeps the extension its upload key was minted with (alphanumeric).
    _, dot, minted = lead.image_object_key.rsplit("/", 1)[-1].rpartition(".")
    if not (dot and minted.isascii() and minted.isalnum()):
        minted = ""
    ext = sniffed or minted.lower() or None
    filename = f"lead-{lead.id}.{ext}" if ext else f"lead-{lead.id}"
    headers = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
    if request.query_params.get("inline") == "1":
        if sniffed not in _PHOTO_INLINE:
            return error_page(
                request, 415, "This photo cannot be shown here. Download it instead.", user=user
            )
        return Response(
            data,
            media_type=_PHOTO_INLINE[sniffed],
            headers={**headers, "Content-Disposition": f'inline; filename="{filename}"'},
        )
    return Response(
        data,
        media_type="application/octet-stream",
        headers={**headers, "Content-Disposition": f'attachment; filename="{filename}"'},
    )


@web.get("/events/{event_id}/export")
async def event_export_page(
    event_id: uuid.UUID, request: Request, db: AsyncSession = Depends(get_db, scope="function")
):
    if not session_secret(request):
        return RedirectResponse("/admin/auth/sign-in", status_code=303)
    user = await _manager(request, db)
    event = await _event_or_404(db, event_id)
    counts = await exports.export_counts(db, event)
    return page(
        request,
        "export.html",
        user=user,
        event=event,
        counts=counts,
        refreshed_local=_human(counts.refreshed_at, event.timezone),
        csrf_token=sessions.csrf_token(session_secret(request)),
    )


@web.post("/events/{event_id}/export")
async def event_export(
    event_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    request_id: str = Depends(get_request_id),
):
    """Generate the whole event's export (never the filtered list) with the fixed contract; the
    file carries its actual row count and generation time, and the activity history records
    the same numbers (spec EXP-1)."""
    secret = session_secret(request)
    data = await checked_form(request, secret)
    user = await _manager(request, db)
    event = await _event_or_404(db, event_id)
    fmt = data.get("format", "")
    if fmt not in ("csv", "json"):
        raise HTTPException(422)
    result = await exports.generate_export(
        db, event, fmt, actor=CurrentUser(id=user.id, role=user.role), request_id=request_id
    )
    return Response(
        content=result.body,
        media_type=result.media_type,
        headers={**exports.export_headers(result), "X-Content-Type-Options": "nosniff"},
    )


# --- Storage (spec STORE-1) ----------------------------------------------------------------- #


@web.get("/storage")
async def storage_page(request: Request, db: AsyncSession = Depends(get_db, scope="function")):
    """Measured photo storage for the company and each event. Read-only: the worker measures;
    this page reports counts, known bytes, what is still unmeasured, and the last failure."""
    if not session_secret(request):
        return RedirectResponse("/admin/auth/sign-in", status_code=303)
    user = await _manager(request, db)
    usage = await storage_usage.summary(db)
    zone = (getattr(request.state, "company", None) or company.fallback()).default_timezone
    return page(
        request,
        "storage.html",
        user=user,
        usage=usage,
        bucket_bytes=storage_usage.bucket_bytes,
        human_bytes=storage_usage.human_bytes,
        batch=storage_usage.batch_size(),
        measured_local=_human(usage.measured_at, zone) if usage.measured_at else None,
        error_local=_human(usage.last_error_at, zone) if usage.last_error_at else None,
    )


# --- Photo cleanup (spec STORE-2) ----------------------------------------------------------- #

_SKIP_LABELS = {
    "needs_review": "still flagged for review",
    "extraction_pending": "extraction not finished (may run again)",
    "shared_outside_event": "shared with a lead in another event",
    "shared_with_ineligible": "shared with a lead that is not eligible",
    "after_cutoff": "arrived after the preview started",
    "already_scheduled": "already scheduled for removal",
}


async def _cleanup_page(
    request: Request,
    db: AsyncSession,
    user: User,
    event: Event,
    *,
    status_code: int = 200,
    error: str | None = None,
    op: PhotoCleanup | None = None,
    found: cleanup.Eligibility | None = None,
    zone: str | None = None,
):
    zone = zone or event.timezone
    history = await cleanup.operations(db, event.id)
    return page(
        request,
        "cleanup.html",
        status_code=status_code,
        user=user,
        event=event,
        op=op,
        found=found,
        skipped=(
            [(label, found.skipped.get(reason, 0)) for reason, label in _SKIP_LABELS.items()]
            if found is not None
            else []
        ),
        history=[
            {
                "op": item,
                "label": cleanup.status_label(item),
                "created_local": _local(item.created_at, zone),
                "confirmed_local": _local(item.confirmed_at, zone) if item.confirmed_at else None,
                "completed_local": _local(item.completed_at, zone) if item.completed_at else None,
                "error_local": _local(item.error_at, zone) if item.error_at else None,
            }
            for item in history
        ],
        error=error,
        human_bytes=storage_usage.human_bytes,
        expires_local=_human(op.expires_at, zone) if op is not None else None,
        zone_place=_zone_place(zone),
        csrf_token=sessions.csrf_token(session_secret(request)),
    )


@web.get("/events/{event_id}/cleanup")
async def event_cleanup(
    event_id: uuid.UUID, request: Request, db: AsyncSession = Depends(get_db, scope="function")
):
    if not session_secret(request):
        return RedirectResponse("/admin/auth/sign-in", status_code=303)
    user = await _manager(request, db)
    event = await _event_or_404(db, event_id)
    return await _cleanup_page(request, db, user, event)


@web.post("/events/{event_id}/cleanup")
async def event_cleanup_preview(
    event_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    request_id: str = Depends(get_request_id),
):
    """Preview: record the exact eligible set (cutoff, revision, digest) and show it with the
    consequences. Nothing is removed here."""
    secret = session_secret(request)
    await checked_form(request, secret)
    user = await _manager(request, db)
    event = await _event_or_404(db, event_id)
    try:
        op, found = await cleanup.preview(
            db, actor=CurrentUser(id=user.id, role=user.role), request_id=request_id, event=event
        )
    except cleanup.CleanupError as exc:
        raise Refused(
            await _cleanup_page(
                request, db, user, event, status_code=exc.status_code, error=exc.detail
            )
        ) from None
    return await _cleanup_page(request, db, user, event, op=op, found=found)


@web.post("/events/{event_id}/cleanup/{op_id}")
async def event_cleanup_confirm(
    event_id: uuid.UUID,
    op_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    request_id: str = Depends(get_request_id),
):
    """Confirmation: the typed event name plus the explicit action, rechecked against the
    preview; a changed set or expired preview needs a new preview (409)."""
    secret = session_secret(request)
    data = await checked_form(request, secret)
    user = await _manager(request, db)
    event = await _event_or_404(db, event_id)
    if data.get("confirm") != "1":
        raise HTTPException(422)
    try:
        op = await cleanup.load(db, op_id)
        if op.event_id != event.id:
            raise cleanup.CleanupError(404, "This cleanup preview no longer exists.")
        op = await cleanup.confirm(
            db,
            actor=CurrentUser(id=user.id, role=user.role),
            request_id=request_id,
            op_id=op_id,
            typed_name=data.get("event_name", ""),
        )
    except cleanup.CleanupError as exc:
        current = await _event_or_404(db, event_id)
        op = found = None
        if exc.status_code == 422:
            # A typo in the name: the preview is still valid, so keep its form on the page.
            op = await cleanup.load(db, op_id)
            found = await cleanup.eligible(db, current, op.cutoff)
        raise Refused(
            await _cleanup_page(
                request,
                db,
                user,
                current,
                status_code=exc.status_code,
                error=exc.detail,
                op=op,
                found=found,
            )
        ) from None
    return RedirectResponse(
        f"/admin/events/{event.id}/cleanup?confirmed={op.id}", status_code=303
    )


# --- Marketo (spec MKT-5) ------------------------------------------------------------------- #

_MARKETO_STATES = {
    "synced": "Synced",
    "queued": "Queued",
    "running": "Sending",
    "held": "Waiting",
    "failed": "Failed",
    "dry_run": "Dry run recorded",
}
_HOLD_LABELS = {
    "disabled": "Push off or not checked",
    "connection_changed": "Marketo connection changed",
    "marketo_config": "Marketo refused the program or status",
    "duplicate": "Duplicate lead",
    "no_email": "No valid email",
    "consent": "No consent basis",
    "consent_pending": "Consent pending",
    "consent_not_asked": "Consent not asked",
    "consent_declined": "Consent declined",
    "consent_declined_group": "Declined under the same email",
    "review": "Needs review",
    "extraction_pending": "Extraction not finished",
    "marketo_suppressed": "Unsubscribed or suspended in Marketo",
    "marketo_ambiguous": "Marketo could not confirm one person for this email",
    "marketo_person_collision": "Email belongs to another Marketo person",
    "marketo_email_conflict": "One Marketo person, different emails",
}
# What an admin can do about the holds that need one (spec MKT-3).
_HOLD_HELP = {
    "connection_changed": "Run Check to move this lead to the current Marketo connection.",
    "marketo_config": (
        "Marketo refused the member status for the program’s channel. Correct it in Marketo "
        "or in the settings, then run Check: a passing Check sends this lead again. If you "
        "change the settings, turn the push on again after the Check."
    ),
    "marketo_suppressed": "scanme does not add this person to the program.",
    "marketo_ambiguous": (
        "Either more than one Marketo person has this email, or the bound person’s email "
        "changed in Marketo. Fix it in Marketo; scanme looks again when the lead changes."
    ),
    "marketo_person_collision": (
        "Another Marketo person already has this lead’s email, so scanme will not update the "
        "bound person with it. Correct this lead’s email to continue."
    ),
    "marketo_email_conflict": (
        "Another lead bound to the same Marketo person has a different email. Correct this "
        "lead’s email or the other lead’s to continue."
    ),
}
# A row's outcome in plain words. Marketo's codes stay only on a failure, where support needs
# them; the row note beside it carries the code's sentence.
_PHASES = {
    None: "Not sent yet",
    "upserted": "In Marketo; program status not set yet",
    "complete": "Sent",
}
_UPSERT_TEXT = {
    "created": "Added to Marketo",
    "updated": "Updated in Marketo",
    "failed": "Marketo did not accept the person",
}
_MEMBERSHIP_TEXT = {
    "applied": "added to the program",
    "already_at_or_past": "already at this program status or further",
    "failed": "program status not set",
}
# Marketo's standard REST names, as the preview shows them; custom ones come from settings.
_MARKETO_FIELD_LABELS = {
    "firstName": "First name",
    "lastName": "Last name",
    "email": "Email",
    "title": "Job title",
    "company": "Company",
    "phone": "Phone",
    "mobilePhone": "Mobile phone",
    "country": "Country",
    "state": "State or region",
}
_MARKETO_OFF = (
    "Marketo is off in this deployment (MARKETO_PROVIDER=disabled). An operator turns it on "
    "in the server settings."
)
_CHECK_REQUIRED = "Run Check for this program and status before you turn on the push."
_STALE_CHECK = (
    "Someone else changed this event first. Nothing was checked. Review the current settings, "
    "then run Check again."
)
_CHECK_STALE = (
    "The settings changed while Marketo answered, so nothing was stored. Review them and run "
    "Check again."
)
# A refused Check redirects back with one of these codes (or `marketo-<code>`), so a browser
# refresh shows the result again instead of sending another Check.
_CHECK_REFUSALS = {
    "off": _MARKETO_OFF,
    "stale": _STALE_CHECK,
    "changed": _CHECK_STALE,
    "unset": "Set the program and the member status first.",
}


def _lead_name(lead: Lead) -> str:
    """The one name a lead goes by on every portal page; "Unnamed lead" when it has none."""
    return (
        " ".join(p for p in (lead.first_name, lead.last_name) if p)
        or lead.full_name_raw
        or "Unnamed lead"
    )


def _outcome(row) -> str:
    def said(table, outcome, code):
        text = table.get(outcome, str(outcome).replace("_", " "))
        return f"{text} (Marketo {code})" if outcome == "failed" and code is not None else text

    upsert = row.upsert_outcome and said(_UPSERT_TEXT, row.upsert_outcome, row.upsert_code)
    member = row.membership_outcome and said(
        _MEMBERSHIP_TEXT, row.membership_outcome, row.membership_code
    )
    sent = row.sent_member_status
    if sent and row.membership_outcome == "applied":
        member = f"added to the program as {sent}"
    elif sent and row.membership_outcome == "already_at_or_past":
        member = (
            f"Marketo skipped {sent}: it says this person is already at that step or later"
        )
    if row.membership_outcome == "kept":
        # The lead is no longer hot, and Marketo keeps the hot status it applied: never
        # lowered. A failed update after it is said first.
        at = f"at {row.kept_member_status or 'its program status'} in Marketo"
        text = f"{upsert}, kept {at}" if row.upsert_outcome == "failed" else f"Kept {at}"
    elif (row.upsert_outcome, row.membership_outcome) == ("created", "applied"):
        text = f"Added to Marketo and to the program{f' as {sent}' if sent else ''}"
    elif upsert and member:
        text = f"{upsert}, {member}"
    elif upsert:
        pending = row.phase == "upserted" and row.upsert_outcome != "failed"
        text = f"{upsert}; program status not set yet" if pending else upsert
    elif member:
        text = member[0].upper() + member[1:]
    else:
        text = _PHASES.get(row.phase, row.phase)
    if row.sent_mode == "dry_run":
        if upsert or member:  # a dry run keeps the facts of an earlier real send
            return f"Dry run, nothing sent. Before that: {text}"
        return "Dry run, nothing sent"
    return text


def _attempts(row) -> int | None:
    """Tries spent on the current send, or None when there is nothing to count. The worker
    resets the count to 0 when a send finishes, so a synced lead's 0 does not mean that
    nothing was tried."""
    if row.state in ("queued", "running", "failed") and row.attempts:
        return row.attempts
    return None


def _marketo_values(event: Event) -> dict:
    return {
        "program_id": "" if event.marketo_program_id is None else str(event.marketo_program_id),
        "member_status": event.marketo_member_status or "",
        "hot_member_status": event.marketo_hot_member_status or "",
        "dry_run": event.marketo_dry_run,
        "enabled": event.marketo_enabled,
    }


def _marketo_differs(values: dict, current: Event) -> set[str]:
    theirs = _marketo_values(current)
    differs = {
        name
        for name in ("program_id", "member_status", "hot_member_status")
        if values[name].strip() != theirs[name]
    }
    return differs | {name for name in ("dry_run", "enabled") if values[name] != theirs[name]}


async def _marketo_page(
    request: Request,
    db: AsyncSession,
    user: User,
    event: Event,
    *,
    status_code: int = 200,
    state: str | None = None,
    values: dict | None = None,
    expected_revision: int | None = None,
    error: str | None = None,
    conflict: Event | None = None,
    notice: str | None = None,
    just_checked: bool = False,
    check_error: str | None = None,
    retry_notice: str | None = None,
    notes_warning: str | None = None,
    q: str = "",
    channel: str = "",
):
    counts = await marketo_sync.event_counts(db, event.id)
    rows, total = await marketo_sync.event_rows(db, event.id, state=state)
    notes_cut = await marketo_sync.leads_with_notes_cut(db, [lead for _, lead in rows])
    fp = marketo.connection_fingerprint(settings)
    check_current = marketo_sync.check_current(event)
    shown = values if values is not None else _marketo_values(event)
    picker = await marketo_assets.picker(db, event.id, q=q, channel=channel)
    # The program shows as chosen in the list when it is there to choose; otherwise as typed.
    pickable = {str(p.program_id) for p in picker.programs if not p.linked_to} if picker else ()
    choice = shown["program_id"].strip() if shown["program_id"].strip() in pickable else ""
    # The two status fields are lists when the cache has the shown program's channel; otherwise
    # text, as for a typed id.
    program = _program_id(shown["program_id"])
    statuses = await marketo_assets.program_statuses(
        db, program if isinstance(program, int) else None
    )
    listed = {s.name for s in statuses or ()}
    url = event.marketo_program_url
    return page(
        request,
        "event_marketo.html",
        status_code=status_code,
        user=user,
        event=event,
        provider=settings.marketo_provider,
        simulated=settings.marketo_provider == "stub",
        live=fp is not None and marketo_sync.event_live(event, fp),
        check_current=check_current,
        connection_changed=await marketo_sync.on_earlier_connection(db, event.id)
        or await marketo_sync.disabled_by_connection_change(db, event),
        # The box is offered once a Check for these settings passed, or to switch it off.
        can_enable=check_current or event.marketo_enabled,
        checked_local=_human(event.marketo_checked_at, event.timezone),
        zone_place=_zone_place(event.timezone),
        values=shown,
        picker=picker,
        picker_as_of=_human(picker and picker.refreshed_at, event.timezone),
        picker_limit=marketo_assets.PICKER_LIMIT,
        q=q,
        channel=channel,
        choice=choice,
        typed="" if choice else shown["program_id"],
        statuses=statuses,
        # A saved status the list does not offer (hidden, or not in the cached channel) stays
        # chosen, so a save of another field never changes it.
        unlisted={
            name: shown[name].strip()
            for name in ("member_status", "hot_member_status")
            if shown[name].strip() and shown[name].strip() not in listed
        },
        target=_marketo_target(event),
        # Only a web address opens from the page; the URL is Marketo's, not scanme's.
        program_url=url if url and url.startswith("https://") else None,
        expected_revision=(
            event.configuration_revision if expected_revision is None else expected_revision
        ),
        counts=counts,
        rows=[
            {
                "row": row,
                "lead": lead,
                "name": _lead_name(lead),
                "outcome": _outcome(row),
                "help": _HOLD_HELP.get(row.hold_reason),
                "attempts": _attempts(row),
                "last_attempt": _local(row.last_attempt_at, event.timezone),
                "notes_cut": lead.id in notes_cut,
            }
            for row, lead in rows
        ],
        total=total,
        state=state,
        state_labels=_MARKETO_STATES,
        hold_labels=_HOLD_LABELS,
        error=error,
        conflict=conflict,
        differs=_marketo_differs(shown, conflict) if conflict is not None else set(),
        # Armed only when the form holds refused entries, never by a refusal that kept none.
        dirty=(error is not None and values is not None) or conflict is not None,
        notice=notice,
        just_checked=just_checked,
        check_error=check_error,
        retry_notice=retry_notice,
        notes_warning=notes_warning,
        csrf_token=sessions.csrf_token(session_secret(request)),
    )


@web.get("/events/{event_id}/marketo")
async def event_marketo(
    event_id: uuid.UUID, request: Request, db: AsyncSession = Depends(get_db, scope="function")
):
    if not session_secret(request):
        return RedirectResponse("/admin/auth/sign-in", status_code=303)
    user = await _manager(request, db)
    event = await _event_or_404(db, event_id)
    params = request.query_params
    state = params.get("state") or None
    if state is not None and state not in marketo_sync.STATES:
        raise HTTPException(422)
    # Saved and Check passed are short flags, so the address bar shows no revision or check
    # time. A replayed `saved=1` can at most repeat "saved"; Check passed shows only while a
    # Check for the current settings and connection stands, so it is never false. The retried
    # count and a refused Check's code are display-only; a code maps to a fixed sentence,
    # never to text from the URL.
    notice = check_error = retry_notice = None
    if params.get("saved") == "1":
        notice = "Marketo settings saved."
    elif params.get("created") == "1" and event.marketo_program_id is not None:
        notice = (
            "Event created with its Marketo program. Set the member status and save, then "
            "run Check."
        )
    just_checked = params.get("checked") == "1" and marketo_sync.check_current(event)
    failed = params.get("check_failed", "")
    if failed in _CHECK_REFUSALS:
        check_error = _CHECK_REFUSALS[failed]
    elif failed == "marketo-program_not_found" and event.marketo_program_id is not None:
        check_error = (
            f"Check failed: Marketo has no program {event.marketo_program_id}, or these "
            "credentials cannot read it. Check the program id."
        )
    elif failed in _FIELD_REFUSALS and params.get("field") in marketo_sync.written_fields():
        check_error = _field_refusal(failed, params["field"])
    elif failed.startswith("marketo-") and len(failed) <= 48:
        check_error = f"Check failed: {MarketoError(failed.removeprefix('marketo-'))}."
    retry_notice = _retry_notice(params.get("retried", ""))
    notes_warning = _notes_warning(params.get("notes_chars", "")) if just_checked else None
    return await _marketo_page(
        request,
        db,
        user,
        event,
        state=state,
        notice=notice,
        just_checked=just_checked,
        check_error=check_error,
        retry_notice=retry_notice,
        notes_warning=notes_warning,
        q=params.get("q", "").strip()[:100],
        channel=params.get("channel", "")[:200],
    )


# A field the Check refused: the field's name is shown only when it is one that a push writes,
# so it always comes from settings or the standard list, never from the URL.
_FIELD_REFUSALS = {
    "marketo-field_not_found": "Marketo has no lead field {}",
    "marketo-field_not_writable": "the Marketo lead field {} is read-only, or does not take text",
}


def _field_refusal(failed: str, field: str) -> str:
    text = f"Check failed: {_FIELD_REFUSALS[failed].format(field)}. scanme writes this field."
    if field in marketo_sync.custom_fields():
        text += " Correct the field in Marketo, or its API name in the server settings."
    return text


def _notes_warning(raw: str) -> str | None:
    """After a passing Check: the Conference Notes field holds fewer characters than the byte
    cap allows. `notes_chars` is display-only, like the retried count."""
    notes = marketo_sync.custom_fields()[0]
    cap = settings.marketo_conference_notes_max_bytes
    if notes is None or not (raw.isascii() and raw.isdigit() and len(raw) <= 9):
        return None
    chars = int(raw)
    if chars >= cap:
        return None
    return (
        f"Marketo’s Conference Notes field {notes} holds at most {chars:,} characters. scanme "
        f"sends up to {cap:,} bytes of notes, so a long note may not fit. To make every note "
        f"fit, an operator sets MARKETO_CONFERENCE_NOTES_MAX_BYTES to {chars} or less."
    )


def _retry_notice(raw: str) -> str | None:
    """The `retried` count after a Retry redirect; display-only."""
    if not (raw.isascii() and raw.isdigit() and len(raw) <= 9):
        return None
    retried = int(raw)
    if not retried:
        return "Nothing to retry: no lead has failed."
    return (
        f"Queued {retried} lead{'' if retried == 1 else 's'} again. Reload this page to see "
        "their progress."
    )


def _program_id(raw: str) -> int | str | None:
    raw = raw.strip()
    if not raw:
        return None
    # Anything but a plain whole number goes through as text, so that core refuses it with
    # its own sentence.
    return int(raw) if raw.isascii() and raw.isdigit() and len(raw) <= 20 else raw


@web.post("/events/{event_id}/marketo")
async def event_marketo_save(
    event_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    request_id: str = Depends(get_request_id),
):
    secret = session_secret(request)
    data = await checked_form(request, secret)
    user = await _manager(request, db)
    event = await _event_or_404(db, event_id)
    try:
        expected = int(data.get("expected_revision", ""))
    except ValueError as exc:
        raise HTTPException(400) from exc
    # The form sends a typed id and a list choice. One of them alone, or both when equal, is the
    # program. When both are set and differ, the one that is not the saved program is the
    # admin's change. When neither is the saved program, nothing is saved: the page names both
    # ids and asks the admin to clear one.
    typed = data.get("program_id", "").strip()
    chosen = data.get("program_choice", "").strip()
    saved = "" if event.marketo_program_id is None else str(event.marketo_program_id)
    program, ambiguous = typed or chosen, None
    if typed and chosen and typed != chosen:
        if typed == saved:
            program = chosen
        elif chosen != saved:
            ambiguous = (
                f"The typed program id {typed} and the program chosen in the list ({chosen}) "
                "differ. Clear one of them, then save again."
            )
    values = {
        "program_id": program,
        "member_status": data.get("member_status", ""),
        "hot_member_status": data.get("hot_member_status", ""),
        "dry_run": data.get("dry_run") == "on",
        "enabled": data.get("enabled") == "on",
    }
    try:
        try:
            if ambiguous is not None:
                raise marketo_sync.MarketoSettingsInvalid(ambiguous)
            await marketo_sync.set_marketo_settings(
                db,
                actor=CurrentUser(id=user.id, role=user.role),
                request_id=request_id,
                event_id=event.id,
                program_id=_program_id(values["program_id"]),
                member_status=values["member_status"],
                hot_member_status=values["hot_member_status"],
                dry_run=values["dry_run"],
                enabled=values["enabled"],
                expected_revision=expected,
            )
        except marketo_sync.MarketoSettingsInvalid:
            # Staleness first (PR 4 rule): a colleague's newer save is the thing to show.
            await configuration.lock_event(db, event.id, expected_revision=expected)
            raise
    except configuration.EventChanged:
        current = await _event_or_404(db, event_id)
        raise Refused(
            await _marketo_page(
                request,
                db,
                user,
                current,
                status_code=409,
                values=values,
                expected_revision=current.configuration_revision,
                conflict=current,
            )
        ) from None
    except configuration.EventNotFound as exc:
        raise HTTPException(404) from exc
    except (marketo_sync.MarketoSettingsInvalid, marketo_sync.MarketoCheckRequired) as exc:
        invalid = isinstance(exc, marketo_sync.MarketoSettingsInvalid)
        raise Refused(
            await _marketo_page(
                request,
                db,
                user,
                event,
                status_code=422 if invalid else 409,
                values=values,
                expected_revision=expected,
                error=str(exc) if invalid else _CHECK_REQUIRED,
            )
        ) from None
    return RedirectResponse(
        f"/admin/events/{event.id}/marketo?saved=1",
        status_code=303,
    )


def _check_refused(event_id: uuid.UUID, code: str, field: str | None = None) -> RedirectResponse:
    query = {"check_failed": code} | ({"field": field} if field else {})
    return RedirectResponse(
        f"/admin/events/{event_id}/marketo?{urlencode(query)}#check",
        status_code=303,
    )


@web.post("/events/{event_id}/marketo/check")
async def event_marketo_check(
    event_id: uuid.UUID, request: Request, request_id: str = Depends(get_request_id)
):
    """Check calls Marketo, so no database transaction may stay open while it waits (spec
    MKT-1). This handler therefore takes no request session: it verifies the browser session
    and the form in a transaction that commits before the call, `check_event` reads and stores
    in transactions of its own, and a refusal is rendered in another. `check_event` compares
    the form's revision in the same read as the program and the status, so a colleague's save
    can never make this Check prove settings the admin did not see."""
    secret = session_secret(request)
    data = await checked_form(request, secret)
    try:
        expected = int(data.get("expected_revision", ""))
    except ValueError as exc:
        raise HTTPException(400) from exc
    async with SessionLocal() as db, db.begin():
        user = await _manager(request, db)
        await _event_or_404(db, event_id)
    actor = CurrentUser(id=user.id, role=user.role)
    if settings.marketo_provider == "disabled":
        return _check_refused(event_id, "off")
    client = marketo.get_marketo_client()
    try:
        result = await marketo_sync.check_event(
            client, actor=actor, request_id=request_id, event_id=event_id,
            expected_revision=expected,
        )
    except configuration.EventChanged:  # check what the admin saw, or nothing
        return _check_refused(event_id, "stale")
    except marketo_sync.MarketoFieldRefused as exc:  # the code and the field's API name
        return _check_refused(event_id, f"marketo-{exc.code}", exc.field)
    except MarketoError as exc:  # the code only; the page shows the code table's message
        return _check_refused(event_id, f"marketo-{exc.code}")
    except marketo_sync.MarketoCheckStale:
        return _check_refused(event_id, "changed")
    except marketo_sync.MarketoSettingsInvalid:  # Check's only one: no program or status yet
        return _check_refused(event_id, "unset")
    except marketo_sync.MarketoUnavailable:
        return _check_refused(event_id, "off")
    except configuration.EventNotFound as exc:
        raise HTTPException(404) from exc
    finally:
        await client.aclose()
    query = {"checked": "1"}
    if (
        result.notes_length is not None
        and result.notes_length < settings.marketo_conference_notes_max_bytes
    ):
        query["notes_chars"] = str(result.notes_length)
    return RedirectResponse(
        f"/admin/events/{event_id}/marketo?{urlencode(query)}#check",
        status_code=303,
    )


@web.post("/events/{event_id}/marketo/retry")
async def event_marketo_retry(
    event_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    request_id: str = Depends(get_request_id),
):
    """Retry one failed lead, or every failed lead of the event when no lead is named."""
    secret = session_secret(request)
    data = await checked_form(request, secret)
    user = await _manager(request, db)
    event = await _event_or_404(db, event_id)
    lead_ids = None
    if data.get("lead_id"):
        try:
            lead_ids = [uuid.UUID(data["lead_id"])]
        except ValueError as exc:
            raise HTTPException(422) from exc
    retried = await marketo_sync.retry_failed(
        db,
        actor=CurrentUser(id=user.id, role=user.role),
        request_id=request_id,
        event_id=event.id,
        lead_ids=lead_ids,
    )
    return RedirectResponse(
        f"/admin/events/{event.id}/marketo?retried={retried}#leads", status_code=303
    )


@web.get("/events/{event_id}/marketo/leads/{lead_id}")
async def event_marketo_preview(
    event_id: uuid.UUID,
    lead_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """The payload a push of this lead would send now: rendered live, never stored, and
    never recorded in the activity history (spec MKT-5, §7)."""
    if not session_secret(request):
        return RedirectResponse("/admin/auth/sign-in", status_code=303)
    user = await _manager(request, db)
    event = await _event_or_404(db, event_id)
    lead = await _lead_or_404(db, lead_id)
    if lead.event_id != event.id:
        raise HTTPException(404)
    found = await marketo_sync.preview_lead(db, lead)
    values = dict(found.payload)
    if found.marketo_lead_id is not None:
        values["id"] = str(found.marketo_lead_id)
    labels = {
        **_MARKETO_FIELD_LABELS,
        settings.marketo_field_conference_notes.strip(): "Conference notes",
        settings.marketo_field_list_upload_opt_in.strip(): "List upload opt-in",
    }
    # The plain view: the payload's fields in the export's order, under the names people use.
    sent = [(labels.get(name, name), value) for name, value in found.payload.items()]
    return page(
        request,
        "event_marketo_preview.html",
        user=user,
        event=event,
        lead=lead,
        lead_name=_lead_name(lead),
        found=found,
        values=values,
        sent=sent,
        state_labels=_MARKETO_STATES,
        hold_labels=_HOLD_LABELS,
        simulated=settings.marketo_provider == "stub",
        notes_max_bytes=settings.marketo_conference_notes_max_bytes,
    )


# --- Marketo sync across events (spec MKT-5 amendment) ------------------------------------- #


@web.get("/marketo")
async def marketo_status(request: Request, db: AsyncSession = Depends(get_db, scope="function")):
    """Every event's Marketo sync: failed, retrying, paused, held by reason, and the oldest
    unsynced lead's wait, from Postgres. Read-only, and it never registers the connection."""
    if not session_secret(request):
        return RedirectResponse("/admin/auth/sign-in", status_code=303)
    user = await _manager(request, db)
    health = await marketo_sync.health(db)
    order = list(_HOLD_LABELS)
    events = [
        {
            "health": e,
            "attention": bool(e.failed or e.late or e.unswept),
            "oldest": marketo_alert.duration(health.at - e.oldest) if e.oldest else None,
            "held": [
                (_HOLD_LABELS.get(reason, reason), count)
                for reason, count in sorted(
                    e.held.items(),
                    key=lambda item: order.index(item[0]) if item[0] in order else len(order),
                )
            ],
        }
        for e in health.events
    ]
    events.sort(key=lambda row: not row["attention"])  # stable: by name within each group
    return page(
        request,
        "marketo.html",
        user=user,
        health=health,
        events=events,
        limit=marketo_alert.duration(health.max_age),
        oldest=marketo_alert.duration(health.at - health.oldest) if health.oldest else None,
        provider=settings.marketo_provider,
        simulated=settings.marketo_provider == "stub",
        retry_notice=_retry_notice(request.query_params.get("retried", "")),
        csrf_token=sessions.csrf_token(session_secret(request)),
    )


@web.post("/marketo/retry")
async def marketo_retry_all(
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    request_id: str = Depends(get_request_id),
):
    """Retry every failed lead of every event."""
    secret = session_secret(request)
    await checked_form(request, secret)
    user = await _manager(request, db)
    retried = await marketo_sync.retry_failed(
        db,
        actor=CurrentUser(id=user.id, role=user.role),
        request_id=request_id,
        event_id=None,
    )
    return RedirectResponse(f"/admin/marketo?retried={retried}", status_code=303)


# --- Activity (spec AUDIT-1) ---------------------------------------------------------------- #

_ACTIVITY_LABELS = {
    "company.updated": "Company details saved",
    "event.created": "Event created",
    "event.updated": "Event updated",
    "event.duplicated": "Event duplicated",
    "event.marketo_settings_changed": "Marketo settings changed",
    "event.marketo_checked": "Marketo connection checked",
    "marketo.retry_requested": "Marketo retry requested",
    "custom_field.created": "Question added",
    "custom_field.restored": "Question restored",
    "custom_field.updated": "Question edited",
    "custom_field.reordered": "Questions reordered",
    "custom_field.retired": "Question retired",
    "user.created": "Teammate added",
    "user.renamed": "Teammate renamed",
    "user.role_changed": "Role changed",
    "user.ownership_transferred": "Ownership transferred",
    "user.deactivated": "Access removed",
    "user.reactivated": "Access restored",
    "lead.corrected": "Lead corrected",
    "lead.deleted": "Lead deleted",
    "export.csv_generated": "CSV export generated",
    "export.json_generated": "JSON export generated",
    "export.dashboard_csv_generated": "Dashboard CSV generated",
    "photo_cleanup.previewed": "Photo cleanup previewed",
    "photo_cleanup.confirmed": "Photo cleanup confirmed",
    "photo_cleanup.completed": "Photo cleanup completed",
}


def _activity_target(r, names, fields, event_names) -> str:
    """The record an action touched, by name when it still exists (spec AUDIT-1)."""
    if r.target_type == "event":
        return event_names.get(r.target_id, "Event")
    if r.target_type == "user":
        return names.get(r.target_id, "Teammate")
    if r.target_type == "custom_field":
        field = fields.get(r.target_id)
        if field is None:
            return "Question"
        return f"{field.label} ({event_names.get(field.event_id, 'event')})"
    return r.target_type.replace("_", " ").capitalize()


def _activity_href(r, names, fields, event_names, live_leads) -> str | None:
    if r.target_type == "event" and r.target_id in event_names:
        return f"/admin/events/{r.target_id}"
    if r.target_type == "lead" and r.target_id in live_leads:
        return f"/admin/leads/{r.target_id}"
    if r.target_type == "user" and r.target_id in names:
        return "/admin/team"
    if r.target_type == "custom_field":
        field = fields.get(r.target_id)
        if field is not None and field.event_id in event_names:
            return f"/admin/events/{field.event_id}/questions"
    return None


@web.get("/activity")
async def activity_page(
    request: Request, db: AsyncSession = Depends(get_db, scope="function")
):
    """Administration actions, newest first: who did what to which record, which fields
    changed, and counts. Never attendee data (spec AUDIT-1)."""
    if not session_secret(request):
        return RedirectResponse("/admin/auth/sign-in", status_code=303)
    user = await _manager(request, db)
    from app.core import activity as history

    try:
        limit = max(1, min(int(request.query_params.get("limit", 50)), 100))
        rows, next_cursor = await history.list_activity(
            db, limit=limit, cursor=request.query_params.get("cursor")
        )
    except ValueError as exc:
        raise HTTPException(422) from exc
    names = await lead_views.user_names(
        db, [r.actor_id for r in rows] + [r.target_id for r in rows if r.target_type == "user"]
    )
    fields = {
        f.id: f
        for f in (
            await db.execute(
                select(EventCustomField).where(
                    EventCustomField.id.in_(
                        [r.target_id for r in rows if r.target_type == "custom_field"]
                        or [uuid.uuid4()]
                    )
                )
            )
        ).scalars()
    }
    event_ids = [r.target_id for r in rows if r.target_type == "event"] + [
        f.event_id for f in fields.values()
    ]
    event_names = {
        e.id: e.name
        for e in (
            await db.execute(select(Event).where(Event.id.in_(event_ids or [uuid.uuid4()])))
        ).scalars()
    }
    live_leads = set(
        (
            await db.execute(
                select(Lead.id).where(
                    Lead.id.in_(
                        [r.target_id for r in rows if r.target_type == "lead"] or [uuid.uuid4()]
                    )
                )
            )
        ).scalars()
    )
    zone = (getattr(request.state, "company", None) or company.fallback()).default_timezone
    return page(
        request,
        "activity.html",
        user=user,
        rows=[
            {
                "row": r,
                "when": _local(r.occurred_at, zone),
                "actor": names.get(r.actor_id, "System") if r.actor_id else "System",
                "label": _ACTIVITY_LABELS.get(r.action, r.action),
                "target": _activity_target(r, names, fields, event_names),
                "target_href": _activity_href(r, names, fields, event_names, live_leads),
            }
            for r in rows
        ],
        zone=_zone_place(zone),
        next_query=f"?cursor={next_cursor}&limit={limit}" if next_cursor else None,
        retention_days=settings.admin_activity_retention_days,
    )


# --- Team (spec USER-1/USER-2) ------------------------------------------------------------- #


def _sign_in_policy() -> dict:
    domains = [d.strip() for d in settings.allowed_email_domains.split(",") if d.strip()]
    methods = []
    if settings.oidc_enabled:
        methods.append("single sign-on")
    if settings.email_otp_enabled:
        methods.append("email code")
    return {"domains": domains, "methods": methods}


async def _team_page(
    request: Request,
    db: AsyncSession,
    user: User,
    *,
    status_code: int = 200,
    error: str | None = None,
    saved: str | None = None,
    draft: dict | None = None,
):
    users = (await db.execute(select(User).order_by(User.created_at))).scalars().all()
    return page(
        request,
        "team.html",
        status_code=status_code,
        user=user,
        users=users,
        csrf_token=sessions.csrf_token(session_secret(request)),
        policy=_sign_in_policy(),
        error=error,
        saved=saved,
        draft=draft or {"email": "", "full_name": "", "role": "member"},
        display_name=team.display_name,
    )


@web.get("/team")
async def team_page(request: Request, db: AsyncSession = Depends(get_db, scope="function")):
    if not session_secret(request):
        return RedirectResponse("/admin/auth/sign-in", status_code=303)
    _, user = await sessions.current_session(db, session_secret(request))
    return await _team_page(
        request, db, user, saved=_TEAM_SAVED.get(request.query_params.get("saved", ""))
    )


@web.post("/team")
async def team_create(
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    request_id: str = Depends(get_request_id),
):
    secret = session_secret(request)
    data = await checked_form(request, secret)
    _, user = await sessions.current_session(db, secret)
    draft = {
        "email": data.get("email", ""),
        "full_name": data.get("full_name", ""),
        "role": data.get("role", "member"),
    }
    try:
        # The same validation AND normalization as sign-in, so the person's own first sign-in
        # matches the pre-created row byte for byte.
        email = str(EmailStartRequest(email=draft["email"]).email)
    except ValidationError:
        return await _team_page(
            request, db, user, status_code=422, error="Enter a valid email address.", draft=draft
        )
    try:
        await team.create_user(
            db,
            actor=CurrentUser(id=user.id, role=user.role),
            email=email,
            full_name=draft["full_name"] or None,
            role=draft["role"],
            request_id=request_id,
        )
    except team.UserError as exc:
        message = {
            "user_exists": "A teammate with this email already exists (see the list below).",
            "this email domain is not permitted": (
                "That email domain is not allowed by this deployment's sign-in policy."
            ),
        }.get(exc.detail, exc.detail)
        return await _team_page(
            request, db, user, status_code=exc.status_code, error=message, draft=draft
        )
    return RedirectResponse("/admin/team?saved=added", status_code=303)


_TEAM_ACTIONS = {
    "rename": "Rename",
    "role": "Change role",
    "remove": "Remove access",
    "restore": "Restore access",
    "transfer": "Transfer ownership",
}
# The confirmation after a Team change names what changed (the URL holds only the key).
_TEAM_SAVED = {
    "added": "Teammate added.",
    "rename": "Name changed.",
    "role": "Role changed.",
    "remove": "Access removed.",
    "restore": "Access restored.",
    "transfer": "Ownership transferred.",
}


@web.post("/team/{user_id}")
async def team_action(
    user_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    request_id: str = Depends(get_request_id),
):
    secret = session_secret(request)
    data = await checked_form(request, secret)
    _, user = await sessions.current_session(db, secret)
    action = data.get("action", "")
    if action not in _TEAM_ACTIONS:
        raise HTTPException(422)
    target = (await db.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
    if target is None:
        raise HTTPException(404)
    # Refuse before offering a confirmation page for something the actor may not do.
    refused = team.refusal(CurrentUser(id=user.id, role=user.role), target, action)
    if refused is not None:
        return await _team_page(
            request, db, user, status_code=refused.status_code, error=refused.detail
        )
    # Destructive or irreversible actions confirm first, naming the teammate. The confirmation
    # is itself a POST carrying confirm=1, so a GET can never perform them.
    if action in ("remove", "transfer") and data.get("confirm") != "1":
        return page(
            request,
            "team_confirm.html",
            user=user,
            target=target,
            action=action,
            action_label=_TEAM_ACTIONS[action],
            csrf_token=sessions.csrf_token(secret),
            display_name=team.display_name,
        )
    changes: dict = {}
    if action == "rename":
        changes["full_name"] = data.get("full_name", "")
    elif action == "role":
        changes["role"] = data.get("role", "")
        if changes["role"] not in team.ASSIGNABLE_ROLES:
            raise HTTPException(422)
    elif action == "remove":
        changes["disabled"] = True
    elif action == "restore":
        changes["disabled"] = False
    elif action == "transfer":
        changes["role"] = "owner"
    try:
        await team.update_user(
            db,
            actor=CurrentUser(id=user.id, role=user.role),
            target_id=target.id,
            request_id=request_id,
            **changes,
        )
    except team.UserError as exc:
        return await _team_page(request, db, user, status_code=exc.status_code, error=exc.detail)
    return RedirectResponse(f"/admin/team?saved={action}", status_code=303)


@web.post("/auth/logout")
async def logout(request: Request, db: AsyncSession = Depends(get_db, scope="function")):
    secret = session_secret(request)
    await checked_form(request, secret)
    session, _ = await sessions.current_session(db, secret)
    session.revoked_at = security.now()
    response = RedirectResponse("/admin/auth/sign-in", status_code=303)
    clear_cookie(response, sessions.SESSION_COOKIE)
    clear_cookie(response, sessions.TRANSACTION_COOKIE)
    return response
