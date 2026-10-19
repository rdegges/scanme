"""Portal event pages (spec EVT-1/EVT-2/EVT-3, PR 7): list, create with company defaults,
overview totals, settings with revision conflicts, archive and restore, duplicate."""

import re
import uuid

from sqlalchemy import select

from app.database import SessionLocal
from app.models import AdminActivity, Event
from tests.helpers import auth, create_event, otp_login
from tests.test_web_auth import ORIGIN, csrf, web_login
from tests.test_web_auth import browser as browser  # noqa: PLC0414 — reused fixture

FORM = {
    "name": "RSAC 2027",
    "starts_at": "2027-05-03",
    "ends_at": "2027-05-05",
    "timezone": "America/Los_Angeles",
    "location": "Moscone",
    "description": "Booth 4",
    "campaign_name": "RSAC-27",
    "leaderboard_enabled": "on",
}


async def _post(browser, path, page, **data):
    if path.endswith("/new") or path.endswith("/duplicate"):
        data.setdefault("form_token", str(uuid.uuid4()))  # a fresh one-shot token per submit
    return await browser.post(
        path, headers={"Origin": ORIGIN}, data={"csrf_token": csrf(page), **data}
    )


async def _owner(client):
    return auth((await otp_login(client, "owner@example.com"))["access_token"])


async def test_list_create_and_overview(browser, client):
    o = await _owner(client)
    # Company defaults feed the new-event form.
    r = await client.patch(
        "/v1/company",
        json={
            "expected_revision": 0,
            "default_timezone": "Europe/Berlin",
            "default_leaderboard_enabled": False,
        },
        headers=o,
    )
    assert r.status_code == 200
    await web_login(browser, "owner@example.com")
    page = await browser.get("/admin/events")
    assert page.status_code == 200 and "No active events" in page.text
    assert '<a href="/admin/events" aria-current="page">Events</a>' in page.text
    form = await browser.get("/admin/events/new")
    assert (
        'value="Europe/Berlin"' in form.text
        and 'name="leaderboard_enabled" type="checkbox" >' in form.text
    )
    assert "legitimate interest" in form.text  # consent defaults shown read-only, not editable
    r = await _post(browser, "/admin/events/new", form, **FORM)
    assert r.status_code == 303, r.text
    event_id = r.headers["location"].split("/admin/events/")[1].split("?")[0]
    overview = await browser.get(r.headers["location"])
    assert overview.status_code == 200 and "RSAC 2027" in overview.text
    assert "Event saved." in overview.text
    # Human dates in the event's own zone, not ISO dates, an IANA id, or UTC (AI-4124).
    assert "May 3–5, 2027 · Los Angeles time (PDT)" in overview.text and "Moscone" in overview.text
    counted = r"Counts as of [A-Z][a-z]{2} \d{1,2}, \d{4}, \d{1,2}:\d{2} [AP]M "
    assert re.search(counted + r"Los Angeles time \(P[DS]T\)\.", overview.text)
    assert "UTC" not in overview.text
    listed = await browser.get("/admin/events")
    assert "May 3–5, 2027" in listed.text and "Los Angeles time (PDT)" in listed.text
    assert "2027-05-03" not in listed.text and "America/Los_Angeles" not in listed.text
    assert "Awaiting review" in overview.text
    assert "Consent defaults" in overview.text
    assert "not proof that an attendee saw a notice or gave consent" in overview.text
    assert "what reps showed attendees" not in overview.text
    listed = await browser.get("/admin/events")
    assert f'href="/admin/events/{event_id}"' in listed.text and "RSAC-27" in listed.text
    api = (await client.get(f"/v1/events/{event_id}", headers=o)).json()
    assert api["configuration_revision"] == 1 and api["consent_basis"] == "legitimate_interest"
    assert api["leaderboard_enabled"] is True  # the box was checked in the form
    async with SessionLocal() as db:
        row = (
            await db.execute(select(AdminActivity).where(AdminActivity.action == "event.created"))
        ).scalar_one()
    assert str(row.target_id) == event_id and "RSAC" not in str(row.__dict__)
    # Validation keeps the entries.
    r = await _post(browser, "/admin/events/new", form, **{**FORM, "ends_at": "2027-05-01"})
    assert r.status_code == 422 and "before" in r.text and 'value="RSAC 2027"' in r.text
    r = await _post(browser, "/admin/events/new", form, **{**FORM, "name": "  "})
    assert r.status_code == 422 and "name" in r.text
    r = await _post(browser, "/admin/events/new", form, **{**FORM, "timezone": "Mars/Olympus"})
    assert r.status_code == 422
    r = await _post(browser, "/admin/events/new", form, **{**FORM, "starts_at": "not-a-date"})
    assert r.status_code == 422


