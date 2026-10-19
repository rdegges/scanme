"""Edges of the enabled portal shell and the Activity page (spec §4, AUDIT-1, §13.19; PR 13).

Companion to test_web_activity.py: that file proves the happy paths (the events landing, a
masthead on six flat pages, one cursor hop). This one pins what those leave open — the CSRF
token's *value* on every page including the nested ones, sign-out from each of them, the
`/admin/` boundaries (expired, revoked, demoted, portal off), and the Activity page's paging
bounds, escaping, target links, and refusal to render anything an attendee typed.
"""

import base64
import html
import re
import uuid
from datetime import timedelta

import pytest
from markupsafe import escape
from sqlalchemy import select, update

from app.config import settings
from app.core import security
from app.core import web_sessions as sessions
from app.database import SessionLocal
from app.models import AdminActivity, Lead, User, WebSession
from tests.helpers import auth, create_event, otp_login
from tests.test_web_auth import ORIGIN, csrf, web_login
from tests.test_web_auth import browser as browser  # noqa: PLC0414 — reused fixture

LEAD_EMAIL = "grace.hopper@example.com"
LEAD_NOTES = "PRIVATE budget conversation about the Mark I"
ANSWER = "PRIVATE-answer-text"
DOMAIN = "portal.example.com"
ENDED = "/admin/auth/sign-in?ended=1"

FLAT_PAGES = (
    "/admin/",
    "/admin/events",
    "/admin/events/new",
    "/admin/company",
    "/admin/team",
    "/admin/storage",
    "/admin/activity",
)
NESTED_PAGES = (
    "/admin/events/{event}",
    "/admin/events/{event}/settings",
    "/admin/events/{event}/duplicate",
    "/admin/events/{event}/questions",
    "/admin/events/{event}/leads",
    "/admin/events/{event}/export",
    "/admin/events/{event}/cleanup",
    "/admin/leads/{lead}",
)

HIDDEN = re.compile(r'name="csrf_token" value="([^"]*)"')


def hidden_tokens(text: str) -> list[str]:
    return HIDDEN.findall(text)


def masthead(text: str) -> str:
    return text.split('<header class="masthead"', 1)[1].split("</header>", 1)[0]


def body_rows(text: str) -> list[str]:
    """The Activity table's data rows, one string each (the head row has no data cells)."""
    assert "<table" in text, text
    inner = text.split("<table", 1)[1].split("</table>", 1)[0]
    return [r for r in inner.split("<tr") if 'data-label="When"' in r]


def details(row: str) -> str:
    return row.split('data-label="Details">', 1)[1].split("</td>", 1)[0]


def all_pages(event: str, lead: str) -> list[str]:
    return list(FLAT_PAGES) + [p.format(event=event, lead=lead) for p in NESTED_PAGES]


def session_cookie(browser) -> str:
    return browser.cookies[sessions.SESSION_COOKIE]


async def _ingest(client, token, event_id, **over):
    body = {
        "client_uuid": str(uuid.uuid4()),
        "captured_at": "2026-05-04T10:15:00-07:00",
        "source_type": "manual",
        "email": LEAD_EMAIL,
        "first_name": "Grace",
        "last_name": "Hopper",
        "company": "US Navy",
        "notes": LEAD_NOTES,
        **over,
    }
    r = await client.post(
        f"/v1/events/{event_id}/leads",
        json=body,
        headers={**auth(token), "Idempotency-Key": body["client_uuid"]},
    )
    assert r.status_code == 201, r.text
    return r.json()


async def _portal(browser, client, *, event_name="Landing Expo"):
    """An owner signed in on both surfaces, with one event and one lead to open."""
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    event = (await create_event(client, tok, name=event_name))["id"]
    lead = (await _ingest(client, tok, event))["id"]
    await web_login(browser, "owner@example.com")
    return tok, event, lead


