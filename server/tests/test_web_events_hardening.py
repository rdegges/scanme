"""Portal event pages under pressure (spec EVT-1/EVT-2/EVT-3, section 4, scenarios 4/5/6/20).

`test_web_events.py` walks the happy paths. This file covers what a booth team actually hits:
an archived event that keeps taking late syncs, a colleague adding a question while a settings
form is open, hostile `expected_revision` values on the archive button, overviews with nothing
in them and with a teammate whose access was removed, long/unicode content in every place the
templates print an event, resubmitted forms, and the cost of the list page as events pile up.
"""

import uuid

from sqlalchemy import event as sa_event
from sqlalchemy import select

from app.database import SessionLocal, engine
from app.models import Event, Lead, User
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


def form_token(page) -> str | None:
    """The one-shot token the create and duplicate forms carry (same page, same token)."""
    marker = 'name="form_token" value="'
    if marker not in page.text:
        return None
    return page.text.split(marker)[1].split('"')[0]


async def _post(browser, path, page, **data):
    token = form_token(page)
    if token is not None:
        data.setdefault("form_token", token)
    return await browser.post(
        path, headers={"Origin": ORIGIN}, data={"csrf_token": csrf(page), **data}
    )


async def _owner(client):
    return auth((await otp_login(client, "owner@example.com"))["access_token"])


async def _signed_in(browser, client):
    """An owner with both a native token (to play the colleague's phone) and a portal session."""
    headers = await _owner(client)
    await web_login(browser, "owner@example.com")
    return headers


async def _ingest(client, headers, event_id, **fields):
    """One lead through the real /v1 ingest path; client_uuid doubles as the idempotency key."""
    key = str(uuid.uuid4())
    body = {
        "client_uuid": key,
        "captured_at": "2027-05-03T10:15:00-07:00",
        "source_type": "manual",
        **fields,
    }
    return await client.post(
        f"/v1/events/{event_id}/leads", json=body, headers={**headers, "Idempotency-Key": key}
    )


async def _event_count(name: str | None = None) -> int:
    async with SessionLocal() as db:
        q = select(Event)
        if name is not None:
            q = q.where(Event.name == name)
        return len((await db.execute(q)).scalars().all())


# --- Scenario 6: archiving is not sealing ---------------------------------------------------- #


async def test_an_archived_event_still_takes_late_ingest_and_queued_edits(browser, client):
    """Spec EVT-2 and scenario 6: archive moves an event out of the booth list and nothing
    else. A rep who captured before the archive and syncs after it must still succeed, a
    queued edit must still apply, and restoring must not duplicate anything."""
    headers = await _signed_in(browser, client)
    ev = await create_event(client, (await otp_login(client, "owner@example.com"))["access_token"])
    before = await _ingest(client, headers, ev["id"], email="early@example.com", last_name="Early")
    assert before.status_code == 201, before.text

    page = await browser.get(f"/admin/events/{ev['id']}/settings")
    archive = await _post(
        browser,
        f"/admin/events/{ev['id']}/settings",
        page,
        expected_revision=str(page.text.split('name="expected_revision" value="')[1].split('"')[0]),
        action="archive",
    )
    assert archive.status_code == 303, archive.text
    assert (await client.get(f"/v1/events/{ev['id']}", headers=headers)).json()["status"] == (
        "archived"
    )

    # The late sync of a lead captured before the archive.
    late = await _ingest(client, headers, ev["id"], email="late@example.com", last_name="Late")
    assert late.status_code == 201, late.text
    # A queued edit against a lead that predates the archive.
    edit = await client.patch(
        f"/v1/leads/{before.json()['id']}", json={"notes": "synced after archive"}, headers=headers
    )
    assert edit.status_code == 200, edit.text
    assert edit.json()["notes"] == "synced after archive"
    # The archived event is still listed for the phone under the archived filter.
    listed = await client.get("/v1/events?status=archived", headers=headers)
    assert [e["id"] for e in listed.json()] == [ev["id"]]

    overview = await browser.get(f"/admin/events/{ev['id']}")
    assert overview.status_code == 200 and "Archived" in overview.text

    async with SessionLocal() as db:
        ids_before_restore = sorted(
            str(i) for i in (await db.execute(select(Lead.id))).scalars().all()
        )
    assert len(ids_before_restore) == 2

    page = await browser.get(f"/admin/events/{ev['id']}/settings")
    restore = await _post(
        browser,
        f"/admin/events/{ev['id']}/settings",
        page,
        expected_revision=str(page.text.split('name="expected_revision" value="')[1].split('"')[0]),
        action="restore",
    )
    assert restore.status_code == 303
    async with SessionLocal() as db:
        ids_after_restore = sorted(
            str(i) for i in (await db.execute(select(Lead.id))).scalars().all()
        )
    # Restore is a status flip, not a copy: the same two lead rows, unchanged.
    assert ids_after_restore == ids_before_restore
    assert (await client.get(f"/v1/events/{ev['id']}", headers=headers)).json()["status"] == (
        "active"
    )


