"""Transport-level contracts of the portal Team page: the confirmation step, escaping of
teammate-supplied text, the bounded form parser, role tampering, and the shared owner
invariant across both transports. Spec USER-1/USER-2, section 4, acceptance scenario 11.
"""

import asyncio
import unicodedata
import uuid

import pytest
from sqlalchemy import func, select

from app.config import settings
from app.database import SessionLocal
from app.models import User, WebSession
from tests.helpers import auth, otp_login
from tests.test_web_auth import ORIGIN, csrf, web_login
from tests.test_web_auth import browser as browser  # noqa: PLC0414 — reused fixture

HOSTILE_NAME = '"><script>alert(1)</script>'


async def _post(browser, path, page, **data):
    return await browser.post(
        path, headers={"Origin": ORIGIN}, data={"csrf_token": csrf(page), **data}
    )


async def _seed(email: str, role: str = "member", full_name: str | None = None) -> str:
    async with SessionLocal() as db:
        user = User(email=email, role=role, full_name=full_name)
        db.add(user)
        await db.commit()
        return str(user.id)


async def _snapshot() -> list[tuple]:
    async with SessionLocal() as db:
        return (
            await db.execute(
                select(User.email, User.role, User.full_name, User.disabled_at).order_by(
                    User.email
                )
            )
        ).all()


# --- the confirmation step ----------------------------------------------------------------- #


@pytest.mark.parametrize("action", ["remove", "transfer"])
async def test_a_get_can_never_perform_a_confirmed_action(browser, action):
    """Spec PR 5 decisions: "the confirmation is itself a POST, so no GET performs them".
    A prefetch, a pasted link, or a crawler following `?confirm=1` must change nothing."""
    await web_login(browser, "owner@example.com")
    target = await _seed("rep@example.com")
    before = await _snapshot()
    for url in (
        f"/admin/team/{target}",
        f"/admin/team/{target}?action={action}&confirm=1",
        f"/admin/team?action={action}&confirm=1",
    ):
        r = await browser.get(url)
        assert r.status_code in (405, 200), (url, r.status_code)
        if r.status_code == 200:
            # Only the list page may answer a GET, and only as the list page.
            assert "Remove access?" not in r.text and "Transfer ownership?" not in r.text
    assert await _snapshot() == before


@pytest.mark.parametrize("action", ["remove", "transfer"])
async def test_the_confirmation_page_changes_nothing_and_needs_the_flag(browser, action):
    """The first POST is a question, not the answer; only `confirm=1` acts."""
    await web_login(browser, "owner@example.com")
    target = await _seed("rep@example.com", full_name="Rep Person")
    page = await browser.get("/admin/team")
    before = await _snapshot()
    for extra in ({}, {"confirm": "0"}, {"confirm": "true"}, {"confirm": "1 "}):
        r = await _post(browser, f"/admin/team/{target}", page, action=action, **extra)
        assert r.status_code == 200, (extra, r.status_code)
        assert "Cancel" in r.text
        assert await _snapshot() == before, extra
    r = await _post(browser, f"/admin/team/{target}", page, action=action, confirm="1")
    assert r.status_code == 303
    assert await _snapshot() != before


async def test_the_confirmation_page_names_the_teammate_and_the_consequences(browser):
    """Spec section 4: "Destructive actions show the actual ... teammate and their
    consequences"; USER-2 requires the disconnected-device caveat."""
    await web_login(browser, "owner@example.com")
    target = await _seed("rep@example.com", full_name="Rep Person")
    page = await browser.get("/admin/team")
    r = await _post(browser, f"/admin/team/{target}", page, action="remove")
    assert "Rep Person" in r.text and "rep@example.com" in r.text
    assert "cannot be erased" in r.text
    assert 'href="/admin/team"' in r.text  # a way out that performs nothing


# --- escaping ------------------------------------------------------------------------------ #


async def test_a_hostile_display_name_is_escaped_everywhere_it_is_shown(browser):
    """A teammate's name is admin-supplied text rendered in a table cell, in a text input's
    `value`, in an accessible label, and on the confirmation page. Autoescaping has to hold in
    all four places, including the attribute contexts where `<` alone is not enough."""
    await web_login(browser, "owner@example.com")
    target = await _seed("rep@example.com", full_name=HOSTILE_NAME)
    page = await browser.get("/admin/team")
    assert page.status_code == 200
    assert HOSTILE_NAME not in page.text
    assert "<script>alert(1)</script>" not in page.text
    assert "&lt;script&gt;" in page.text
    assert '&#34;&gt;&lt;script&gt;' in page.text  # the value="..." attribute is closed safely
    confirm = await _post(browser, f"/admin/team/{target}", page, action="remove")
    assert confirm.status_code == 200
    assert "<script>alert(1)</script>" not in confirm.text
    assert "&lt;script&gt;" in confirm.text


