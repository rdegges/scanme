"""Hostile and lossy paths through the portal Company page (spec COMP-1/COMP-2, section 4).

`test_web_company.py` covers the happy round trip, the conflict, and the ordinary refusals.
This file covers what an admin's browser (or something pretending to be one) can do that the
page must survive without saving the wrong thing: a session that ends while the form is open,
a role that is taken away, oversized and over-stuffed bodies, hostile text, the exact length
boundaries, and the second save after a conflict.
"""

import re
from datetime import timedelta

import pytest
from sqlalchemy import func, select, update

from app.config import settings
from app.core import company, security
from app.core import web_sessions as sessions
from app.database import SessionLocal
from app.models import AdminActivity, CompanySettings, User, WebSession
from app.web.views import ASSET_ROOT
from tests.helpers import auth, otp_login
from tests.test_web_auth import ORIGIN, csrf, web_login
from tests.test_web_auth import browser as browser  # noqa: PLC0414 — reused fixture
from tests.test_web_company import FORM


def form(page, expected_revision, **over) -> dict:
    return {
        "csrf_token": csrf(page),
        "expected_revision": str(expected_revision),
        **FORM,
        **over,
    }


async def post(browser, data, **kwargs):
    return await browser.post(
        "/admin/company", headers={"Origin": ORIGIN}, data=data, **kwargs
    )


async def stored() -> CompanySettings | None:
    async with SessionLocal() as db:
        return (
            await db.execute(select(CompanySettings).where(CompanySettings.id == 1))
        ).scalar_one_or_none()


async def activity_count() -> int:
    async with SessionLocal() as db:
        return (
            await db.execute(
                select(func.count())
                .select_from(AdminActivity)
                .where(AdminActivity.action == "company.updated")
            )
        ).scalar_one()


# --- the session ends while the form is open ------------------------------------------- #


@pytest.mark.parametrize("expiry", ["idle_expires_at", "absolute_expires_at", "revoked_at"])
async def test_expired_session_between_opening_and_saving_saves_nothing(browser, expiry):
    """Spec section 4: expiry asks for sign-in again and must not silently submit the form
    the admin had open. The CSRF token is derived from the cookie, so it still matches — the
    refusal has to come from the session lookup, not from CSRF."""
    await web_login(browser, "owner@example.com")
    page = await browser.get("/admin/company")
    data = form(page, 0, display_name="Never Saved Co")
    async with SessionLocal.begin() as db:
        await db.execute(
            update(WebSession).values({expiry: security.now() - timedelta(seconds=1)})
        )

    response = await post(browser, data)
    assert response.status_code == 401
    assert "Sign in again" in response.text
    assert "Never Saved Co" not in response.text  # the refusal does not echo the entries back
    assert sessions.SESSION_COOKIE not in browser.cookies  # 401 clears the dead cookie
    assert await stored() is None and await activity_count() == 0

    # Signing in again issues a new secret, so replaying the body the admin had open is
    # refused rather than applied on top of the fresh session.
    await web_login(browser, "owner@example.com")
    replay = await post(browser, data)
    assert replay.status_code == 403
    assert await stored() is None and await activity_count() == 0
    # The freshly loaded page does save, so the account itself is fine.
    assert (await post(browser, form(await browser.get("/admin/company"), 0))).status_code == 303
    assert (await stored()).revision == 1


async def test_management_access_lost_while_the_form_is_open(browser, client):
    """Spec section 4: permission loss replaces management content with an access-denied
    state, on the page and on the save."""
    await web_login(browser, "owner@example.com")
    page = await browser.get("/admin/company")
    async with SessionLocal.begin() as db:
        await db.execute(update(User).values(role="member"))

    read = await browser.get("/admin/company")
    assert read.status_code == 403
    assert "Access denied" in read.text and "Contact your company owner" in read.text
    save = await post(browser, form(page, 0, display_name="Demoted Co"))
    assert save.status_code == 403
    assert "Demoted Co" not in save.text
    assert await stored() is None and await activity_count() == 0


async def test_disabled_account_cannot_read_or_save(browser):
    await web_login(browser, "owner@example.com")
    page = await browser.get("/admin/company")
    async with SessionLocal.begin() as db:
        await db.execute(update(User).values(disabled_at=security.now()))
    assert (await browser.get("/admin/company")).status_code == 403
    assert (await post(browser, form(page, 0))).status_code == 403
    assert await stored() is None


