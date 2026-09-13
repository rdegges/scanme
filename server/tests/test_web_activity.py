"""The portal Activity page and the Events landing (spec AUDIT-1, §4; PR 13): newest first with
cursor paging, names and counts only, admin-only, and `/admin/` is the events list."""

import html

from tests.helpers import auth, create_event, otp_login
from tests.test_web_auth import ORIGIN, csrf, web_login
from tests.test_web_auth import browser as browser  # noqa: PLC0414 — reused fixture


async def _post(browser, path, page, **data):
    return await browser.post(
        path, headers={"Origin": ORIGIN}, data={"csrf_token": csrf(page), **data}
    )


async def test_the_landing_page_is_the_events_list_with_sign_out_everywhere(browser, client):
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    me = (await client.get("/v1/me", headers=auth(tok))).json()
    shown = me["full_name"] or me["email"]
    await create_event(client, tok, name="Landing Expo")
    await web_login(browser, "owner@example.com")
    home = await browser.get("/admin/")
    assert home.status_code == 200
    assert "<h1>Events</h1>" in home.text and "Landing Expo" in home.text
    assert '<a href="/admin/events" aria-current="page">Events</a>' in home.text
    assert "Home</a>" not in home.text
    # Every signed-in page carries the sign-out form, with a token bound to this session.
    for path in (
        "/admin/",
        "/admin/events",
        "/admin/company",
        "/admin/team",
        "/admin/storage",
        "/admin/activity",
    ):
        page = await browser.get(path)
        assert page.status_code == 200, path
        assert 'name="csrf_token" value="' in page.text and "Sign out" in page.text, path
        assert shown in page.text and "Owner</span>" in page.text, path
    page = await browser.get("/admin/team")
    r = await _post(browser, "/admin/auth/logout", page)
    assert r.status_code == 303
    assert (await browser.get("/admin/")).status_code == 303


async def test_activity_lists_actions_with_names_and_counts_only(browser, client):
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    o = auth(tok)
    me = (await client.get("/v1/me", headers=o)).json()
    ev = (await create_event(client, tok, name="Acme <Expo>"))["id"]
    await web_login(browser, "owner@example.com")
    page = await browser.get("/admin/company")
    r = await _post(
        browser,
        "/admin/company",
        page,
        expected_revision="0",
        display_name="Acme Events Secret",
        privacy_policy_url="",
        support_email="",
        default_timezone="UTC",
    )
    assert r.status_code == 303, r.text
    r = await client.patch(f"/v1/events/{ev}", json={"location": "Hall 7 Secret"}, headers=o)
    assert r.status_code == 200
    listed = await browser.get("/admin/activity")
    assert listed.status_code == 200, listed.text
    body = listed.text
    table = body.split("<table")[1]
    assert "Company details saved" in table and "display_name" in table
    assert "Event updated" in table and "location" in table
    assert "Event created" in table
    assert (me["full_name"] or me["email"]) in table  # the actor, by display name
    # Values never appear; the event name is escaped where the record links to it.
    assert "Acme Events Secret" not in table and "Hall 7 Secret" not in table
    assert html.escape("Acme <Expo>") in table and "<Expo>" not in table
    assert f'href="/admin/events/{ev}"' in table
    # Newest first.
    assert (
        table.index("Event updated")
        < table.index("Company details saved")
        < table.index("Event created")
    )