async def test_a_hostile_name_submitted_through_the_page_comes_back_escaped(browser):
    """The round trip: the rename form accepts the text, stores it verbatim, and the redisplay
    is still inert."""
    await web_login(browser, "owner@example.com")
    target = await _seed("rep@example.com")
    page = await browser.get("/admin/team")
    r = await _post(
        browser, f"/admin/team/{target}", page, action="rename", full_name=HOSTILE_NAME
    )
    assert r.status_code == 303
    async with SessionLocal() as db:
        stored = (
            await db.execute(select(User.full_name).where(User.id == uuid.UUID(target)))
        ).scalar_one()
    assert stored == HOSTILE_NAME  # stored as typed; escaping is a rendering concern
    page = await browser.get("/admin/team")
    assert "<script>alert(1)</script>" not in page.text and "&lt;script&gt;" in page.text


async def test_a_hostile_draft_email_is_escaped_when_the_form_comes_back(browser):
    """An invalid address is redisplayed in `value="..."`; a rejected entry must not become
    markup on the way back."""
    await web_login(browser, "owner@example.com")
    page = await browser.get("/admin/team")
    r = await _post(
        browser, "/admin/team", page, email=HOSTILE_NAME, full_name="", role="member"
    )
    assert r.status_code == 422
    assert "<script>alert(1)</script>" not in r.text and "&lt;script&gt;" in r.text


# --- the bounded form parser ---------------------------------------------------------------- #


async def test_the_add_form_is_bounded_at_twelve_fields(browser):
    """`checked_form` caps a submission at twelve fields. The add form sends four, so the cap
    is headroom, not a limit a real submission can reach — but it must actually hold."""
    await web_login(browser, "owner@example.com")
    page = await browser.get("/admin/team")
    base = {
        "csrf_token": csrf(page),
        "email": "grace@example.com",
        "full_name": "Grace Hopper",
        "role": "admin",
    }
    twelve = {**base, **{f"pad{i}": "x" for i in range(8)}}
    r = await browser.post("/admin/team", headers={"Origin": ORIGIN}, data=twelve)
    assert r.status_code == 303, r.text

    thirteen = {**base, "email": "ada@example.com", **{f"pad{i}": "x" for i in range(9)}}
    r = await browser.post("/admin/team", headers={"Origin": ORIGIN}, data=thirteen)
    assert r.status_code == 422
    async with SessionLocal() as db:
        emails = [e for (e,) in (await db.execute(select(User.email))).all()]
    assert "ada@example.com" not in emails and "grace@example.com" in emails


async def test_a_repeated_field_is_refused_rather_than_last_one_wins(browser):
    """Two `role` values in one body must not let the second quietly override the first."""
    await web_login(browser, "owner@example.com")
    page = await browser.get("/admin/team")
    body = (
        f"csrf_token={csrf(page)}&email=grace@example.com&full_name=G&role=member&role=admin"
    )
    r = await browser.post(
        "/admin/team",
        headers={"Origin": ORIGIN, "Content-Type": "application/x-www-form-urlencoded"},
        content=body,
    )
    assert r.status_code == 422
    async with SessionLocal() as db:
        assert (await db.execute(select(func.count()).select_from(User))).scalar_one() == 1


# --- tampering with the role fields ---------------------------------------------------------- #


@pytest.mark.parametrize("role", ["owner", "", "Admin", "superuser"])
async def test_the_add_form_cannot_be_tampered_into_another_role(browser, role):
    """Spec USER-1: "Creation cannot assign owner". The select offers member/admin; a crafted
    body gets a refusal, not an owner."""
    await web_login(browser, "owner@example.com")
    page = await browser.get("/admin/team")
    r = await _post(
        browser, "/admin/team", page, email="grace@example.com", full_name="", role=role
    )
    assert r.status_code == 422, r.text
    async with SessionLocal() as db:
        roles = [r for (r,) in (await db.execute(select(User.role))).all()]
    assert roles == ["owner"]  # only the signed-in owner exists