async def _seed(count: int, *, actor=None, stamp=None, action="event.updated") -> list[str]:
    """Rows straight into the table — the page's contract is over `admin_activity`, not over
    whichever mutation wrote it. Each row carries a unique field name so it is identifiable
    in the rendered Details column. Returns those names, newest first."""
    async with SessionLocal.begin() as db:
        for i in range(count):
            db.add(
                AdminActivity(
                    occurred_at=stamp or security.now(),
                    actor_id=actor,
                    action=action,
                    target_type="event",
                    target_id=uuid.uuid4(),
                    changed_fields=[f"seeded_{i:03d}"],
                    outcome="succeeded",
                    counts={},
                )
            )
    async with SessionLocal() as db:
        rows = (
            (
                await db.execute(
                    select(AdminActivity.changed_fields).order_by(
                        AdminActivity.occurred_at.desc(), AdminActivity.id.desc()
                    )
                )
            )
            .scalars()
            .all()
        )
    return [r[0] for r in rows if r and r[0].startswith("seeded_")]


def next_link(text: str) -> str | None:
    if 'rel="next"' not in text:
        return None
    return html.unescape(text.split('rel="next"')[0].rsplit('href="', 1)[1].split('"')[0])


# --- the CSRF token the masthead carries ---------------------------------------------------- #


async def test_every_page_carries_the_one_token_bound_to_this_session(browser, client):
    """`page()` now derives the token from the session cookie. Every page — flat, nested, and
    the ones that still pass their own token — must show exactly that value, or a form works
    on one page and 403s on the next."""
    _, event, lead = await _portal(browser, client)
    expected = sessions.csrf_token(session_cookie(browser))
    for path in all_pages(event, lead):
        response = await browser.get(path)
        assert response.status_code == 200, (path, response.status_code)
        tokens = hidden_tokens(response.text)
        assert tokens, f"{path} rendered no csrf_token"
        assert set(tokens) == {expected}, (path, set(tokens))
        assert 'action="/admin/auth/logout"' in masthead(response.text), path


async def test_the_masthead_token_is_the_value_a_form_is_actually_checked_against(
    browser, client
):
    """The token read off a page with no form of its own must still authorize a write."""
    await _portal(browser, client)
    token = csrf(await browser.get("/admin/activity"))
    saved = await browser.post(
        "/admin/company",
        headers={"Origin": ORIGIN},
        data={
            "csrf_token": token,
            "expected_revision": "0",
            "display_name": "Acme Events",
            "privacy_policy_url": "",
            "support_email": "",
            "default_timezone": "UTC",
        },
    )
    assert saved.status_code == 303, saved.text


async def test_a_signed_out_request_never_renders_a_session_token_or_the_sign_out_form(
    browser, client
):
    await otp_login(client, "owner@example.com")
    await web_login(browser, "owner@example.com")
    leaked = sessions.csrf_token(session_cookie(browser))
    out = await browser.post(
        "/admin/auth/logout",
        headers={"Origin": ORIGIN},
        data={"csrf_token": csrf(await browser.get("/admin/"))},
    )
    assert out.status_code == 303
    assert sessions.SESSION_COOKIE not in browser.cookies
    for path in ("/admin/auth/sign-in", "/admin/", "/admin/activity", "/admin/company"):
        response = await browser.get(path, follow_redirects=True)
        assert leaked not in response.text, path
        assert 'action="/admin/auth/logout"' not in response.text, path
        assert "portal-nav" not in response.text, path


async def test_a_forged_session_cookie_gets_no_page_and_no_usable_token(browser, client):
    """A token derived from a cookie the server never issued must not open any door."""
    await otp_login(client, "owner@example.com")
    for path in ("/admin/", "/admin/activity", "/admin/company"):
        browser.cookies.set(sessions.SESSION_COOKIE, "not-a-session", domain=DOMAIN)
        response = await browser.get(path)
        assert response.status_code == 303, (path, response.status_code)
        assert response.headers["location"] == ENDED, path
        assert hidden_tokens(response.text) == [], path
    browser.cookies.set(sessions.SESSION_COOKIE, "not-a-session", domain=DOMAIN)
    denied = await browser.post(
        "/admin/auth/logout",
        headers={"Origin": ORIGIN},
        data={"csrf_token": sessions.csrf_token("not-a-session")},
    )
    assert denied.status_code == 401


# --- sign out, from every page -------------------------------------------------------------- #