# --- Scenario 4: a colleague's question add is a conflict too -------------------------------- #


async def test_a_question_added_elsewhere_conflicts_an_open_settings_form(browser, client):
    """EVT-3 says *every* metadata or question mutation moves the revision. The portal's
    conflict must therefore fire for a question added from a phone, not only for a metadata
    edit, and the refused save must change nothing."""
    headers = await _signed_in(browser, client)
    ev = await create_event(client, (await otp_login(client, "owner@example.com"))["access_token"])
    page = await browser.get(f"/admin/events/{ev['id']}/settings")
    assert 'name="expected_revision" value="1"' in page.text

    added = await client.post(
        f"/v1/events/{ev['id']}/custom-fields",
        json={"key": "interest", "label": "Interest", "field_type": "text"},
        headers=headers,
    )
    assert added.status_code == 201, added.text
    assert (await client.get(f"/v1/events/{ev['id']}", headers=headers)).json()[
        "configuration_revision"
    ] == 2

    conflict = await _post(
        browser,
        f"/admin/events/{ev['id']}/settings",
        page,
        expected_revision="1",
        action="save",
        **{**FORM, "name": "Mine"},
    )
    assert conflict.status_code == 409, conflict.text
    assert "changed this event first" in conflict.text
    assert 'value="Mine"' in conflict.text  # the admin's entries survive for comparison
    assert 'name="expected_revision" value="2"' in conflict.text
    current = (await client.get(f"/v1/events/{ev['id']}", headers=headers)).json()
    assert current["name"] == "RSAC 2026" and current["configuration_revision"] == 2

    # Archiving from that same stale page is refused by the same precondition.
    stale_archive = await _post(
        browser, f"/admin/events/{ev['id']}/settings", page, expected_revision="1", action="archive"
    )
    assert stale_archive.status_code == 409
    assert (await client.get(f"/v1/events/{ev['id']}", headers=headers)).json()["status"] == (
        "active"
    )


# --- expected_revision tampering ------------------------------------------------------------- #


async def test_tampered_expected_revision_never_archives_an_event(browser, client):
    """The archive button carries the revision as a hidden field, so it is attacker-controlled.
    Anything that is not the event's current revision must refuse and leave the status alone."""
    headers = await _signed_in(browser, client)
    ev = await create_event(client, (await otp_login(client, "owner@example.com"))["access_token"])
    page = await browser.get(f"/admin/events/{ev['id']}/settings")
    path = f"/admin/events/{ev['id']}/settings"

    # Not an integer at all: refused before any lock is taken.
    for bad in ("", " ", "x", "1.0", "1e0", "null", "-", "1,2", "y" * 400):
        r = await _post(browser, path, page, expected_revision=bad, action="archive")
        assert r.status_code == 400, (bad, r.status_code)

    # Integers that are simply not the current revision: refused with a conflict.
    # "０" is a fullwidth zero: `int()` accepts it, so it is a stale revision, not a parse error.
    for stale in ("0", "-1", "2", "99", "9999999999999999999999", "０", "٢"):
        r = await _post(browser, path, page, expected_revision=stale, action="archive")
        assert r.status_code == 409, (stale, r.status_code)

    # Python accepts these spellings of 1; each is still the true revision, so each works —
    # pinned so a future parser change cannot start refusing a legitimate save.
    r = await _post(browser, path, page, expected_revision=" 1 ", action="archive")
    assert r.status_code == 303, r.text
    assert (await client.get(f"/v1/events/{ev['id']}", headers=headers)).json()["status"] == (
        "archived"
    )

    # An unknown action never writes, whatever the revision says.
    page = await browser.get(path)
    for action in ("delete", "purge", "", "SAVE"):
        r = await _post(browser, path, page, expected_revision="2", action=action)
        assert r.status_code == 422, (action, r.status_code)
    assert (await client.get(f"/v1/events/{ev['id']}", headers=headers)).json()["status"] == (
        "archived"
    )


async def test_a_hostile_status_field_cannot_archive_through_the_save_form(browser, client):
    """`status` is not an event-form field. A crafted POST that adds it must be ignored, not
    routed into the metadata change set — otherwise the lifecycle explanation and the audit
    action ("event.updated" vs an archive the admin never saw) stop matching reality."""
    headers = await _signed_in(browser, client)
    ev = await create_event(client, (await otp_login(client, "owner@example.com"))["access_token"])
    page = await browser.get(f"/admin/events/{ev['id']}/settings")
    r = await _post(
        browser,
        f"/admin/events/{ev['id']}/settings",
        page,
        expected_revision="1",
        action="save",
        **{**FORM, "status": "archived"},
    )
    assert r.status_code == 303, r.text
    after = (await client.get(f"/v1/events/{ev['id']}", headers=headers)).json()
    assert after["status"] == "active" and after["name"] == "RSAC 2027"


