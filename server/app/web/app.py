import base64
import hashlib
import hmac
import logging
import uuid
from datetime import date
from urllib.parse import parse_qsl, urlencode
from zoneinfo import available_timezones

from cryptography.fernet import InvalidToken
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.config import settings
from app.core import auth, company, idempotency, oidc, security, stats
from app.core import events as configuration
from app.core import users as team
from app.core import web_sessions as sessions
from app.core.request_id import get_request_id
from app.database import get_db
from app.deps import CurrentUser
from app.models import Event, EventCustomField, User
from app.schemas import EmailStartRequest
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


@web.exception_handler(StarletteHTTPException)
async def http_error(request: Request, exc: StarletteHTTPException):
    # Do not reflect request values or provider exception messages.
    if exc.detail == "csrf_failed":
        return error_page(
            request, 403, "This request could not be verified. Reopen the form and try again."
        )
    return error_page(request, exc.status_code)


@web.exception_handler(RequestValidationError)
async def validation_error(request: Request, exc: RequestValidationError):
    return error_page(request, 422)


class Refused(Exception):
    """A rendered refusal (422/409 page) raised out of the request so the transaction rolls
    back: a handler that *returned* the page would commit whatever the refused operation had
    already assigned."""

    def __init__(self, response):
        self.response = response


@web.exception_handler(Refused)
async def refused(request: Request, exc: Refused):
    return exc.response


async def checked_form(request: Request, secret: str) -> dict[str, str]:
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
            body.decode(), max_num_fields=12, keep_blank_values=True, errors="strict"
        )
    except (ValueError, UnicodeError) as exc:
        raise HTTPException(422) from exc
    data = dict(entries)
    if len(data) != len(entries):
        raise HTTPException(422)
    actual = data.get("csrf_token", "")
    if not secret or not hmac.compare_digest(actual.encode(), sessions.csrf_token(secret).encode()):
        raise HTTPException(403, "csrf_failed")
    return data


def transaction_secret(request: Request) -> str:
    return request.cookies.get(sessions.TRANSACTION_COOKIE, "")


def session_secret(request: Request) -> str:
    return request.cookies.get(sessions.SESSION_COOKIE, "")


def login_page(request: Request, secret: str, *, status_code=200, error=None):
    return page(
        request,
        "login.html",
        status_code=status_code,
        csrf_token=sessions.csrf_token(secret),
        oidc_enabled=settings.web_oidc_enabled,
        email_enabled=settings.email_otp_enabled,
        error=error,
    )


@web.get("/auth/sign-in")
async def sign_in(request: Request, db: AsyncSession = Depends(get_db, scope="function")):
    secret = await sessions.create_transaction(db)
    response = login_page(request, secret)
    set_cookie(response, sessions.TRANSACTION_COOKIE, secret, sessions.TRANSACTION_TTL)
    return response


@web.get("/")
async def home(request: Request, db: AsyncSession = Depends(get_db, scope="function")):
    if not session_secret(request):
        return RedirectResponse("/admin/auth/sign-in", status_code=303)
    _, user = await sessions.current_session(db, session_secret(request))
    return page(
        request, "home.html", user=user, csrf_token=sessions.csrf_token(session_secret(request))
    )


