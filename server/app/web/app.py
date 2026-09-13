import base64
import hashlib
import hmac
import logging
import uuid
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
from app.core import auth, company, oidc, security
from app.core import users as team
from app.core import web_sessions as sessions
from app.core.request_id import get_request_id
from app.database import get_db
from app.deps import CurrentUser
from app.models import User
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