# --- Overview edges ------------------------------------------------------------------------- #


async def test_overview_with_no_leads_and_with_a_deactivated_capturer(browser, client):
    """Scenario 20's empty dataset, and the case the rollup's inner join decides: a teammate
    whose access was removed still captured those leads, so the overview must keep attributing
    them instead of dropping the row and disagreeing with the total."""
    headers = await _signed_in(browser, client)
    ev = await create_event(client, (await otp_login(client, "owner@example.com"))["access_token"])

    empty = await browser.get(f"/admin/events/{ev['id']}")
    assert empty.status_code == 200
    assert "No leads yet." in empty.text and "No custom questions." in empty.text
    assert "Leads" in empty.text and "Awaiting review" in empty.text

    member = await otp_login(client, "rep@example.com")
    rep = auth(member["access_token"])
    scored = await _ingest(client, rep, ev["id"], email="a@example.com", last_name="A", notes="hot")
    assert scored.status_code == 201, scored.text
    # No email and no last name: the same policy the extraction worker applies flags it.
    flagged = await _ingest(client, rep, ev["id"], first_name="Anon")
    assert flagged.status_code == 201 and flagged.json()["needs_review"] is True

    async with SessionLocal() as db:
        user = (
            await db.execute(select(User).where(User.email == "rep@example.com"))
        ).scalar_one()
        from app.core.security import now

        user.disabled_at = now()
        await db.commit()

    page = await browser.get(f"/admin/events/{ev['id']}")
    assert page.status_code == 200
    assert "No leads yet." not in page.text
    team = page.text.split('id="team-title"')[1].split("</section>")[0]
    assert '<td data-label="Teammate">rep</td>' in team  # still attributed after deactivation
    # Totals and the rollup agree: 2 leads, 1 capturing teammate, 2 awaiting review.
    totals = page.text.split('id="totals-title"')[1].split("</section>")[0]
    assert "<dt>Leads</dt><dd>2</dd>" in totals
    assert "<dt>Teammates capturing</dt><dd>1</dd>" in totals
    assert "<dt>Awaiting review</dt><dd>2</dd>" in totals
    stats = (await client.get(f"/v1/events/{ev['id']}/stats", headers=headers)).json()
    assert stats["total_leads"] == 2 and stats["unique_reps"] == 1
    assert len(stats["by_teammate"]) == 1


async def test_the_by_teammate_table_prints_every_column_it_has_a_heading_for(browser, client):
    """The overview's "By teammate" table has a Leads heading, so every row prints its lead
    count. Jinja's default undefined renders a mistyped attribute as an empty cell, and the
    happy-path tests never capture a lead, so this is the one place a teammate row is checked
    with data in it.
    """
    await _signed_in(browser, client)
    ev = await create_event(client, (await otp_login(client, "owner@example.com"))["access_token"])
    rep = auth((await otp_login(client, "rep@example.com"))["access_token"])
    for i in range(3):
        r = await _ingest(client, rep, ev["id"], email=f"a{i}@example.com", last_name=f"A{i}")
        assert r.status_code == 201, r.text

    page = await browser.get(f"/admin/events/{ev['id']}")
    row = page.text.split('id="team-title"')[1].split("</table>")[0].split("<tbody>")[1]
    assert '<td data-label="Leads">3</td>' in row, row
    assert '<td data-label="Hot">0</td>' in row
    assert '<td data-label="With notes">0</td>' in row
    assert "></td>" not in row, f"a rollup cell rendered empty: {row}"


# --- Long and hostile content (scenario 20) -------------------------------------------------- #


LONG_NAME = "Internationale Fachmesse für Veranstaltungstechnik & Messebau " * 4
LONG_LOCATION = "Halle 7, Messegelände Düsseldorf, Stockumer Kirchstraße 61, 40474 " * 3
LONG_DESCRIPTION = "Stand B-42 mit Lead-Erfassung, Fotoscanner und Demostation. " * 60


