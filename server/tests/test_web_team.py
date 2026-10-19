"""The portal Team page (spec USER-1/USER-2, PR 5): add a teammate, rename, change role,
remove and restore access with a confirmation that names the person, transfer ownership."""

import html

from sqlalchemy import func, select

from app.config import settings
from app.database import SessionLocal
from app.models import User
from tests.helpers import auth, otp_login
from tests.test_web_auth import ORIGIN, csrf, web_login
from tests.test_web_auth import browser as browser  # noqa: PLC0414 — reused fixture


async def _post(browser, path, page, **data):
    return await browser.post(
        path, headers={"Origin": ORIGIN}, data={"csrf_token": csrf(page), **data}
    )


async def _id_of(email: str) -> str:
    async with SessionLocal() as db:
        return str((await db.execute(select(User.id).where(User.email == email))).scalar_one())


async def test_the_sign_in_policy_reads_plainly_without_a_domain_list(browser, monkeypatch):
    """AI-4124: "Any email address can sign in and becomes a member automatically (no domain
    restriction is configured)" and "does not send an invitation" read as alarms. Same
    behavior, plain words, and what an admin can do about it."""
    monkeypatch.setattr(settings, "allowed_email_domains", "")
    await web_login(browser, "owner@example.com")
    page = await browser.get("/admin/team")
    text = html.unescape(page.text)
    assert "Anyone with an email address can sign in." in text
    assert "ask the person who runs this server to set your email domains" in text
    assert "scanme does not email them, so tell them yourself." in text
    assert "at any time" not in text  # the owner's row and your own have no controls
    for alarm in ("no domain restriction", "becomes a member automatically", "invite-only"):
        assert alarm not in text, alarm


async def test_team_page_lists_policy_and_adds_a_teammate(browser, client, monkeypatch):
    monkeypatch.setattr(settings, "allowed_email_domains", "example.com")
    await web_login(browser, "owner@example.com")
    page = await browser.get("/admin/team")
    assert page.status_code == 200
    assert "example.com can sign in" in page.text and "email code" in page.text
    assert "scanme does not email them, so tell them yourself." in page.text
    assert 'aria-current="page"' in page.text and ">You<" in page.text
    r = await _post(
        browser,
        "/admin/team",
        page,
        email="Grace@example.com",
        full_name="Grace Hopper",
        role="admin",
    )
    assert r.status_code == 303 and r.headers["location"] == "/admin/team?saved=added"
    page = await browser.get("/admin/team?saved=added")
    assert "Teammate added." in page.text
    assert "Grace Hopper" in page.text and "grace@example.com" in page.text
    # Duplicates and bad addresses come back as page errors with the entries kept.
    r = await _post(
        browser, "/admin/team", page, email="grace@example.com", full_name="", role="member"
    )
    assert (
        r.status_code == 409
        and "already exists" in r.text
        and 'value="grace@example.com"' in r.text
    )
    r = await _post(browser, "/admin/team", page, email="nope", full_name="", role="member")
    assert r.status_code == 422 and "valid email" in r.text
    r = await _post(
        browser, "/admin/team", page, email="x@elsewhere.com", full_name="", role="member"
    )
    assert r.status_code == 403 and "domain" in r.text
    listed = (
        await client.get(
            "/v1/users",
            headers=auth((await otp_login(client, "owner@example.com"))["access_token"]),
        )
    ).json()
    assert [u["email"] for u in listed] == ["owner@example.com", "grace@example.com"]