@pytest.mark.parametrize("role", ["owner", "", "member2"])
async def test_the_row_role_control_cannot_be_tampered_into_a_transfer(browser, role):
    """`action=role` is restricted to the assignable roles, so it can never be used as an
    undeclared ownership transfer that skips the confirmation page."""
    await web_login(browser, "owner@example.com")
    target = await _seed("rep@example.com")
    page = await browser.get("/admin/team")
    r = await _post(browser, f"/admin/team/{target}", page, action="role", role=role)
    assert r.status_code == 422, r.text
    async with SessionLocal() as db:
        roles = dict((await db.execute(select(User.email, User.role))).all())
    assert roles == {"owner@example.com": "owner", "rep@example.com": "member"}


async def test_an_unknown_target_is_a_404_page_not_a_crash(browser):
    await web_login(browser, "owner@example.com")
    page = await browser.get("/admin/team")
    r = await _post(browser, f"/admin/team/{uuid.uuid4()}", page, action="remove", confirm="1")
    assert r.status_code == 404
    r = await _post(browser, "/admin/team/not-a-uuid", page, action="remove", confirm="1")
    assert r.status_code == 422


# --- one owner across both transports --------------------------------------------------------- #


async def test_a_portal_transfer_racing_an_api_transfer_leaves_one_owner(browser, client):
    """Both transports now call the same `core.users.update_user`; the owner invariant has to
    hold when they run at the same moment, not only within one transport (spec USER-2)."""
    await web_login(browser, "owner@example.com")
    owner = auth((await otp_login(client, "owner@example.com"))["access_token"])
    first = await _seed("a@example.com", role="admin")
    second = await _seed("b@example.com", role="admin")
    page = await browser.get("/admin/team")
    portal, api = await asyncio.gather(
        _post(browser, f"/admin/team/{first}", page, action="transfer", confirm="1"),
        client.patch(f"/v1/users/{second}", json={"role": "owner"}, headers=owner),
    )
    assert {portal.status_code, api.status_code} <= {303, 200, 403, 409}, (
        portal.status_code,
        api.status_code,
    )
    winners = (portal.status_code == 303) + (api.status_code == 200)
    assert winners == 1, (portal.status_code, api.status_code)
    async with SessionLocal() as db:
        roles = dict((await db.execute(select(User.email, User.role))).all())
    assert list(roles.values()).count("owner") == 1, roles
    assert roles["owner@example.com"] == "admin"


# --- browser sessions versus native generations ------------------------------------------------ #


async def test_browser_sessions_are_revoked_by_row_not_by_generation(browser, client):
    """Browser sessions carry no generation: they are independent rows, revoked explicitly.
    Pinned here because the two mechanisms must stay in step — an account-wide native logout
    ends the portal session, and restoring access never revives a revoked row."""
    await web_login(browser, "owner@example.com")
    native = await otp_login(client, "owner@example.com")
    assert (await browser.get("/admin/team")).status_code == 200

    r = await client.post(
        "/v1/auth/logout", json={"all_devices": True}, headers=auth(native["access_token"])
    )
    assert r.status_code == 204
    assert (await browser.get("/admin/team")).status_code == 401
    async with SessionLocal() as db:
        revoked = (
            await db.execute(select(WebSession.revoked_at).order_by(WebSession.created_at))
        ).scalars().all()
    assert revoked and all(value is not None for value in revoked)

    # Signing in again works at the new generation: the bump gates tokens, not sessions.
    assert (await web_login(browser, "owner@example.com")).status_code == 303
    assert (await browser.get("/admin/team")).status_code == 200
    assert (await client.get("/v1/me", headers=auth(native["access_token"]))).status_code == 401


async def test_removing_access_ends_the_portal_session_and_restoring_does_not_revive_it(
    browser, client
):
    """Spec USER-2: "Reactivation ... does not revive revoked sessions"."""
    owner_tokens = await otp_login(client, "owner@example.com")
    owner = auth(owner_tokens["access_token"])
    assert (
        await client.post(
            "/v1/users", json={"email": "admin2@example.com", "role": "admin"}, headers=owner
        )
    ).status_code == 201
    assert (await web_login(browser, "admin2@example.com")).status_code == 303
    assert (await browser.get("/admin/team")).status_code == 200
    admin_id = (
        await client.get("/v1/users", headers=owner)
    ).json()
    admin_id = next(u["id"] for u in admin_id if u["email"] == "admin2@example.com")

    assert (
        await client.patch(f"/v1/users/{admin_id}", json={"disabled": True}, headers=owner)
    ).status_code == 200
    assert (await browser.get("/admin/team")).status_code == 401
    assert (
        await client.patch(f"/v1/users/{admin_id}", json={"disabled": False}, headers=owner)
    ).status_code == 200
    # The first refusal cleared the dead cookie; without one the page sends the browser to sign-in.
    assert (await browser.get("/admin/team")).status_code == 303