async def test_settings_save_conflict_archive_restore(browser, client):
    o = await _owner(client)
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    ev = await create_event(client, tok)
    await web_login(browser, "owner@example.com")
    page = await browser.get(f"/admin/events/{ev['id']}/settings")
    assert page.status_code == 200 and 'name="expected_revision" value="1"' in page.text
    assert "Archive event" in page.text
    r = await _post(
        browser,
        f"/admin/events/{ev['id']}/settings",
        page,
        expected_revision="1",
        action="save",
        **{**FORM, "name": "Renamed", "leaderboard_enabled": ""},
    )
    assert r.status_code == 303 and r.headers["location"].endswith("/settings?saved=2")
    after = await browser.get(r.headers["location"])
    assert "Event settings saved." in after.text and 'value="Renamed"' in after.text
    api = (await client.get(f"/v1/events/{ev['id']}", headers=o)).json()
    assert (
        api["name"] == "Renamed"
        and api["leaderboard_enabled"] is False
        and api["configuration_revision"] == 2
    )
    # A colleague's iPhone edit lands (no precondition); the open form now conflicts.
    r = await client.patch(f"/v1/events/{ev['id']}", json={"location": "Hall 7"}, headers=o)
    assert r.status_code == 200 and r.json()["configuration_revision"] == 3
    r = await _post(
        browser,
        f"/admin/events/{ev['id']}/settings",
        after,
        expected_revision="2",
        action="save",
        **{**FORM, "name": "Mine"},
    )
    assert r.status_code == 409 and "changed this event first" in r.text
    assert 'class="differs"' in r.text  # the panel points at the values that changed
    assert (
        "Hall 7" in r.text
        and 'value="Mine"' in r.text
        and 'name="expected_revision" value="3"' in r.text
    )
    assert (await client.get(f"/v1/events/{ev['id']}", headers=o)).json()["name"] == "Renamed"
    # Archive and restore through the lifecycle form; each moves the revision and the list.
    page = await browser.get(f"/admin/events/{ev['id']}/settings")
    r = await _post(
        browser, f"/admin/events/{ev['id']}/settings", page, expected_revision="3", action="archive"
    )
    assert r.status_code == 303 and r.headers["location"] == "/admin/events?saved=archived"
    listed = await browser.get("/admin/events?saved=archived")
    assert "Nothing archived yet" not in listed.text and "No active events" in listed.text
    assert 'role="status">Event archived.</p>' in listed.text  # names what happened (AI-4124)
    api = (await client.get(f"/v1/events/{ev['id']}", headers=o)).json()
    assert api["status"] == "archived" and api["configuration_revision"] == 4
    page = await browser.get(f"/admin/events/{ev['id']}/settings")
    assert "Restore event" in page.text
    r = await _post(
        browser, f"/admin/events/{ev['id']}/settings", page, expected_revision="4", action="restore"
    )
    assert r.status_code == 303
    assert (await client.get(f"/v1/events/{ev['id']}", headers=o)).json()["status"] == "active"
    # A stale archive is refused and shows the current values.
    r = await _post(
        browser, f"/admin/events/{ev['id']}/settings", page, expected_revision="4", action="archive"
    )
    assert r.status_code == 409
    assert (await client.get(f"/v1/events/{ev['id']}", headers=o)).json()["status"] == "active"
    r = await _post(
        browser, f"/admin/events/{ev['id']}/settings", page, expected_revision="x", action="archive"
    )
    assert r.status_code == 400
    r = await _post(
        browser, f"/admin/events/{ev['id']}/settings", page, expected_revision="5", action="delete"
    )
    assert r.status_code == 422