async def test_long_unicode_event_content_renders_escaped_everywhere(browser, client):
    """Scenario 20's "long names": the same event text is printed in the list, the overview,
    two breadcrumbs, the settings form, the duplicate form, and the conflict panel. It must
    survive every one of them, and it must be escaped, not interpreted."""
    headers = await _signed_in(browser, client)
    injected = 'Ops <script>alert("x")</script> & "co" ’26 — 東京'
    created = await _post(
        browser,
        "/admin/events/new",
        await browser.get("/admin/events/new"),
        **{
            **FORM,
            "name": injected,
            "location": LONG_LOCATION,
            "description": LONG_DESCRIPTION[:4000],
        },
    )
    assert created.status_code == 303, created.text
    event_id = created.headers["location"].split("/admin/events/")[1].split("?")[0]

    for path, where in (
        ("/admin/events", "list"),
        (f"/admin/events/{event_id}", "overview"),
        (f"/admin/events/{event_id}/settings", "settings"),
        (f"/admin/events/{event_id}/duplicate", "duplicate"),
    ):
        page = await browser.get(path)
        assert page.status_code == 200, (where, page.status_code)
        assert "<script>alert" not in page.text, where  # escaped, never interpreted
        assert "&lt;script&gt;" in page.text, where
        assert "東京" in page.text, where
        assert "&amp;" in page.text and "&#34;co&#34;" in page.text, where

    overview = await browser.get(f"/admin/events/{event_id}")
    assert LONG_LOCATION.strip() in overview.text  # the intro line carries the full location
    assert "<title>" in overview.text  # the long name also becomes the document title
    crumbs = overview.text.split('class="crumbs"')[1].split("</nav>")[0]
    assert "東京" in crumbs and 'href="/admin/events"' in crumbs

    # The conflict panel prints the same text; a colleague's edit gets it there.
    settings = await browser.get(f"/admin/events/{event_id}/settings")
    revision = settings.text.split('name="expected_revision" value="')[1].split('"')[0]
    bumped = await client.patch(
        f"/v1/events/{event_id}", json={"campaign_name": LONG_NAME[:200]}, headers=headers
    )
    assert bumped.status_code == 200, bumped.text
    conflict = await _post(
        browser,
        f"/admin/events/{event_id}/settings",
        settings,
        expected_revision=revision,
        action="save",
        **{**FORM, "name": injected},
    )
    assert conflict.status_code == 409
    panel = conflict.text.split('class="conflict"')[1].split("</section>")[0]
    assert "&lt;script&gt;" in panel, panel[:400]
    assert LONG_NAME[:200].strip().replace("&", "&amp;") in panel, panel[:400]


async def test_over_limit_form_input_is_a_form_error_not_a_server_error(browser, client):
    """`maxlength` is advice a crafted POST or a paste into a patched page ignores. EVT-1 fixes
    the limits at 200/200/200 and 4,000 characters; the portal and `/v1/events` share the check
    in `core.events`, so an over-long value is a form error on both, never the 500 page.
    """
    headers = await _signed_in(browser, client)
    page = await browser.get("/admin/events/new")
    for field, limit in (("name", 200), ("location", 200), ("campaign_name", 200)):
        r = await _post(browser, "/admin/events/new", page, **{**FORM, field: "x" * (limit + 1)})
        assert r.status_code == 422, (field, r.status_code)
    r = await _post(browser, "/admin/events/new", page, **{**FORM, "timezone": "Z" * 65})
    assert r.status_code == 422, r.status_code

    over = await _post(browser, "/admin/events/new", page, **{**FORM, "description": "y" * 4001})
    assert over.status_code == 422, over.status_code
    assert await _event_count() == 0
    # The same value on the other transport is refused, which is the contract they share.
    api = await client.post(
        "/v1/events",
        json={
            "name": "API",
            "timezone": "UTC",
            "starts_at": "2027-05-03",
            "description": "y" * 4001,
        },
        headers=headers,
    )
    assert api.status_code == 422, api.text


# --- Resubmitted forms ------------------------------------------------------------------------ #


async def test_a_duplicate_form_resubmitted_after_a_validation_error_creates_one_event(
    browser, client
):
    """Section 4 wants a corrected retry to work. The first attempt is refused for a missing
    start date; the corrected retry under the same source revision must then succeed, and the
    refused attempt must not have consumed anything that blocks it."""
    headers = await _signed_in(browser, client)
    ev = await create_event(client, (await otp_login(client, "owner@example.com"))["access_token"])
    form = await browser.get(f"/admin/events/{ev['id']}/duplicate")
    revision = form.text.split('name="expected_revision" value="')[1].split('"')[0]
    body = {
        "expected_revision": revision,
        "name": "RSAC 2028",
        "starts_at": "",
        "ends_at": "",
        "timezone": "America/Los_Angeles",
        "location": "",
        "description": "",
        "campaign_name": "",
    }
    refused = await _post(browser, f"/admin/events/{ev['id']}/duplicate", form, **body)
    assert refused.status_code == 422 and "start date" in refused.text
    assert await _event_count("RSAC 2028") == 0

    corrected = await _post(
        browser,
        f"/admin/events/{ev['id']}/duplicate",
        form,
        **{**body, "starts_at": "2028-05-01"},
    )
    assert corrected.status_code == 303, corrected.text
    assert await _event_count("RSAC 2028") == 1
    # The source's own revision is untouched by duplication (EVT-2 copies, it does not mutate).
    assert (await client.get(f"/v1/events/{ev['id']}", headers=headers)).json()[
        "configuration_revision"
    ] == int(revision)