async def test_activity_pages_with_a_cursor_and_bounds_the_page_size(browser, client):
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    for i in range(5):
        await create_event(client, tok, name=f"Event {i}")
    await web_login(browser, "owner@example.com")
    first = await browser.get("/admin/activity?limit=2")
    assert first.status_code == 200 and first.text.count("Event created") == 2
    assert 'rel="next"' in first.text
    nxt = html.unescape(first.text.split('rel="next"')[0].rsplit('href="', 1)[1].split('"')[0])
    second = await browser.get(nxt)
    assert second.status_code == 200 and second.text.count("Event created") == 2
    assert first.text.split("<table")[1] != second.text.split("<table")[1]
    assert (await browser.get("/admin/activity?cursor=%%%")).status_code == 422
    assert (await browser.get("/admin/activity?limit=abc")).status_code == 422
    assert (await browser.get("/admin/activity?limit=100000")).status_code == 200
    seen = []
    url = "/admin/activity?limit=2"
    while url:
        r = await browser.get(url)
        seen += r.text.split("<table")[1].count("Event created") * ["x"]
        if 'rel="next"' in r.text:
            url = html.unescape(r.text.split('rel="next"')[0].rsplit('href="', 1)[1].split('"')[0])
        else:
            url = None
    assert len(seen) == 5


async def test_activity_needs_a_management_session(browser, client):
    r = await browser.get("/admin/activity")
    assert r.status_code == 303 and r.headers["location"] == "/admin/auth/sign-in"
    await otp_login(client, "owner@example.com")
    await otp_login(client, "member@example.com")
    assert (await web_login(browser, "member@example.com")).status_code == 403
    assert (await browser.get("/admin/activity")).status_code == 303
    await web_login(browser, "owner@example.com")
    page = await browser.get("/admin/activity")
    assert page.status_code == 200 and "No administration activity recorded yet" in page.text


async def test_activity_links_only_to_records_that_still_exist(browser, client):
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    o = auth(tok)
    ev = (await create_event(client, tok))["id"]
    key = "00000000-0000-4000-8000-0000000000ee"
    lead = (
        await client.post(
            f"/v1/events/{ev}/leads",
            json={
                "client_uuid": key,
                "captured_at": "2026-05-04T10:00:00-07:00",
                "source_type": "manual",
                "email": "ada@example.com",
            },
            headers={**o, "Idempotency-Key": key},
        )
    ).json()
    assert (
        await client.patch(f"/v1/leads/{lead['id']}", json={"notes": "n"}, headers=o)
    ).status_code == 200
    await web_login(browser, "owner@example.com")
    listed = await browser.get("/admin/activity")
    assert f'href="/admin/leads/{lead["id"]}"' in listed.text  # the lead exists: linked
    assert (await client.delete(f"/v1/leads/{lead['id']}", headers=o)).status_code == 204
    listed = await browser.get("/admin/activity")
    assert "Lead deleted" in listed.text and "Lead corrected" in listed.text
    assert f'href="/admin/leads/{lead["id"]}"' not in listed.text  # gone: plain text


async def test_activity_names_teammates_and_questions_and_links_to_their_pages(browser, client):
    """AUDIT-1: the record an action touched is shown by name while it exists — a teammate on
    the Team page, a question on its event's Questions page — never by a bare type."""
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    o = auth(tok)
    ev = (await create_event(client, tok, name="Named Expo"))["id"]
    field = (
        await client.post(
            f"/v1/events/{ev}/custom-fields",
            json={"key": "budget", "label": "Budget (USD)", "field_type": "number"},
            headers=o,
        )
    ).json()
    assert (
        await client.delete(f"/v1/events/{ev}/custom-fields/{field['id']}", headers=o)
    ).status_code == 204
    teammate = (
        await client.post(
            "/v1/users",
            json={"email": "grace@example.com", "full_name": "Grace Hopper", "role": "admin"},
            headers=o,
        )
    ).json()
    r = await client.patch(
        f"/v1/users/{teammate['id']}", json={"full_name": "Grace B. Hopper"}, headers=o
    )
    assert r.status_code == 200, r.text
    await web_login(browser, "owner@example.com")
    table = (await browser.get("/admin/activity")).text.split("<table")[1]
    assert "Question retired" in table and "Budget (USD) (Named Expo)" in table
    assert f'href="/admin/events/{ev}/questions"' in table
    assert "Teammate renamed" in table and "Grace B. Hopper" in table
    assert 'href="/admin/team"' in table
    assert "User</td>" not in table and "Custom field</td>" not in table