async def test_duplicate_flow(browser, client):
    o = await _owner(client)
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    ev = await create_event(client, tok)
    r = await client.patch(
        f"/v1/events/{ev['id']}", json={"location": "Moscone", "campaign_name": "OLD"}, headers=o
    )
    assert r.status_code == 200
    r = await client.post(
        f"/v1/events/{ev['id']}/custom-fields",
        json={"key": "interest", "label": "Interest", "field_type": "text"},
        headers=o,
    )
    assert r.status_code == 201
    await web_login(browser, "owner@example.com")
    form = await browser.get(f"/admin/events/{ev['id']}/duplicate")
    assert form.status_code == 200 and "Duplicate event" in form.text
    assert (
        'value="Moscone"' in form.text
        and 'name="campaign_name" type="text" maxlength="200" value=""' in form.text
    )
    assert (
        'name="expected_revision" value="3"' in form.text and "RSAC 2026" in form.text
    )  # source shown
    r = await _post(
        browser,
        f"/admin/events/{ev['id']}/duplicate",
        form,
        expected_revision="3",
        name="RSAC 2027",
        starts_at="2027-05-03",
        ends_at="",
        timezone="America/Los_Angeles",
        location="Moscone",
        description="",
        campaign_name="",
    )
    assert r.status_code == 303, r.text
    new_id = r.headers["location"].split("/admin/events/")[1].split("?")[0]
    assert new_id != ev["id"]
    copy = (await client.get(f"/v1/events/{new_id}", headers=o)).json()
    assert (
        copy["name"] == "RSAC 2027"
        and copy["campaign_name"] is None
        and copy["location"] == "Moscone"
    )
    assert [f["key"] for f in copy["custom_fields"]] == ["interest"]
    # Dates are reviewed explicitly; a stale source revision conflicts.
    r = await _post(
        browser,
        f"/admin/events/{ev['id']}/duplicate",
        form,
        expected_revision="3",
        name="No dates",
        starts_at="",
        ends_at="",
        timezone="America/Los_Angeles",
        location="",
        description="",
        campaign_name="",
    )
    assert r.status_code == 422 and "start date" in r.text
    r = await client.patch(f"/v1/events/{ev['id']}", json={"name": "Moved on"}, headers=o)
    assert r.status_code == 200
    r = await _post(
        browser,
        f"/admin/events/{ev['id']}/duplicate",
        form,
        expected_revision="3",
        name="Stale",
        starts_at="2027-06-01",
        ends_at="",
        timezone="America/Los_Angeles",
        location="",
        description="",
        campaign_name="",
    )
    assert r.status_code == 409 and "Moved on" in r.text
    async with SessionLocal() as db:
        names = sorted(n for (n,) in (await db.execute(select(Event.name))).all())
    assert names == ["Moved on", "RSAC 2027"]


async def test_event_pages_need_a_management_session(browser, client):
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    ev = await create_event(client, tok)
    r = await browser.get("/admin/events")
    assert r.status_code == 303 and r.headers["location"] == "/admin/auth/sign-in"
    for path in (
        f"/admin/events/{ev['id']}",
        f"/admin/events/{ev['id']}/settings",
        "/admin/events/new",
        f"/admin/events/{uuid.uuid4()}",
    ):
        r = await browser.get(path)  # a bookmark after expiry goes to sign-in, like the list
        assert r.status_code == 303 and r.headers["location"] == "/admin/auth/sign-in", path
    await otp_login(client, "member@example.com")
    assert (await web_login(browser, "member@example.com")).status_code == 403
    await web_login(browser, "owner@example.com")
    assert (await browser.get(f"/admin/events/{uuid.uuid4()}")).status_code == 404
    page = await browser.get("/admin/events/new")
    r = await browser.post(
        "/admin/events/new", data={"csrf_token": csrf(page), **FORM}
    )  # no Origin
    assert r.status_code == 403