async def test_sign_out_works_from_the_masthead_of_every_page(browser, client):
    _, event, lead = await _portal(browser, client)
    for path in all_pages(event, lead):
        page = await browser.get(path)
        assert page.status_code == 200, path
        out = await browser.post(
            "/admin/auth/logout", headers={"Origin": ORIGIN}, data={"csrf_token": csrf(page)}
        )
        assert out.status_code == 303, (path, out.status_code, out.text)
        assert out.headers["location"] == "/admin/auth/sign-in", path
        assert (await browser.get("/admin/")).status_code == 303, path
        await web_login(browser, "owner@example.com")


@pytest.mark.parametrize(
    ("headers", "which"),
    [
        ({}, "good"),  # no Origin header at all
        ({"Origin": "https://evil.example.com"}, "good"),
        ({"Origin": ORIGIN, "Sec-Fetch-Site": "cross-site"}, "good"),
        ({"Origin": ORIGIN}, "wrong"),
        ({"Origin": ORIGIN}, "missing"),
    ],
)
async def test_the_masthead_sign_out_refuses_a_cross_site_or_untokened_post(
    browser, client, headers, which
):
    await otp_login(client, "owner@example.com")
    await web_login(browser, "owner@example.com")
    page = await browser.get("/admin/activity")
    bodies = {
        "good": {"csrf_token": csrf(page)},
        "wrong": {"csrf_token": "x" * 64},
        "missing": {"unrelated": "1"},  # a real form body with no token at all
    }
    response = await browser.post("/admin/auth/logout", headers=headers, data=bodies[which])
    assert response.status_code == 403, response.text
    assert (await browser.get("/admin/")).status_code == 200  # still signed in


# --- the `/admin/` landing boundaries ------------------------------------------------------- #


async def test_the_landing_page_redirects_expires_revokes_and_denies(browser, client):
    """Four answers from one path: no cookie, expired, revoked, demoted."""
    await otp_login(client, "owner@example.com")
    anonymous = await browser.get("/admin/")
    assert anonymous.status_code == 303 and anonymous.headers["location"] == "/admin/auth/sign-in"

    await web_login(browser, "owner@example.com")
    assert (await browser.get("/admin/")).status_code == 200
    async with SessionLocal.begin() as db:
        await db.execute(
            update(WebSession).values(idle_expires_at=security.now() - timedelta(seconds=1))
        )
    expired = await browser.get("/admin/")
    assert expired.status_code == 303, expired.text
    assert expired.headers["location"] == ENDED
    assert sessions.SESSION_COOKIE not in browser.cookies  # the redirect clears the cookie

    await web_login(browser, "owner@example.com")
    async with SessionLocal.begin() as db:
        await db.execute(update(WebSession).values(revoked_at=security.now()))
    revoked = await browser.get("/admin/")
    assert revoked.status_code == 303 and revoked.headers["location"] == ENDED

    await web_login(browser, "owner@example.com")
    async with SessionLocal.begin() as db:
        await db.execute(update(User).values(role="member"))
    demoted = await browser.get("/admin/")
    assert demoted.status_code == 403
    assert "Contact your company owner" in demoted.text
    assert "<h1>Events</h1>" not in demoted.text
    assert hidden_tokens(demoted.text) == []  # no sign-out form on an access-denied page
    assert "portal-nav" not in demoted.text