# --- bodies that are not an honest browser form ---------------------------------------- #


async def test_oversized_body_is_refused_before_anything_is_saved(browser):
    """`checked_form` streams with a 16 KiB ceiling; a value past it never reaches validation."""
    await web_login(browser, "owner@example.com")
    page = await browser.get("/admin/company")
    response = await post(browser, form(page, 0, display_name="A" * 17_408))
    assert response.status_code == 413
    assert "too large" in response.text
    assert await stored() is None and await activity_count() == 0
    # Just under the ceiling is still refused, by validation, with the entry shown back.
    response = await post(browser, form(page, 0, display_name="B" * 4_000))
    assert response.status_code == 422 and "1 to 200 characters" in response.text
    assert await stored() is None


async def test_over_stuffed_and_duplicated_fields_are_refused(browser):
    """The form has seven fields; `max_num_fields=12` and the duplicate check stop parameter
    stuffing and HTTP parameter pollution before either can pick a winner."""
    await web_login(browser, "owner@example.com")
    page = await browser.get("/admin/company")
    stuffed = form(page, 0) | {f"junk{n}": "x" for n in range(6)}
    assert len(stuffed) == 13
    assert (await post(browser, stuffed)).status_code == 422
    assert await stored() is None

    # A repeated field would otherwise let last-wins override what the admin saw.
    body = "&".join(f"{k}={v}" for k, v in form(page, 0).items()) + "&display_name=Injected"
    response = await browser.post(
        "/admin/company",
        headers={"Origin": ORIGIN, "Content-Type": "application/x-www-form-urlencoded"},
        content=body,
    )
    assert response.status_code == 422
    assert await stored() is None and await activity_count() == 0


async def test_non_form_content_types_and_bad_encodings_are_refused(browser):
    await web_login(browser, "owner@example.com")
    page = await browser.get("/admin/company")
    assert (await browser.post("/admin/company", headers={"Origin": ORIGIN},
                               json=form(page, 0))).status_code == 422
    invalid_utf8 = await browser.post(
        "/admin/company",
        headers={"Origin": ORIGIN, "Content-Type": "application/x-www-form-urlencoded"},
        content=b"csrf_token=" + csrf(page).encode() + b"&expected_revision=0&display_name=%FF%FE",
    )
    assert invalid_utf8.status_code == 422
    assert (await browser.get("/admin/company")).status_code == 200  # still usable afterwards
    assert await stored() is None


@pytest.mark.parametrize(
    "expected,status",
    [("", 400), ("abc", 400), ("0x1", 400), ("1.0", 400), ("9" * 4400, 400), ("-1", 409),
     (str(2**40), 409)],
)
async def test_expected_revision_that_is_not_a_revision(browser, expected, status):
    """A revision the server cannot compare is a refusal, never a 500 and never a blind save.
    Values past the column's range are rejected in Python before they reach SQL."""
    await web_login(browser, "owner@example.com")
    page = await browser.get("/admin/company")
    response = await post(browser, form(page, 0) | {"expected_revision": expected})
    assert response.status_code == status
    assert await stored() is None and await activity_count() == 0


# --- hostile and awkward text ----------------------------------------------------------- #


async def test_markup_in_the_company_name_is_stored_and_always_escaped(browser, client):
    """The name is shown before sign-in, so it is the portal's one piece of attacker-reachable
    text on a public page. It is legal input; it must never be legal markup."""
    hostile = 'Acme "><script>alert(1)</script> & Co'
    await web_login(browser, "owner@example.com")
    page = await browser.get("/admin/company")
    assert (await post(browser, form(page, 0, display_name=hostile))).status_code == 303
    for path in ("/admin/company", "/admin/", "/admin/auth/sign-in"):
        body = (await browser.get(path)).text
        assert "<script>alert(1)</script>" not in body
        assert "&lt;script&gt;" in body
    form_page = await browser.get("/admin/company")
    assert 'value="Acme &#34;&gt;&lt;script&gt;' in form_page.text  # the quote cannot break out
    # The JSON readers are unaffected: escaping belongs to the HTML layer only.
    assert (await client.get("/v1/auth/config")).json()["org_name"] == hostile