async def test_duplicate_form_edits_and_double_submits(browser, client):
    o = await _owner(client)
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    ev = await create_event(client, tok)
    r = await client.patch(
        f"/v1/events/{ev['id']}", json={"location": "Moscone", "description": "Booth 4"}, headers=o
    )
    assert r.status_code == 200
    await web_login(browser, "owner@example.com")
    form = await browser.get(f"/admin/events/{ev['id']}/duplicate")
    token = form.text.split('name="form_token" value="')[1].split('"')[0]
    # The pre-filled location/description/leaderboard are editable; edits land on the copy.
    body = dict(
        expected_revision="2",
        form_token=token,
        name="Twice",
        starts_at="2027-05-03",
        ends_at="",
        timezone="America/Los_Angeles",
        location="Edited hall",
        description="",
        campaign_name="",
    )
    first = await _post(browser, f"/admin/events/{ev['id']}/duplicate", form, **body)
    second = await _post(browser, f"/admin/events/{ev['id']}/duplicate", form, **body)
    assert first.status_code == 303 and second.status_code == 303
    assert first.headers["location"] == second.headers["location"]
    new_id = first.headers["location"].split("/admin/events/")[1].split("?")[0]
    copy = (await client.get(f"/v1/events/{new_id}", headers=o)).json()
    assert copy["location"] == "Edited hall" and copy["description"] is None
    assert copy["leaderboard_enabled"] is False  # the box was unchecked
    async with SessionLocal() as db:
        names = [n for (n,) in (await db.execute(select(Event.name))).all()]
    assert sorted(names) == ["RSAC 2026", "Twice"]
    # A fresh form is not armed; a refused submit is, and it releases its token so the corrected
    # resubmit under the same token succeeds.
    assert 'data-warn-unsaved=""' in form.text
    again = str(uuid.uuid4())
    r = await _post(
        browser,
        f"/admin/events/{ev['id']}/duplicate",
        form,
        **{**body, "form_token": again, "starts_at": ""},
    )
    assert r.status_code == 422 and 'data-warn-unsaved="dirty"' in r.text
    r = await _post(
        browser,
        f"/admin/events/{ev['id']}/duplicate",
        form,
        **{**body, "form_token": again, "name": "Third"},
    )
    assert r.status_code == 303
    # Server-side limits hold on the web path too (the API gets them from its schemas).
    r = await _post(browser, "/admin/events/new", form, **{**FORM, "name": "x" * 201})
    assert r.status_code == 422 and "200" in r.text
    r = await _post(browser, "/admin/events/new", form, **{**FORM, "description": "d" * 4001})
    assert r.status_code == 422
    r = await _post(browser, "/admin/events/new", form, form_token="nope", **FORM)
    assert r.status_code == 400


async def test_settings_errors_speak_about_the_form_not_the_wire(browser, client):
    """Core raises the same sentences for both transports, so the portal never shows a field
    name like `ends_at` (BDFL condition on PR 7)."""
    o = await _owner(client)
    ev = await create_event(client, (await otp_login(client, "owner@example.com"))["access_token"])
    await web_login(browser, "owner@example.com")
    page = await browser.get(f"/admin/events/{ev['id']}/settings")
    r = await _post(
        browser,
        f"/admin/events/{ev['id']}/settings",
        page,
        expected_revision="1",
        action="save",
        **{**FORM, "starts_at": "2027-05-05", "ends_at": "2027-05-03"},
    )
    assert r.status_code == 422, r.text
    assert "The end date cannot be before the start date." in r.text
    r = await _post(
        browser,
        f"/admin/events/{ev['id']}/settings",
        page,
        expected_revision="1",
        action="save",
        **{**FORM, "timezone": "Mars/Olympus"},
    )
    assert r.status_code == 422 and "Enter a valid time zone." in r.text
    r = await _post(
        browser,
        f"/admin/events/{ev['id']}/settings",
        page,
        expected_revision="1",
        action="save",
        **{**FORM, "name": "   "},
    )
    assert r.status_code == 422 and "Enter an event name." in r.text
    # The API shares the sentences.
    api = await client.patch(
        f"/v1/events/{ev['id']}",
        json={"starts_at": "2027-05-05", "ends_at": "2027-05-03"},
        headers=o,
    )
    assert api.status_code == 422 and api.json()["detail"] == (
        "The end date cannot be before the start date."
    )


def test_event_dates_read_like_people_write_them():
    from datetime import date

    from app.web.app import _event_dates, _zone_name

    def dates(start, end=None):
        ends = date.fromisoformat(end) if end else None
        return _event_dates(Event(starts_at=date.fromisoformat(start), ends_at=ends))

    assert dates("2027-05-03") == "May 3, 2027"
    assert dates("2027-05-03", "2027-05-03") == "May 3, 2027"
    assert dates("2027-05-03", "2027-05-05") == "May 3–5, 2027"
    assert dates("2027-05-30", "2027-06-02") == "May 30 – Jun 2, 2027"
    assert dates("2027-12-30", "2028-01-02") == "Dec 30, 2027 – Jan 2, 2028"
    assert _zone_name("America/Los_Angeles", date(2027, 1, 5)) == "Los Angeles time (PST)"
    assert _zone_name("UTC", date(2027, 1, 5)) == "UTC"
    assert _zone_name("Asia/Dubai", date(2027, 1, 5)) == "Dubai time (UTC+04)"
    assert _zone_name("Etc/GMT+5", date(2027, 1, 5)) == "UTC-05"
    assert _zone_name("Etc/UTC", date(2027, 1, 5)) == "UTC"