async def test_a_signed_out_page_read_goes_to_sign_in_and_a_post_keeps_its_401(
    browser, client
):
    """AI-4124: an expired session opened any portal page as a dead end ("Unable to
    continue"). Every page read now goes to sign-in, which says the session ended; a form post
    keeps its 401 page, so nothing typed is silently dropped by a redirect."""
    _, event, lead = await _portal(browser, client)
    async with SessionLocal.begin() as db:
        await db.execute(
            update(WebSession).values(idle_expires_at=security.now() - timedelta(seconds=1))
        )
    secret = session_cookie(browser)
    pages = all_pages(event, lead) + [
        f"/admin/events/{event}/marketo",
        f"/admin/events/{event}/marketo/leads/{lead}",
        f"/admin/leads/{lead}/photo",
    ]
    for path in pages:
        browser.cookies.set(sessions.SESSION_COOKIE, secret, domain=DOMAIN, path="/admin")
        response = await browser.get(path)
        assert response.status_code == 303, (path, response.status_code)
        assert response.headers["location"] == ENDED, path
        assert sessions.SESSION_COOKIE not in browser.cookies, path
    sign_in = await browser.get(ENDED)
    assert sign_in.status_code == 200
    assert '<p class="status" role="status">Your session ended. Sign in again.</p>' in sign_in.text
    assert 'action="/admin/auth/email/start"' in sign_in.text
    # A plain visit to sign-in, and a browser with no cookie at all, get no note.
    assert "Your session ended" not in (await browser.get("/admin/auth/sign-in")).text
    fresh = await browser.get("/admin/events")
    assert fresh.status_code == 303 and fresh.headers["location"] == "/admin/auth/sign-in"

    browser.cookies.set(sessions.SESSION_COOKIE, secret, domain=DOMAIN, path="/admin")
    posted = await browser.post(
        f"/admin/events/{event}/settings",
        headers={"Origin": ORIGIN},
        data={"csrf_token": sessions.csrf_token(secret), "expected_revision": "1"},
    )
    assert posted.status_code == 401
    assert "Your session ended. Sign in again to continue." in posted.text


async def test_a_member_reaches_no_portal_page_and_no_activity(browser, client):
    """A denied sign-in leaves no cookie, so every page answers as it does for a stranger.
    `/admin/team` answers 401 where the rest redirect — a pre-existing inconsistency, pinned
    here so the next change to it is deliberate (spec §4: expiry requests sign-in again)."""
    await otp_login(client, "owner@example.com")
    await otp_login(client, "member@example.com")
    assert (await web_login(browser, "member@example.com")).status_code == 403
    assert sessions.SESSION_COOKIE not in browser.cookies
    expected = {
        "/admin/": 303,
        "/admin/activity": 303,
        "/admin/storage": 303,
        "/admin/events": 303,
        "/admin/company": 303,
        "/admin/team": 303,
    }
    for path, status in expected.items():
        response = await browser.get(path)
        assert response.status_code == status, (path, response.status_code)
        assert "portal-nav" not in response.text, path
        assert hidden_tokens(response.text) == [], path


async def test_the_disabled_portal_hides_the_landing_and_activity_pages(browser, monkeypatch):
    monkeypatch.setattr(settings, "admin_portal_enabled", False)
    for path in ("/admin/", "/admin/activity", "/admin/auth/sign-in", "/admin/static/portal.css"):
        response = await browser.get(path)
        assert response.status_code == 404, (path, response.status_code)
        assert "<h1>Events</h1>" not in response.text, path
        assert "portal-nav" not in response.text, path


# --- Activity: paging bounds ---------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("limit", "shown"),
    [("1", 1), ("0", 1), ("-5", 1), ("50", 50), ("100", 100), ("101", 100), ("100000", 100)],
)
async def test_the_page_size_is_clamped_between_one_and_one_hundred(browser, client, limit, shown):
    """`limit` is clamped, never trusted: the documented cap is 100 rows a page (spec §14)."""
    await otp_login(client, "owner@example.com")
    await web_login(browser, "owner@example.com")
    await _seed(101)
    page = await browser.get(f"/admin/activity?limit={limit}")
    assert page.status_code == 200, page.text
    assert len(body_rows(page.text)) == shown, limit


async def test_the_next_link_carries_the_clamped_limit_not_the_requested_one(browser, client):
    await otp_login(client, "owner@example.com")
    await web_login(browser, "owner@example.com")
    await _seed(101)
    page = await browser.get("/admin/activity?limit=100000")
    link = next_link(page.text)
    assert link is not None, page.text
    assert "limit=100000" not in link, link
    second = await browser.get(link)
    assert second.status_code == 200
    assert len(body_rows(second.text)) == 1