async def test_markup_survives_the_refusal_path_escaped(browser):
    """A rejected save re-renders unvalidated entries; that is the easiest place to get this
    wrong, because the text never went through the database."""
    await web_login(browser, "owner@example.com")
    page = await browser.get("/admin/company")
    response = await post(
        browser,
        form(page, 0, display_name='"><script>x</script>', default_timezone="Mars/Olympus"),
    )
    assert response.status_code == 422
    assert "<script>x</script>" not in response.text
    assert "&lt;script&gt;x&lt;/script&gt;" in response.text
    assert await stored() is None


@pytest.mark.parametrize(
    "name", ["Ålesund Møbler", "شركة الأحداث", "会社 イベント", "Acme 🎪 Events", "Acme  Events"]
)
async def test_unicode_company_names_round_trip(browser, client, name):
    await web_login(browser, "owner@example.com")
    page = await browser.get("/admin/company")
    assert (await post(browser, form(page, 0, display_name=name))).status_code == 303
    assert (await client.get("/v1/auth/config")).json()["org_name"] == name
    assert (await stored()).display_name == name


@pytest.mark.parametrize(
    "name",
    [
        "Acme\u200bEvents",  # zero-width space
        "Acme\nEvents",
        "Acme\tEvents",
        "Acme\x00Events",
        "Acme\u202eEvents",  # right-to-left override
        "Acme\ufeffEvents",  # byte-order mark
    ],
)
async def test_invisible_and_control_characters_are_refused(browser, name):
    """Zero-width, bidi override, newline, tab, NUL: each would render as something other
    than what the admin typed on a page anyone can see before signing in."""
    await web_login(browser, "owner@example.com")
    page = await browser.get("/admin/company")
    response = await post(browser, form(page, 0, display_name=name))
    assert response.status_code == 422
    assert "control characters" in response.text
    assert await stored() is None


@pytest.mark.parametrize(
    "field,value,ok",
    [
        ("display_name", "N" * 200, True),
        ("display_name", "N" * 201, False),
        ("display_name", " " + "N" * 200 + " ", True),  # trimmed to exactly the limit
        ("privacy_policy_url", "https://e.example.com/" + "p" * 2026, True),
        ("privacy_policy_url", "https://e.example.com/" + "p" * 2027, False),
        ("privacy_policy_url", "http://e.example.com/", False),
        ("privacy_policy_url", "javascript:alert(1)", False),
        ("privacy_policy_url", "https:///no-host", False),
        # `urlsplit` lowercases the scheme for the check, so a shouted scheme is accepted and
        # stored as typed; every reader (portal link, iOS) lowercases before comparing too.
        ("privacy_policy_url", "HTTPS://e.example.com/", True),
        ("support_email", "a@b.example.com", True),
        ("support_email", "Help Desk <help@e.example.com>", False),
        ("support_email", "help@e.example.com, other@e.example.com", False),
        ("default_timezone", "America/Argentina/Rio_Gallegos", True),
        ("default_timezone", "../../etc/passwd", False),
        ("default_timezone", "/etc/localtime", False),
        ("default_timezone", "utc", False),  # IANA keys are case-sensitive
    ],
)
async def test_field_boundaries(browser, field, value, ok):
    await web_login(browser, "owner@example.com")
    page = await browser.get("/admin/company")
    response = await post(browser, form(page, 0, **{field: value}))
    assert response.status_code == (303 if ok else 422), response.text[:400]
    row = await stored()
    if ok:
        assert getattr(row, field) == value.strip()
    else:
        assert row is None


async def test_clearing_the_optional_fields_stores_nulls_not_the_environment(browser, client):
    """COMP-2: once a row exists, clearing an optional value must not quietly restore the
    environment fallback."""
    await web_login(browser, "owner@example.com")
    assert (await post(browser, form(await browser.get("/admin/company"), 0))).status_code == 303
    page = await browser.get("/admin/company")
    cleared = form(page, 1, privacy_policy_url="", support_email="")
    assert (await post(browser, cleared)).status_code == 303
    row = await stored()
    assert row.privacy_policy_url is None and row.support_email is None and row.revision == 2
    assert (await client.get("/v1/auth/config")).json()["privacy_policy_url"] is None
    assert 'placeholder="https://" value=""' in (await browser.get("/admin/company")).text


async def test_validate_refuses_unknown_fields(browser):
    """The shared core is what the API and the page both trust; a key neither form offers
    must not slip through to an ORM attribute."""
    with pytest.raises(ValueError, match="unknown field"):
        company.validate({"revision": 99})
    with pytest.raises(ValueError, match="unknown field"):
        company.validate({"updated_by": "x"})