# --- addresses entered on the page -------------------------------------------------------------- #


@pytest.mark.parametrize(
    "typed,expected",
    [
        ("Grace.Hopper@Example.COM", "grace.hopper@example.com"),
        ("  grace.hopper@example.com  ", "grace.hopper@example.com"),
    ],
)
async def test_the_page_stores_the_address_sign_in_will_look_up(browser, client, typed, expected):
    await web_login(browser, "owner@example.com")
    page = await browser.get("/admin/team")
    r = await _post(browser, "/admin/team", page, email=typed, full_name="Grace", role="admin")
    assert r.status_code == 303, r.text
    async with SessionLocal() as db:
        emails = [e for (e,) in (await db.execute(select(User.email))).all()]
    assert expected in emails
    tokens = await otp_login(client, expected)
    me = (await client.get("/v1/me", headers=auth(tokens["access_token"]))).json()
    assert me["full_name"] == "Grace" and me["role"] == "admin"
    async with SessionLocal() as db:
        assert (await db.execute(select(func.count()).select_from(User))).scalar_one() == 2


async def test_a_decomposed_unicode_address_typed_on_the_page_is_one_account(browser, client):
    """DEFECT PROOF (spec USER-1 "normalized email", acceptance scenario 10 "yields one
    account"). `/v1/users` normalizes through `EmailStr`; the page validates with
    `EmailStartRequest` but then hands `core.users.create_user` the raw form value, which only
    strips and lowercases. A macOS/IME-decomposed address is therefore stored in a form no
    sign-in ever resolves to, so the teammate gets a second, unnamed member account and the
    duplicate guard does not fire."""
    await web_login(browser, "owner@example.com")
    decomposed = unicodedata.normalize("NFD", "müller@example.com")
    composed = unicodedata.normalize("NFC", "müller@example.com")
    assert decomposed != composed
    page = await browser.get("/admin/team")
    r = await _post(
        browser, "/admin/team", page, email=decomposed, full_name="Mia", role="admin"
    )
    assert r.status_code == 303, r.text

    tokens = await otp_login(client, composed)  # the teammate signs in the ordinary way
    me = (await client.get("/v1/me", headers=auth(tokens["access_token"]))).json()
    async with SessionLocal() as db:
        emails = sorted(e for (e,) in (await db.execute(select(User.email))).all())
    assert len(emails) == 2, f"the sign-in created a second account for one person: {emails}"
    assert me["full_name"] == "Mia" and me["role"] == "admin"


async def test_adding_the_same_person_twice_from_the_page_is_always_refused(browser):
    """The 409 guard has to survive any spelling of the same address (spec USER-1: "never
    silently reactivate")."""
    await web_login(browser, "owner@example.com")
    page = await browser.get("/admin/team")
    assert (
        await _post(
            browser, "/admin/team", page, email="grace@example.com", full_name="G", role="member"
        )
    ).status_code == 303
    for spelling in ("grace@example.com", "GRACE@example.com", " Grace@Example.com "):
        r = await _post(
            browser, "/admin/team", page, email=spelling, full_name="G2", role="admin"
        )
        assert r.status_code == 409, (spelling, r.status_code)
        assert "already exists" in r.text
    async with SessionLocal() as db:
        rows = (await db.execute(select(User.email, User.role, User.full_name))).all()
    assert sorted(rows) == [
        ("grace@example.com", "member", "G"),
        ("owner@example.com", "owner", "owner"),
    ]


# --- long content -------------------------------------------------------------------- #


async def test_the_table_renders_long_names_and_addresses_without_truncating_them(browser):
    """Spec scenario 20: long names must still be shown, wrapped by CSS rather than cut by the
    server. The row's controls stay present for the teammate they belong to."""
    await web_login(browser, "owner@example.com")
    long_name = ("Bartholomew " + "Featherstonehaugh " * 8).strip()
    long_email = ("very.long.local.part." * 4) + "person@subdomain.example.com"
    target = await _seed(long_email, full_name=long_name)
    page = await browser.get("/admin/team")
    assert page.status_code == 200
    assert long_name in page.text and long_email in page.text
    assert f'action="/admin/team/{target}"' in page.text