async def test_a_double_submitted_create_or_duplicate_form_creates_one_event(browser, client):
    """Section 14 (PR 6 decisions) states the reason duplication takes an `Idempotency-Key`:
    "a double-submitted portal form or a retried POST returns the first event instead of
    creating a second". The portal's create and duplicate forms carry no such key and no
    one-shot token, so a double tap, a reload of the POST, or a retried request behind a
    flaky connection silently makes two events with no delete to undo it (EVT-2: "No hard-
    delete-event button").

    The forms carry a one-shot token rendered with the page; a replay of the same page's
    form returns the first result.
    """
    await _signed_in(browser, client)
    new_form = await browser.get("/admin/events/new")
    first = await _post(browser, "/admin/events/new", new_form, **FORM)
    assert first.status_code == 303, first.text
    replay = await _post(browser, "/admin/events/new", new_form, **FORM)
    made = await _event_count("RSAC 2027")
    assert made == 1, f"the replay ({replay.status_code}) left {made} events named RSAC 2027"

    source_id = first.headers["location"].split("/admin/events/")[1].split("?")[0]
    dup_form = await browser.get(f"/admin/events/{source_id}/duplicate")
    revision = dup_form.text.split('name="expected_revision" value="')[1].split('"')[0]
    body = {
        "expected_revision": revision,
        "name": "RSAC 2028",
        "starts_at": "2028-05-01",
        "ends_at": "",
        "timezone": "America/Los_Angeles",
        "location": "",
        "description": "",
        "campaign_name": "",
    }
    assert (
        await _post(browser, f"/admin/events/{source_id}/duplicate", dup_form, **body)
    ).status_code == 303
    await _post(browser, f"/admin/events/{source_id}/duplicate", dup_form, **body)
    assert await _event_count("RSAC 2028") == 1


# --- Access on every new route --------------------------------------------------------------- #


async def test_every_event_route_refuses_without_a_management_session(browser, client):
    """Scenario 1 and 2: no session means no page and no write, on GET and POST alike, and a
    forged POST without the Origin header is refused before anything is read."""
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    ev = await create_event(client, tok)
    unknown = uuid.uuid4()

    # Every event page a signed-out browser asks for (a bookmark after expiry) goes to
    # sign-in, and the redirect says nothing about whether the event exists.
    for path in (
        "/admin/events",
        "/admin/events/new",
        f"/admin/events/{ev['id']}",
        f"/admin/events/{ev['id']}/settings",
        f"/admin/events/{ev['id']}/duplicate",
        f"/admin/events/{unknown}",
        f"/admin/events/{unknown}/settings",
        f"/admin/events/{unknown}/duplicate",
    ):
        r = await browser.get(path)
        assert r.status_code == 303 and r.headers["location"] == "/admin/auth/sign-in", path
        assert "RSAC" not in r.text, path  # a signed-out reader learns nothing about the event

    for path in (
        "/admin/events/new",
        f"/admin/events/{ev['id']}/settings",
        f"/admin/events/{ev['id']}/duplicate",
    ):
        r = await browser.post(
            path,
            headers={"Origin": ORIGIN},
            data={"csrf_token": "forged", "expected_revision": "1", "action": "archive", **FORM},
        )
        assert r.status_code in (401, 403), (path, r.status_code)
    assert (await client.get(f"/v1/events/{ev['id']}", headers=auth(tok))).json()["status"] == (
        "active"
    )


async def test_a_member_cannot_reach_any_event_page(browser, client):
    """Scenario 1: a member authenticates natively but gets no management session, so no event
    page opens for them and nothing they post lands."""
    owner = auth((await otp_login(client, "owner@example.com"))["access_token"])
    ev = await create_event(client, (await otp_login(client, "owner@example.com"))["access_token"])
    member = await otp_login(client, "member@example.com")
    denied = await web_login(browser, "member@example.com")
    assert denied.status_code == 403

    for path in (
        "/admin/events",
        "/admin/events/new",
        f"/admin/events/{ev['id']}",
        f"/admin/events/{ev['id']}/settings",
        f"/admin/events/{ev['id']}/duplicate",
    ):
        r = await browser.get(path)
        assert r.status_code in (303, 401), (path, r.status_code)
        assert "RSAC" not in r.text, path

    # Their native token is still a working member token for the phone, and still not an admin.
    rep = auth(member["access_token"])
    assert (await client.get(f"/v1/events/{ev['id']}", headers=rep)).status_code == 200
    assert (
        await client.patch(f"/v1/events/{ev['id']}", json={"name": "Nope"}, headers=rep)
    ).status_code == 403
    assert (await client.get(f"/v1/events/{ev['id']}", headers=owner)).json()["name"] == "RSAC 2026"