@pytest.mark.parametrize(
    "cursor",
    [
        "%%%",
        "nope",
        "PRIVATE|zzz",
        "x" * 4096,
        "../../etc/passwd",
        "<script>alert(1)</script>",
        # a well-formed encoding with a naive timestamp, which the decoder must refuse
        base64.urlsafe_b64encode(b"1970-01-01T00:00:00|" + str(uuid.uuid4()).encode())
        .decode()
        .rstrip("="),
        base64.urlsafe_b64encode(b"not-a-time|not-a-uuid").decode().rstrip("="),
        base64.urlsafe_b64encode(b"\xff\xfe\x00").decode().rstrip("="),
    ],
)
async def test_a_tampered_cursor_is_refused_without_echoing_it(browser, client, cursor):
    await otp_login(client, "owner@example.com")
    await web_login(browser, "owner@example.com")
    await _seed(3)
    response = await browser.get("/admin/activity", params={"cursor": cursor})
    assert response.status_code == 422, (cursor, response.status_code)
    assert cursor not in response.text
    assert html.escape(cursor) not in response.text
    assert "<table" not in response.text


async def test_a_well_formed_cursor_from_the_past_or_the_future_pages_honestly(browser, client):
    await otp_login(client, "owner@example.com")
    await web_login(browser, "owner@example.com")
    await _seed(3)
    old = (
        base64.urlsafe_b64encode(f"1970-01-01T00:00:00+00:00|{uuid.uuid4()}".encode())
        .decode()
        .rstrip("=")
    )
    empty = await browser.get(f"/admin/activity?cursor={old}")
    assert empty.status_code == 200
    assert "No administration activity recorded yet" in empty.text

    future = (
        base64.urlsafe_b64encode(f"2999-01-01T00:00:00+00:00|{uuid.uuid4()}".encode())
        .decode()
        .rstrip("=")
    )
    everything = await browser.get(f"/admin/activity?cursor={future}")
    assert everything.status_code == 200
    assert len(body_rows(everything.text)) == 3


async def test_rows_sharing_one_timestamp_stay_newest_first_and_page_without_repeats(
    browser, client
):
    await otp_login(client, "owner@example.com")
    await web_login(browser, "owner@example.com")
    expected = await _seed(5, stamp=security.now())
    assert len(expected) == 5
    walked: list[str] = []
    url = "/admin/activity?limit=2"
    while url:
        response = await browser.get(url)
        assert response.status_code == 200, response.text
        rows = body_rows(response.text)
        walked += [details(r).strip() for r in rows]
        url = next_link(response.text)
    assert walked == expected, walked


async def test_paging_is_stable_when_a_new_action_lands_between_two_pages(browser, client):
    """A row arriving after page one must not push an unseen row off page two."""
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    await web_login(browser, "owner@example.com")
    expected = await _seed(4)
    first = await browser.get("/admin/activity?limit=2")
    assert [details(r).strip() for r in body_rows(first.text)] == expected[:2]
    await create_event(client, tok, name="Arrived Late")
    second = await browser.get(next_link(first.text))
    assert [details(r).strip() for r in body_rows(second.text)] == expected[2:]


# --- Activity: what a row may say ----------------------------------------------------------- #


async def test_the_activity_page_escapes_every_name_an_admin_can_choose(browser, client):
    """Event and teammate names are free text, and the page renders both."""
    hostile_event = '<img src=x onerror="alert(1)">'
    hostile_name = "</td><script>alert(2)</script>"
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    await create_event(client, tok, name=hostile_event)
    async with SessionLocal.begin() as db:
        await db.execute(update(User).values(full_name=hostile_name))
    await web_login(browser, "owner@example.com")
    page = await browser.get("/admin/activity")
    assert page.status_code == 200, page.text
    assert hostile_event not in page.text
    assert "<script>alert(2)</script>" not in page.text
    assert "</td><script" not in page.text
    # the template's own escaping, not a re-implementation of it
    assert str(escape(hostile_event)) in page.text
    assert str(escape(hostile_name)) in page.text