# --- conflict, second save, and the saved banner ----------------------------------------- #


async def test_conflict_then_saving_again_replaces_the_colleague_once(browser, client):
    """The conflict page's Save is a deliberate overwrite: it must apply exactly once, land
    on revision 2, and leave one activity row per save — not one per attempt."""
    await web_login(browser, "owner@example.com")
    page = await browser.get("/admin/company")
    owner = auth((await otp_login(client, "owner@example.com"))["access_token"])
    colleague = await client.patch(
        "/v1/company",
        json={
            "expected_revision": 0,
            "display_name": "Colleague Co",
            "support_email": "colleague@example.com",
            "default_timezone": "Asia/Tokyo",
        },
        headers=owner,
    )
    assert colleague.status_code == 200 and colleague.json()["revision"] == 1
    assert await activity_count() == 1

    stale = await post(browser, form(page, 0, display_name="My Entry Co"))
    assert stale.status_code == 409
    assert await activity_count() == 1  # a refused save records nothing
    assert (await stored()).display_name == "Colleague Co"

    # The conflict page carries the revision the admin has now seen; saving again from it wins.
    again = await post(browser, form(stale, 1, display_name="My Entry Co"))
    assert again.status_code == 303
    row = await stored()
    assert row.revision == 2
    assert row.display_name == "My Entry Co"
    assert row.support_email == FORM["support_email"]  # every field replaced, not merged
    assert row.default_timezone == FORM["default_timezone"]
    assert await activity_count() == 2
    # And the winning save is not replayable: the same body is now stale in its turn.
    assert (await post(browser, form(stale, 1, display_name="Third Try Co"))).status_code == 409
    assert (await stored()).revision == 2 and await activity_count() == 2


async def test_conflict_on_a_deployment_that_was_never_saved_offers_revision_zero(browser):
    """A stale revision against an unsaved deployment must leave it unsaved, and the page it
    returns must be usable: the hidden revision has to be 0, not the stale one."""
    await web_login(browser, "owner@example.com")
    page = await browser.get("/admin/company")
    conflict = await post(browser, form(page, 7))
    assert conflict.status_code == 409
    assert 'name="expected_revision" value="0"' in conflict.text
    assert await stored() is None
    assert (await post(browser, form(conflict, 0))).status_code == 303
    assert (await stored()).revision == 1


async def test_saved_banner_on_a_fresh_page_changes_nothing(browser):
    """`?saved=1` is attacker- and bookmark-reachable. It may lie about a save; it may not
    cause one, and it must not show a conflict or an error."""
    await web_login(browser, "owner@example.com")
    page = await browser.get("/admin/company?saved=1")
    assert page.status_code == 200
    assert 'role="alert"' not in page.text
    assert 'name="expected_revision" value="0"' in page.text
    assert await stored() is None and await activity_count() == 0
    for query in ("?saved=0", "?saved=true", "?saved=1&saved=0", "?nonsense=1"):
        body = (await browser.get("/admin/company" + query)).text
        assert 'class="status"' not in body
    assert await stored() is None


# --- navigation and what the page shows -------------------------------------------------- #


async def test_navigation_strip_only_exists_for_a_management_session(browser):
    anonymous = await browser.get("/admin/auth/sign-in")
    assert anonymous.status_code == 200
    assert 'class="portal-nav"' not in anonymous.text
    assert 'href="/admin/company"' not in anonymous.text  # no management link before sign-in

    await web_login(browser, "owner@example.com")
    home = await browser.get("/admin/")
    company_page = await browser.get("/admin/company")
    for body in (home.text, company_page.text):
        assert 'class="portal-nav"' in body
    assert '<a href="/admin/events" aria-current="page">Events</a>' in home.text
    assert 'aria-current="page">Company' not in home.text
    assert '<a href="/admin/company" aria-current="page">Company</a>' in company_page.text
    assert 'aria-current="page">Home' not in company_page.text


async def test_public_fields_are_marked_and_the_private_ones_are_not(browser):
    """COMP-1: the screen identifies the display name and privacy URL as public. Two tags,
    on those two labels, and nowhere near the support email or the event defaults."""
    await web_login(browser, "owner@example.com")
    body = (await browser.get("/admin/company")).text
    assert body.count('class="public-tag"') == 2
    for field in company.PUBLIC:
        label = body.split(f'for="{field}"')[1].split("</label>")[0]
        assert '<span class="public-tag">Public</span>' in label
    for private in ("support_email", "default_timezone", "default_leaderboard_enabled"):
        label = body.split(f'for="{private}"')[1].split("</label>")[0]
        assert "public-tag" not in label