@web.post("/auth/email/start")
async def email_start(request: Request, db: AsyncSession = Depends(get_db, scope="function")):
    secret = transaction_secret(request)
    data = await checked_form(request, secret)
    transaction = await sessions.get_transaction(db, secret, "login")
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
        messages = {
            403: "This email domain is not permitted. Use your company email address.",
            401: "This account cannot sign in. Contact your company owner.",
            429: "A code was recently sent. Wait before requesting another.",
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


@web.get("/auth/email/code")
async def email_code(request: Request, db: AsyncSession = Depends(get_db, scope="function")):
    secret = transaction_secret(request)
    await sessions.get_transaction(db, secret, "email")
    if not settings.email_otp_enabled:
        raise HTTPException(404)
    return page(request, "code.html", csrf_token=sessions.csrf_token(secret))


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
        return page(
            request,
            "code.html",
            status_code=422,
            csrf_token=sessions.csrf_token(secret),
            error="Enter the six-digit code from your email.",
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
            return page(
                request,
                "code.html",
                status_code=401,
                csrf_token=sessions.csrf_token(secret),
                error="That code was not accepted. Try again.",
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
    conflict: company.Company | None = None,
    saved: bool = False,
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
    )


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
        saved=current.revision > 0
        and request.query_params.get("saved") == str(current.revision),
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
            status_code=422,
            error=str(exc),
        )
    except company.CompanyChanged:
        # Saving again from the conflict page deliberately replaces the colleague's values.
        return _company_page(
            request,
            user,
            current,
            values=changes,
            expected_revision=current.revision,
            status_code=409,
            conflict=current,
        )
    return RedirectResponse(f"/admin/company?saved={saved.revision}", status_code=303)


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
    for field in ("location", "description", "campaign_name"):
        if text(values.get(field)) != getattr(current, field):
            differs.add(field)
    if bool(values.get("leaderboard_enabled")) != current.leaderboard_enabled:
        differs.add("leaderboard_enabled")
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
        saved=saved,
        # A re-rendered form (conflict or error) holds unsaved entries: arm the warning.
        dirty=conflict is not None or error is not None,
        timezones=_TIMEZONES,
        consent_basis=configuration.DEFAULT_CONSENT_BASIS,
        notice_version=configuration.DEFAULT_NOTICE_VERSION,
        form_token=uuid.uuid4(),
    )


def _event_values(event: Event) -> dict:
    return {
        "name": event.name,
        "starts_at": event.starts_at.isoformat(),
        "ends_at": event.ends_at.isoformat() if event.ends_at else "",
        "timezone": event.timezone,
        "location": event.location or "",
        "description": event.description or "",
        "campaign_name": event.campaign_name or "",
        "leaderboard_enabled": event.leaderboard_enabled,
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
        saved=request.query_params.get("saved") == "1",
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
    }
    return _event_form(request, user, mode="new", values=values)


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
    if claimed.is_replay:
        return RedirectResponse(
            f"/admin/events/{claimed.replay_body['event_id']}?saved=1", status_code=303
        )
    try:
        changes = _event_changes(data)
        event = await configuration.create(
            db,
            actor=CurrentUser(id=user.id, role=user.role),
            request_id=request_id,
            changed_fields=list(changes),
            **changes,
        )
    except configuration.EventInvalid as exc:
        await idempotency.release(db, claimed.receipt_id)
        return _event_form(
            request, user, mode="new", values=values, status_code=422, error=str(exc)
        )
    await idempotency.finish(db, claimed.receipt_id, 303, {"event_id": str(event.id)})
    return RedirectResponse(f"/admin/events/{event.id}?saved=1", status_code=303)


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
        summary=summary,
        review_count=await configuration.review_count(db, event.id),
        fields=fields,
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
        return RedirectResponse("/admin/events?saved=1", status_code=303)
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
            consent_basis=configuration.DEFAULT_CONSENT_BASIS,
            notice_version=configuration.DEFAULT_NOTICE_VERSION,
            request_id=request_id,
            changed_fields=[f for f in _EVENT_FORM_FIELDS] + ["leaderboard_enabled"],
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
    saved: bool = False,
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
    _, user = await sessions.current_session(db, session_secret(request))
    return await _team_page(request, db, user, saved=request.query_params.get("saved") == "1")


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
    return RedirectResponse("/admin/team?saved=1", status_code=303)


_TEAM_ACTIONS = {
    "rename": "Rename",
    "role": "Change role",
    "remove": "Remove access",
    "restore": "Restore access",
    "transfer": "Transfer ownership",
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
    return RedirectResponse("/admin/team?saved=1", status_code=303)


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