async def test_the_events_tab_is_current_on_nested_event_paths_only(browser, client):
    """Section 4's navigation: the Events tab has to say "you are here" on every event page,
    including the deep ones, and no other tab may claim it at the same time."""
    await _signed_in(browser, client)
    ev = await create_event(client, (await otp_login(client, "owner@example.com"))["access_token"])
    for path in (
        "/admin/events",
        "/admin/events/new",
        f"/admin/events/{ev['id']}",
        f"/admin/events/{ev['id']}/settings",
        f"/admin/events/{ev['id']}/duplicate",
    ):
        page = await browser.get(path)
        assert page.status_code == 200, path
        nav = page.text.split('class="portal-nav"')[1].split("</nav>")[0]
        assert nav.count('aria-current="page"') == 1, (path, nav)
        assert '<a href="/admin/events" aria-current="page">Events</a>' in nav, path

    pages = (("/admin/", "Events"), ("/admin/company", "Company"), ("/admin/team", "Team"))
    for path, tab in pages:
        page = await browser.get(path)
        nav = page.text.split('class="portal-nav"')[1].split("</nav>")[0]
        assert nav.count('aria-current="page"') == 1, path
        assert f'>{tab}</a>' in nav.split('aria-current="page"')[1][:20], (path, nav)


# --- Cost of the list page ------------------------------------------------------------------- #


async def test_the_events_list_does_not_issue_one_query_per_event(browser, client):
    """Section 12 sizes the release at 100 events with a p95 under a second for list pages.
    `events_page` awaits `review_count` once per event in a sequential dict comprehension, so
    the query count and the number of round trips grow linearly with the list.

    The review counts are one grouped query: 5 events and 25 events must cost the same.
    """
    headers = await _signed_in(browser, client)
    tok = (await otp_login(client, "owner@example.com"))["access_token"]

    statements: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    async def cost(add: int, total: int) -> int:
        for i in range(add):
            await create_event(client, tok, name=f"Event {total - add + i:03d}")
        statements.clear()
        sa_event.listen(engine.sync_engine, "before_cursor_execute", record)
        try:
            page = await browser.get("/admin/events")
        finally:
            sa_event.remove(engine.sync_engine, "before_cursor_execute", record)
        assert page.status_code == 200
        assert page.text.count('class="person-name"') == total
        return sum(1 for s in statements if "needs_review" in s)

    small = await cost(5, 5)
    large = await cost(20, 25)
    assert (await client.get("/v1/events", headers=headers)).status_code == 200
    assert small == large, (
        f"review counts cost {small} queries for 5 events and {large} for 25: "
        "one query per row, so a 100-event list is 100 sequential round trips"
    )


async def test_a_mistyped_settings_save_keeps_the_entries_and_the_revision_it_was_built_from(
    browser, client
):
    """PR 4's rule, which the event form copies: a 422 re-render keeps the revision the admin
    submitted, not the database's. Otherwise correcting a typo would quietly upgrade past a
    colleague's save that landed in between and overwrite it."""
    headers = await _signed_in(browser, client)
    ev = await create_event(client, (await otp_login(client, "owner@example.com"))["access_token"])
    page = await browser.get(f"/admin/events/{ev['id']}/settings")

    invalid = await _post(
        browser,
        f"/admin/events/{ev['id']}/settings",
        page,
        expected_revision="1",
        action="save",
        **{**FORM, "name": "Kept Entry", "starts_at": "2027-13-40"},
    )
    assert invalid.status_code == 422, invalid.text
    assert 'value="Kept Entry"' in invalid.text
    assert 'name="expected_revision" value="1"' in invalid.text
    assert (await client.get(f"/v1/events/{ev['id']}", headers=headers)).json()["name"] == (
        "RSAC 2026"
    )

    # A colleague saves while the corrected retry is being typed: the retry conflicts, it does
    # not overwrite, and a stale save with a typo in it reports the conflict first.
    bumped = await client.patch(
        f"/v1/events/{ev['id']}", json={"location": "Hall 7"}, headers=headers
    )
    assert bumped.status_code == 200 and bumped.json()["configuration_revision"] == 2
    retry = await _post(
        browser,
        f"/admin/events/{ev['id']}/settings",
        page,
        expected_revision="1",
        action="save",
        **{**FORM, "name": "Kept Entry"},
    )
    assert retry.status_code == 409, retry.text
    stale_typo = await _post(
        browser,
        f"/admin/events/{ev['id']}/settings",
        page,
        expected_revision="1",
        action="save",
        **{**FORM, "name": "Kept Entry", "starts_at": "2027-13-40"},
    )
    assert stale_typo.status_code == 409, stale_typo.text
    after = (await client.get(f"/v1/events/{ev['id']}", headers=headers)).json()
    assert after["name"] == "RSAC 2026" and after["location"] == "Hall 7"