async def test_a_saved_name_replaces_the_environment_name_everywhere(browser, client):
    """Once a row exists the environment value must be gone from every rendered page, not
    merely overridden in one place."""
    await web_login(browser, "owner@example.com")
    fallback = settings.organization_name
    assert fallback and fallback in (await browser.get("/admin/company")).text
    assert (await post(browser, form(await browser.get("/admin/company"), 0))).status_code == 303
    for path in ("/admin/company", "/admin/company?saved=1", "/admin/", "/admin/auth/sign-in"):
        body = (await browser.get(path)).text
        assert fallback not in body, path
        assert "Acme Events" in body, path
    assert (await client.get("/v1/auth/config")).json()["org_name"] == "Acme Events"


async def test_the_company_page_is_never_cached_or_indexed(browser):
    await web_login(browser, "owner@example.com")
    page = await browser.get("/admin/company")
    assert page.headers["cache-control"] == "no-store"
    saved = await post(browser, form(page, 0))
    assert saved.headers["cache-control"] == "no-store"
    assert (await browser.get("/admin/company")).headers["cache-control"] == "no-store"
    assert (await post(browser, form(page, 0))).headers["cache-control"] == "no-store"  # 409


async def test_get_is_read_only_and_the_form_target_matches_the_route(browser):
    """A save must need a POST; a link, a prefetch, or a crawler must not be able to write."""
    await web_login(browser, "owner@example.com")
    page = await browser.get("/admin/company?display_name=Injected&expected_revision=0")
    assert page.status_code == 200
    assert "Injected" not in page.text
    assert 'action="/admin/company" method="post"' in page.text
    assert await stored() is None


# --- the stylesheet the page depends on -------------------------------------------------- #


def test_portal_stylesheet_defines_every_custom_property_it_uses():
    """A `var(--name)` with no definition and no fallback is invalid at computed-value time:
    the whole declaration is dropped silently, so the element renders with the initial value
    (a transparent background, an inherited colour) and nothing anywhere reports it."""
    source = (ASSET_ROOT / "static" / "admin" / "portal.css").read_text(encoding="utf-8")
    defined = set(re.findall(r"(--[a-z0-9-]+)\s*:", source))
    used_without_fallback = {
        name for name in re.findall(r"var\(\s*(--[a-z0-9-]+)\s*\)", source)
    }
    assert used_without_fallback - defined == set(), sorted(used_without_fallback - defined)


# --- AI-4124: every refusal names its field in the form's own words ----------------------- #


@pytest.mark.parametrize(
    ("over", "label"),
    [
        ({"display_name": "x" * 201}, "company name"),
        ({"display_name": "Acme\x00"}, "Company name"),
        ({"privacy_policy_url": "https://"}, "privacy policy URL"),
        ({"privacy_policy_url": "https://example.com/" + "a" * 2048}, "privacy policy URL"),
        ({"privacy_policy_url": "https://exa mple.com"}, "privacy policy URL"),
        ({"privacy_policy_url": "https://example.com/​"}, "Privacy policy URL"),
        ({"support_email": "a@b.c; d@e.f"}, "support email"),
        ({"support_email": "x" * 310 + "@example.com"}, "support email"),
        ({"support_email": "help⁠@example.com"}, "Support email"),
        ({"default_timezone": "UTC​"}, "Default time zone"),
        ({"default_timezone": ""}, "time zone"),
    ],
)
async def test_each_core_refusal_maps_to_a_field_message(browser, over, label):
    """`_company_error` maps core's key-named messages by their first word. A core message the
    table does not know would fall back to the generic "Check the form and try again." and
    the admin would not learn which field to fix."""
    await web_login(browser, "owner@example.com")
    page = await browser.get("/admin/company")
    r = await post(browser, form(page, 0, **over))
    assert r.status_code == 422, (over, r.status_code)
    alert = re.search(r'role="alert">([^<]*)</p>', r.text)
    assert alert is not None, over
    message = alert.group(1)
    assert label in message, (over, message)
    assert "_" not in message and "Check the form and try again." not in message, message
