"""The portal Company page (spec COMP-1/COMP-2, PR 4): read, save, validation, and the
same revision conflict the API gives, rendered as a page that keeps the admin's entries."""

from sqlalchemy import select

from app.config import settings
from app.database import SessionLocal
from app.models import AdminActivity
from tests.helpers import auth, otp_login
from tests.test_web_auth import ORIGIN, csrf, web_login
from tests.test_web_auth import browser as browser  # noqa: PLC0414 — reused fixture

FORM = {
    "display_name": "Acme Events",
    "privacy_policy_url": "https://acme.example.com/privacy",
    "support_email": "help@acme.example.com",
    "default_timezone": "Europe/Berlin",
    "default_leaderboard_enabled": "on",
}


async def _save(browser, page, expected_revision, **over):
    data = {"csrf_token": csrf(page), "expected_revision": str(expected_revision), **FORM, **over}
    return await browser.post("/admin/company", headers={"Origin": ORIGIN}, data=data)


async def test_company_page_round_trip_and_activity(browser, client):
    await web_login(browser, "owner@example.com")
    page = await browser.get("/admin/company")
    assert page.status_code == 200
    assert settings.organization_name in page.text
    assert 'name="expected_revision" value="0"' in page.text
    # The name and privacy URL are marked public before saving — and nothing else is.
    assert page.text.count('<span class="public-tag">Public</span>') == 2
    assert '<a href="/admin/company" aria-current="page">Company</a>' in page.text

    r = await _save(browser, page, 0)
    assert r.status_code == 303 and r.headers["location"] == "/admin/company?saved=1"
    page = await browser.get("/admin/company?saved=1")
    assert "Company details saved." in page.text
    assert 'value="Acme Events"' in page.text and 'value="Europe/Berlin"' in page.text
    assert 'name="expected_revision" value="1"' in page.text
    # Every reader now agrees, including the native API and the sign-in page.
    assert (await client.get("/v1/auth/config")).json()["org_name"] == "Acme Events"
    owner = auth((await otp_login(client, "owner@example.com"))["access_token"])
    assert (await client.get("/v1/company", headers=owner)).json()[
        "support_email"
    ] == "help@acme.example.com"
    assert "Acme Events" in (await browser.get("/admin/auth/sign-in")).text
    async with SessionLocal() as db:
        row = (
            await db.execute(select(AdminActivity).where(AdminActivity.action == "company.updated"))
        ).scalar_one()
    assert row.target_type == "company" and "acme" not in str(row.changed_fields).lower()
    assert row.changed_fields == [
        "default_timezone",
        "display_name",
        "privacy_policy_url",
        "support_email",
    ]

    # Unchecking the box clears the default; clearing the URL stores no link.
    page = await browser.get("/admin/company")
    data = {"csrf_token": csrf(page), "expected_revision": "1", **FORM, "privacy_policy_url": ""}
    data.pop("default_leaderboard_enabled")  # an unchecked box is simply absent from the form
    r = await browser.post("/admin/company", headers={"Origin": ORIGIN}, data=data)
    assert r.status_code == 303
    body = (await client.get("/v1/company", headers=owner)).json()
    assert body["privacy_policy_url"] is None and body["default_leaderboard_enabled"] is False
    assert body["revision"] == 2


async def test_conflict_keeps_the_admins_entries_and_shows_the_current_values(browser, client):
    await web_login(browser, "owner@example.com")
    page = await browser.get("/admin/company")
    # A colleague saves through the API while this form is open.
    owner = auth((await otp_login(client, "owner@example.com"))["access_token"])
    r = await client.patch(
        "/v1/company", json={"expected_revision": 0, "display_name": "Colleague Co"}, headers=owner
    )
    assert r.status_code == 200
    r = await _save(browser, page, 0, display_name="My Entry Co")
    assert r.status_code == 409
    assert "Someone else saved first." in r.text
    assert "Colleague Co" in r.text  # the current value, for comparison
    assert 'value="My Entry Co"' in r.text  # the admin's entry, preserved in the form
    assert 'name="expected_revision" value="1"' in r.text  # saving again replaces theirs
    assert r.headers["cache-control"] == "no-store"
    body = (await client.get("/v1/company", headers=owner)).json()
    assert body["display_name"] == "Colleague Co" and body["revision"] == 1


async def test_invalid_entries_are_shown_not_saved(browser, client):
    await web_login(browser, "owner@example.com")
    page = await browser.get("/admin/company")
    r = await _save(browser, page, 0, privacy_policy_url="http://plain.example.com")
    assert r.status_code == 422
    assert "starts with https://" in r.text and 'value="http://plain.example.com"' in r.text
    r = await _save(browser, page, 0, display_name="   ")
    assert r.status_code == 422 and "1 to 200 characters" in r.text
    r = await _save(browser, page, 0, default_timezone="Mars/Olympus")
    assert r.status_code == 422 and "time zone" in r.text
    r = await _save(browser, page, "not-a-number")
    assert r.status_code == 400
    owner = auth((await otp_login(client, "owner@example.com"))["access_token"])
    assert (await client.get("/v1/company", headers=owner)).json()["revision"] == 0