async def test_rename_role_remove_restore_and_transfer(browser, client):
    await web_login(browser, "owner@example.com")
    rep = await otp_login(client, "rep@example.com")
    rep_id = (await client.get("/v1/me", headers=auth(rep["access_token"]))).json()["id"]
    page = await browser.get("/admin/team")
    assert f'action="/admin/team/{rep_id}"' in page.text
    r = await _post(browser, f"/admin/team/{rep_id}", page, action="rename", full_name="Rep Person")
    assert r.status_code == 303
    assert r.headers["location"] == "/admin/team?saved=rename"
    assert "Name changed." in (await browser.get(r.headers["location"])).text
    r = await _post(browser, f"/admin/team/{rep_id}", page, action="role", role="admin")
    assert r.status_code == 303
    # AI-4124: the confirmation names the change instead of a bare "Saved.".
    assert "Role changed." in (await browser.get(r.headers["location"])).text
    listed = {
        u["email"]: u
        for u in (await client.get("/v1/users", headers=auth(rep["access_token"]))).json()
    }
    assert (
        listed["rep@example.com"]["full_name"] == "Rep Person"
        and listed["rep@example.com"]["role"] == "admin"
    )

    # Remove access: the first POST is a confirmation naming the teammate; nothing changes yet.
    r = await _post(browser, f"/admin/team/{rep_id}", page, action="remove")
    assert r.status_code == 200 and "Remove access?" in r.text and "Rep Person" in r.text
    assert "rep@example.com" in r.text and "signed out everywhere" in r.text
    assert (await client.get("/v1/me", headers=auth(rep["access_token"]))).status_code == 200
    r = await _post(browser, f"/admin/team/{rep_id}", r, action="remove", confirm="1")
    assert r.status_code == 303
    assert "Access removed." in (await browser.get(r.headers["location"])).text
    assert (await client.get("/v1/me", headers=auth(rep["access_token"]))).json()[
        "detail"
    ] == "account_disabled"
    page = await browser.get("/admin/team")
    assert "Removed" in page.text and "Restore access" in page.text
    r = await _post(browser, f"/admin/team/{rep_id}", page, action="restore")
    assert r.status_code == 303
    # Restored, but the old token stays dead: the person signs in again.
    assert (await client.get("/v1/me", headers=auth(rep["access_token"]))).status_code == 401
    rep = await otp_login(client, "rep@example.com")
    assert (await client.get("/v1/me", headers=auth(rep["access_token"]))).json()["role"] == "admin"

    # Transfer ownership: confirm first, then the roles swap.
    page = await browser.get("/admin/team")
    r = await _post(browser, f"/admin/team/{rep_id}", page, action="transfer")
    assert (
        r.status_code == 200 and "Transfer ownership?" in r.text and "exactly one owner" in r.text
    )
    r = await _post(browser, f"/admin/team/{rep_id}", r, action="transfer", confirm="1")
    assert r.status_code == 303
    listed = {
        u["email"]: u
        for u in (await client.get("/v1/users", headers=auth(rep["access_token"]))).json()
    }
    assert (
        listed["rep@example.com"]["role"] == "owner"
        and listed["owner@example.com"]["role"] == "admin"
    )
    # The former owner still has a management session (admin), but no transfer button now.
    page = await browser.get("/admin/team")
    assert page.status_code == 200 and 'value="transfer"' not in page.text


async def test_admins_cannot_touch_the_owner_and_members_get_no_page(browser, client):
    await web_login(browser, "owner@example.com")
    owner = auth((await otp_login(client, "owner@example.com"))["access_token"])
    owner_id = (await client.get("/v1/me", headers=owner)).json()["id"]
    admin = await otp_login(client, "admin@example.com")
    admin_id = (await client.get("/v1/me", headers=auth(admin["access_token"]))).json()["id"]
    assert (
        await client.patch(f"/v1/users/{admin_id}", json={"role": "admin"}, headers=owner)
    ).status_code == 200
    await web_login(browser, "admin@example.com")
    page = await browser.get("/admin/team")
    assert page.status_code == 200
    assert f'action="/admin/team/{owner_id}"' not in page.text  # no forms against the owner
    assert "not managed here" in page.text
    r = await _post(browser, f"/admin/team/{owner_id}", page, action="remove", confirm="1")
    assert r.status_code == 403
    r = await _post(browser, f"/admin/team/{owner_id}", page, action="rename", full_name="Boss")
    assert r.status_code == 403
    r = await _post(browser, f"/admin/team/{admin_id}", page, action="role", role="member")
    assert r.status_code == 400  # not yourself
    r = await _post(browser, f"/admin/team/{admin_id}", page, action="bogus")
    assert r.status_code == 422
    # A member never reaches the page.
    await otp_login(client, "member@example.com")
    assert (await web_login(browser, "member@example.com")).status_code == 403
    r = await browser.get("/admin/team")  # no session: sign in, like every other page
    assert r.status_code == 303 and r.headers["location"] == "/admin/auth/sign-in"


async def test_web_pre_creation_stores_the_same_normalized_email_as_sign_in(browser, client):
    import unicodedata

    await web_login(browser, "owner@example.com")
    page = await browser.get("/admin/team")
    raw = unicodedata.normalize("NFD", "josé@example.com")  # decomposed, as a form may submit it
    r = await _post(browser, "/admin/team", page, email=raw, full_name="José", role="member")
    assert r.status_code == 303, r.text
    async with SessionLocal() as db:
        emails = [e for (e,) in (await db.execute(select(User.email))).all()]
    stored = [e for e in emails if "jos" in e]
    assert len(stored) == 1
    # The person's own sign-in normalizes the same way and links to the pre-created row.
    tokens = await otp_login(client, stored[0])  # the address as the server normalized it
    me = (await client.get("/v1/me", headers=auth(tokens["access_token"]))).json()
    assert me["full_name"] == "José" and me["email"] == stored[0]
    async with SessionLocal() as db:
        assert (await db.execute(select(func.count()).select_from(User))).scalar_one() == 2