async def test_the_duplicate_form_validates_its_own_dates_timezone_and_revision(browser, client):
    """The duplicate route re-checks the date order and the time zone itself, because the copy
    takes the source's setup but the admin's dates. Each refusal must keep the form and create
    nothing."""
    headers = await _signed_in(browser, client)
    ev = await create_event(client, (await otp_login(client, "owner@example.com"))["access_token"])
    form = await browser.get(f"/admin/events/{ev['id']}/duplicate")
    path = f"/admin/events/{ev['id']}/duplicate"
    base = {
        "expected_revision": "1",
        "name": "Copy",
        "starts_at": "2028-05-03",
        "ends_at": "",
        "timezone": "America/Los_Angeles",
        "location": "",
        "description": "",
        "campaign_name": "",
    }

    assert (
        await _post(browser, path, form, **{**base, "expected_revision": "not-a-number"})
    ).status_code == 400
    ends_first = await _post(browser, path, form, **{**base, "ends_at": "2028-05-01"})
    assert ends_first.status_code == 422 and "end date" in ends_first.text
    bad_zone = await _post(browser, path, form, **{**base, "timezone": "Mars/Olympus"})
    assert bad_zone.status_code == 422
    assert await _event_count("Copy") == 0

    # A cleared time-zone field means "keep the source's", not "no time zone".
    inherited = await _post(browser, path, form, **{**base, "timezone": ""})
    assert inherited.status_code == 303, inherited.text
    copy_id = inherited.headers["location"].split("/admin/events/")[1].split("?")[0]
    copy = (await client.get(f"/v1/events/{copy_id}", headers=headers)).json()
    assert copy["timezone"] == "America/Los_Angeles" and copy["status"] == "active"
    assert copy["configuration_revision"] == 1  # a copy starts its own revision line


async def test_the_date_order_and_the_leaderboard_switch_are_checked_on_both_forms(
    browser, client
):
    """EVT-1: "The end cannot precede the start" holds on an edit, not only on a create — the
    end date is the field most often corrected after the fact. And an unchecked box is simply
    absent from the POST, so the creating path has to read absence as "off"."""
    headers = await _signed_in(browser, client)
    page = await browser.get("/admin/events/new")
    off = await _post(browser, "/admin/events/new", page, **{**FORM, "leaderboard_enabled": ""})
    assert off.status_code == 303, off.text
    event_id = off.headers["location"].split("/admin/events/")[1].split("?")[0]
    created = (await client.get(f"/v1/events/{event_id}", headers=headers)).json()
    assert created["leaderboard_enabled"] is False

    settings = await browser.get(f"/admin/events/{event_id}/settings")
    backwards = await _post(
        browser,
        f"/admin/events/{event_id}/settings",
        settings,
        expected_revision="1",
        action="save",
        **{**FORM, "starts_at": "2027-05-05", "ends_at": "2027-05-03"},
    )
    assert backwards.status_code == 422 and "before" in backwards.text
    unchanged = (await client.get(f"/v1/events/{event_id}", headers=headers)).json()
    assert unchanged["starts_at"] == "2027-05-03" and unchanged["configuration_revision"] == 1


async def test_a_save_that_lands_after_the_page_loaded_the_event_still_conflicts(browser, client):
    """The handler reads the event for the 404 check, then core locks it. A colleague's write
    that commits between those two reads must still be seen: the locked read refreshes the
    instance instead of returning the copy the handler already holds (spec scenario 4)."""
    from sqlalchemy import update as sa_update

    from app.core import events as configuration

    headers = await _signed_in(browser, client)
    ev = await create_event(client, (await otp_login(client, "owner@example.com"))["access_token"])
    page = await browser.get(f"/admin/events/{ev['id']}/settings")

    original = configuration.lock_event

    async def lock_after_a_colleague_saved(db, event_id, **kwargs):
        # Another connection commits a newer revision after the handler's first read.
        async with SessionLocal() as other:
            await other.execute(
                sa_update(Event).where(Event.id == event_id).values(configuration_revision=7)
            )
            await other.commit()
        return await original(db, event_id, **kwargs)

    configuration.lock_event = lock_after_a_colleague_saved
    try:
        r = await _post(
            browser,
            f"/admin/events/{ev['id']}/settings",
            page,
            expected_revision="1",
            action="save",
            **{**FORM, "name": "Mine"},
        )
    finally:
        configuration.lock_event = original
    assert r.status_code == 409, r.text
    after = (await client.get(f"/v1/events/{ev['id']}", headers=headers)).json()
    assert after["configuration_revision"] == 7 and after["name"] == "RSAC 2026"