# --- the read-only sign-in policy ------------------------------------------------------- #


async def test_the_policy_card_names_every_configured_sign_in_method(browser, monkeypatch):
    """Spec USER-1: the Team screen "displays the configured sign-in/domain policy read-only"
    and states "when no usable authentication method is configured"."""
    await web_login(browser, "owner@example.com")
    monkeypatch.setattr(settings, "oidc_issuer", "https://idp.example.com")
    monkeypatch.setattr(settings, "oidc_client_id", "native-client")
    monkeypatch.setattr(settings, "allowed_email_domains", "example.com, partner.example")
    page = await browser.get("/admin/team")
    assert "single sign-on and email code" in page.text
    assert "example.com, partner.example can sign in" in page.text
    assert "scanme does not email them" in page.text

    # The template also has a "No sign-in method is configured" branch, but it is unreachable:
    # a deployment with neither method fails the portal's own configuration gate first, so the
    # whole portal answers 503 rather than rendering the page. Pinned so the dead branch is a
    # known one.
    monkeypatch.setattr(settings, "oidc_issuer", "")
    monkeypatch.setattr(settings, "email_provider", "disabled")
    page = await browser.get("/admin/team")
    assert page.status_code == 503
    assert "No sign-in method is configured" not in page.text


# --- names the portal has to reject or ignore ---------------------------------------------- #


@pytest.mark.parametrize("name", ["a\nb", "a\tb", "a\x7fb", "x" * 201])
async def test_a_rename_with_control_characters_or_over_the_limit_is_refused(browser, name):
    """`_clean_name` is the only guard on this path: the page's `maxlength` is advisory and the
    portal never goes through the API schema's length check."""
    await web_login(browser, "owner@example.com")
    target = await _seed("rep@example.com", full_name="Rey Ortiz")
    page = await browser.get("/admin/team")
    r = await _post(browser, f"/admin/team/{target}", page, action="rename", full_name=name)
    assert r.status_code == 422, (name, r.status_code)
    async with SessionLocal() as db:
        stored = (
            await db.execute(select(User.full_name).where(User.id == uuid.UUID(target)))
        ).scalar_one()
    assert stored == "Rey Ortiz"


async def test_renaming_someone_to_the_name_they_already_have_records_nothing(browser):
    """PR 2's convention: "A PATCH that changes nothing records nothing". Surrounding
    whitespace is not a change either."""
    from app.models import AdminActivity

    await web_login(browser, "owner@example.com")
    target = await _seed("rep@example.com", full_name="Rey Ortiz")
    page = await browser.get("/admin/team")
    for typed in ("Rey Ortiz", "  Rey Ortiz  "):
        r = await _post(browser, f"/admin/team/{target}", page, action="rename", full_name=typed)
        assert r.status_code == 303, typed
    async with SessionLocal() as db:
        renames = (
            await db.execute(
                select(func.count())
                .select_from(AdminActivity)
                .where(AdminActivity.action == "user.renamed")
            )
        ).scalar_one()
    assert renames == 0


# --- AI-4124: each Team change names what changed ------------------------------------------ #


def test_every_team_action_has_its_own_confirmation():
    """team_action redirects to `?saved=<action>`; an action without an entry would succeed
    and then show no confirmation at all."""
    from app.web.app import _TEAM_ACTIONS, _TEAM_SAVED

    assert set(_TEAM_ACTIONS) <= set(_TEAM_SAVED), set(_TEAM_ACTIONS) - set(_TEAM_SAVED)
    assert len(set(_TEAM_SAVED.values())) == len(_TEAM_SAVED)  # each one says something else


async def test_the_team_flash_shows_only_its_known_outcomes(browser):
    await web_login(browser, "owner@example.com")
    for value in ("1", "Added", HOSTILE_NAME, "Teammate added."):
        page = await browser.get("/admin/team", params={"saved": value})
        assert page.status_code == 200
        assert 'role="status"' not in page.text, value
        assert "<script>" not in page.text
    page = await browser.get("/admin/team?saved=transfer")
    assert 'role="status">Ownership transferred.</p>' in page.text