async def test_company_page_needs_a_management_session_and_a_real_form(browser, client):
    # A bookmarked page with no session goes to sign-in, like the home page.
    r = await browser.get("/admin/company")
    assert r.status_code == 303 and r.headers["location"] == "/admin/auth/sign-in"
    # An anonymous POST has no CSRF context, so it fails closed on that check first.
    assert (await browser.post("/admin/company", data=FORM)).status_code == 403
    # The first account to authenticate is the owner; a later member authenticates but gets
    # no management session, and the refused attempt clears the browser's cookie.
    await web_login(browser, "owner@example.com")
    member = await otp_login(client, "member@example.com")
    assert member["access_token"]
    assert (await web_login(browser, "member@example.com")).status_code == 403
    assert (await browser.get("/admin/company")).status_code == 303
    await web_login(browser, "owner@example.com")
    page = await browser.get("/admin/company")
    # Missing Origin and a wrong CSRF token both fail closed, and nothing is saved.
    r = await browser.post(
        "/admin/company", data={"csrf_token": csrf(page), "expected_revision": "0", **FORM}
    )
    assert r.status_code == 403
    r = await browser.post(
        "/admin/company",
        headers={"Origin": ORIGIN},
        data={"csrf_token": "nope", "expected_revision": "0", **FORM},
    )
    assert r.status_code == 403
    owner = auth((await otp_login(client, "owner@example.com"))["access_token"])
    assert (await client.get("/v1/company", headers=owner)).json()["revision"] == 0


async def test_a_stale_and_invalid_form_still_meets_the_conflict_when_corrected(browser, client):
    """A colleague saves while the admin's form is open; the admin's first submit is rejected
    for a typo. The 422 page must keep the admin's original revision, so the corrected resubmit
    shows the conflict instead of quietly replacing the colleague's values."""
    await web_login(browser, "owner@example.com")
    page = await browser.get("/admin/company")
    owner = auth((await otp_login(client, "owner@example.com"))["access_token"])
    r = await client.patch(
        "/v1/company",
        json={
            "expected_revision": 0,
            "display_name": "Colleague Co",
            "default_leaderboard_enabled": False,
        },
        headers=owner,
    )
    assert r.status_code == 200
    # Stale (revision 0) and mistyped: staleness wins, the conflict shows at once.
    r = await _save(browser, page, 0, display_name="My Entry Co", privacy_policy_url="http://x")
    assert r.status_code == 409 and "Someone else saved first." in r.text
    # Even a 422 (a fresh form, mistyped) keeps the submitted revision in the hidden field.
    page = await browser.get("/admin/company")
    r = await _save(browser, page, 1, privacy_policy_url="http://x")
    assert r.status_code == 422 and 'name="expected_revision" value="1"' in r.text
    body = (await client.get("/v1/company", headers=owner)).json()
    assert body["display_name"] == "Colleague Co" and body["default_leaderboard_enabled"] is False
    assert body["revision"] == 1


async def test_a_refused_field_is_named_in_plain_words(browser):
    """AI-4124: the form showed core's API wording, such as "privacy_policy_url must be an
    https URL of at most 2048 characters"."""
    await web_login(browser, "owner@example.com")
    page = await browser.get("/admin/company")
    for over, message in (
        (
            {"privacy_policy_url": "http://example.com"},
            "Enter a privacy policy URL that starts with https://, or leave it empty.",
        ),
        ({"support_email": "nobody"}, "Enter a valid support email address, or leave it empty."),
        ({"default_timezone": "Mars/Olympus"}, "Choose a default time zone from the list"),
        ({"display_name": "Acme\u200b"}, "Remove the hidden or control characters from Company"),
    ):
        r = await _save(browser, page, 0, **over)
        assert r.status_code == 422, over
        assert message in r.text, (over, message)
        assert "_" not in r.text.split('role="alert">', 1)[1].split("</p>", 1)[0], over


async def test_saved_flash_names_its_revision_and_ignores_forged_links(browser, client):
    await web_login(browser, "owner@example.com")
    assert "Company details saved." not in (await browser.get("/admin/company?saved=1")).text
    page = await browser.get("/admin/company")
    r = await _save(browser, page, 0)
    assert r.headers["location"] == "/admin/company?saved=1"
    assert "Company details saved." in (await browser.get("/admin/company?saved=1")).text
    assert "Company details saved." not in (await browser.get("/admin/company?saved=7")).text


async def test_unsaved_changes_script_is_served_and_cacheable(browser):
    r = await browser.get("/admin/static/forms.js")
    assert r.status_code == 200 and "beforeunload" in r.text
    assert r.headers["cache-control"] == "public, max-age=3600"


async def test_re_rendered_forms_arm_the_unsaved_changes_warning(browser, client):
    await web_login(browser, "owner@example.com")
    page = await browser.get("/admin/company")
    assert 'data-warn-unsaved=""' in page.text  # a fresh form has nothing to lose yet
    r = await _save(browser, page, 0, privacy_policy_url="http://x")
    assert r.status_code == 422 and 'data-warn-unsaved="dirty"' in r.text
    owner = auth((await otp_login(client, "owner@example.com"))["access_token"])
    assert (
        await client.patch(
            "/v1/company", json={"expected_revision": 0, "display_name": "Other"}, headers=owner
        )
    ).status_code == 200
    r = await _save(browser, page, 0, display_name="Mine")
    assert r.status_code == 409 and 'data-warn-unsaved="dirty"' in r.text