# --- AI-4124: human dates and zone names ----------------------------------------------- #


def test_every_selectable_zone_reads_as_words_on_any_day():
    """The event form offers every zone in the database (`_TIMEZONES`), so the zone label and
    the counts time must render for all of them, in summer and winter, without an IANA id."""
    from datetime import UTC, date, datetime

    from app.web.app import _TIMEZONES, _human_time, _zone_name

    assert len(_TIMEZONES) > 300
    for zone in _TIMEZONES:
        for day in (date(2027, 1, 15), date(2027, 7, 15)):
            label = _zone_name(zone, day)
            assert label and "_" not in label and "/" not in label, (zone, label)
        moment = _human_time(datetime(2027, 7, 15, 17, 30, tzinfo=UTC), zone)
        assert "_" not in moment and "/" not in moment, (zone, moment)


def test_zone_names_follow_daylight_time_and_deep_ids():
    from datetime import date

    from app.web.app import _zone_name

    assert _zone_name("America/Los_Angeles", date(2027, 7, 1)) == "Los Angeles time (PDT)"
    assert _zone_name("Europe/London", date(2027, 1, 1)) == "London time (GMT)"
    assert _zone_name("Europe/London", date(2027, 7, 1)) == "London time (BST)"
    assert _zone_name("America/Argentina/Buenos_Aires", date(2027, 7, 1)).startswith(
        "Buenos Aires time ("
    )
    assert _zone_name("Etc/UTC", date(2027, 7, 1)) == "UTC"


def test_the_counts_time_is_on_a_12_hour_clock_in_the_event_zone():
    from datetime import UTC, datetime

    from app.web.app import _human_time

    zone = "America/Los_Angeles"
    at = lambda h, m=0: datetime(2027, 5, 4, h, m, tzinfo=UTC)  # noqa: E731
    assert _human_time(at(7), zone) == "May 4, 2027, 12:00 AM Los Angeles time (PDT)"
    assert _human_time(at(19), zone) == "May 4, 2027, 12:00 PM Los Angeles time (PDT)"
    assert _human_time(at(16, 5), zone) == "May 4, 2027, 9:05 AM Los Angeles time (PDT)"
    # The calendar day is the event's, not UTC's.
    assert _human_time(at(3), zone) == "May 3, 2027, 8:00 PM Los Angeles time (PDT)"


async def test_the_events_flash_shows_only_its_known_outcomes(browser):
    await web_login(browser, "owner@example.com")
    for value in ("1", "saved", "archived ", "<b>pwned</b>", "Event archived."):
        page = await browser.get("/admin/events", params={"saved": value})
        assert page.status_code == 200
        assert 'role="status"' not in page.text, value
        assert "pwned" not in page.text
    page = await browser.get("/admin/events?saved=restored")
    assert 'role="status">Event restored.</p>' in page.text


async def test_a_stale_archive_or_restore_does_not_arm_the_unsaved_warning(browser, client):
    """AI-4124: a refused Archive (or Restore) re-renders the settings form with the current
    values, not entries the admin typed, so leaving that page must not ask first."""
    headers = await _signed_in(browser, client)
    ev = await create_event(client, (await otp_login(client, "owner@example.com"))["access_token"])
    page = await browser.get(f"/admin/events/{ev['id']}/settings")
    stale = page.text.split('name="expected_revision" value="')[1].split('"')[0]
    renamed = await client.patch(
        f"/v1/events/{ev['id']}", json={"name": "Colleague Conference"}, headers=headers
    )
    assert renamed.status_code == 200, renamed.text
    for action in ("archive", "restore"):
        r = await _post(
            browser,
            f"/admin/events/{ev['id']}/settings",
            page,
            expected_revision=stale,
            action=action,
        )
        assert r.status_code == 409, (action, r.status_code)
        assert 'data-warn-unsaved=""' in r.text, action
        assert 'data-warn-unsaved="dirty"' not in r.text, action
    # A stale Save still holds the admin's entries, so it stays armed.
    r = await _post(
        browser,
        f"/admin/events/{ev['id']}/settings",
        page,
        expected_revision=stale,
        action="save",
        **FORM,
    )
    assert r.status_code == 409 and 'data-warn-unsaved="dirty"' in r.text