async def test_activity_never_shows_attendee_data_through_fields_counts_or_links(browser, client):
    """A correction and a deletion write the widest rows this page can draw. Nothing an
    attendee typed may reach the HTML (spec AUDIT-1, scenario 19)."""
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    o = auth(tok)
    event = (await create_event(client, tok, name="Acme Expo"))["id"]
    field = await client.post(
        f"/v1/events/{event}/custom-fields",
        json={"key": "budget", "label": "Budget", "field_type": "text"},
        headers=o,
    )
    assert field.status_code == 201, field.text
    lead = await _ingest(client, tok, event)
    saved = await client.patch(
        f"/v1/leads/{lead['id']}",
        json={
            "notes": "PRIVATE replacement notes",
            "custom_values": [
                {"field_id": field.json()["id"], "key": "budget", "value": ANSWER}
            ],
        },
        headers=o,
    )
    assert saved.status_code == 200, saved.text
    assert (await client.delete(f"/v1/leads/{lead['id']}", headers=o)).status_code == 204

    await web_login(browser, "owner@example.com")
    page = await browser.get("/admin/activity")
    assert page.status_code == 200, page.text
    for secret in ("PRIVATE", LEAD_EMAIL, ANSWER, "Grace", "Hopper", "US Navy"):
        assert secret not in page.text, secret
    rendered = " ".join(body_rows(page.text))
    assert "Lead corrected" in rendered and "Lead deleted" in rendered
    # field names and counts only; the template prints count keys with spaces for readability
    assert "custom_values, notes" in rendered and "custom values 1" in rendered
    async with SessionLocal() as db:
        assert (await db.execute(select(Lead))).scalars().all() == []


async def test_a_deactivated_actor_is_still_named_not_attributed_to_the_system(browser, client):
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    created = await client.post(
        "/v1/users",
        json={"email": "ada@example.com", "full_name": "Ada Lovelace", "role": "admin"},
        headers=auth(tok),
    )
    assert created.status_code == 201, created.text
    admin_id = created.json()["id"]
    admin_token = (await otp_login(client, "ada@example.com"))["access_token"]
    await create_event(client, admin_token, name="Ada's Expo")
    off = await client.patch(f"/v1/users/{admin_id}", json={"disabled": True}, headers=auth(tok))
    assert off.status_code == 200, off.text

    await web_login(browser, "owner@example.com")
    rows = body_rows((await browser.get("/admin/activity")).text)
    made = [r for r in rows if "Event created" in r]
    assert made, rows
    assert all("Ada Lovelace" in r for r in made), made
    assert all("System" not in r for r in made), made


async def test_a_record_the_portal_cannot_open_is_not_offered_as_a_link(browser, client):
    """§14: the row links to the event or lead *when it still exists*. A dead link on the one
    page an operator reads during an incident is worse than plain text."""
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    o = auth(tok)
    event = (await create_event(client, tok, name="Acme Expo"))["id"]
    lead = await _ingest(client, tok, event)
    assert (await client.delete(f"/v1/leads/{lead['id']}", headers=o)).status_code == 204
    await web_login(browser, "owner@example.com")
    rows = body_rows((await browser.get("/admin/activity")).text)
    gone = [r for r in rows if "Lead deleted" in r]
    assert len(gone) == 1, rows
    assert f'href="/admin/leads/{lead["id"]}"' not in gone[0], gone[0]
    # control: every link the page does offer has to resolve
    for href in re.findall(r'href="(/admin/[^"]+)"', " ".join(rows)):
        assert (await browser.get(href)).status_code == 200, href


async def test_an_actor_row_that_is_gone_reads_as_the_system(browser, client):
    """PROPOSED CONTRACT, pinned as observed: an unresolvable actor renders "System", which
    claims the server acted. Nothing hard-deletes a user today, so this is a proposal, not a
    defect — if actor rows ever become deletable, "Removed teammate" is the honest label."""
    await otp_login(client, "owner@example.com")
    await web_login(browser, "owner@example.com")
    await _seed(1, actor=None)
    rows = body_rows((await browser.get("/admin/activity")).text)
    assert len(rows) == 1 and "System" in rows[0]


async def test_reading_activity_does_not_record_activity(browser, client):
    await otp_login(client, "owner@example.com")
    await web_login(browser, "owner@example.com")
    await _seed(2)
    for _ in range(3):
        assert (await browser.get("/admin/activity")).status_code == 200
    assert len(body_rows((await browser.get("/admin/activity")).text)) == 2


async def test_the_retention_sentence_states_the_configured_window(browser, client, monkeypatch):
    monkeypatch.setattr(settings, "admin_activity_retention_days", 31)
    await otp_login(client, "owner@example.com")
    await web_login(browser, "owner@example.com")
    page = await browser.get("/admin/activity")
    assert "kept for 31 days" in page.text, page.text
