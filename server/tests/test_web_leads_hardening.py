"""Pressure on the portal lead pages (spec LEAD-1 / EXP-1, PR 10).

Companion to tests/test_web_leads.py. That file walks the workflows; this one submits the
forms the way a broken client, a hostile page, or an unusual event configuration would: a
demoted administrator, a forged origin, repeated and unknown control names, an event with more
questions than the form parser allows, attendee text that looks like markup, capture dates in a
zone whose midnight disappears, and an export compared against the Marketo column contract.
"""

import csv
import io
import json
import logging
import uuid
from datetime import datetime
from html.parser import HTMLParser
from urllib.parse import urlencode

import pytest
from sqlalchemy import select, update

from app.database import SessionLocal
from app.models import AdminActivity, CaptureImage, Lead, User
from app.web.security import RedactAdminQuery
from tests.helpers import auth, create_event, otp_login
from tests.test_web_auth import ORIGIN, csrf, web_login
from tests.test_web_auth import browser as browser  # noqa: PLC0414 — reused fixture

# The live-event Marketo template order (docs/M4_EXPORT.md §20). Pinned independently of
# app.core.export so a reorder cannot pass by editing the constant it is compared to.
MARKETO_COLUMNS = [
    "First Name", "Last Name", "Email", "Job Title", "Company", "Phone", "Mobile",
    "Country", "State", "Campaign Member Status", "List Upload Opt-In", "Conference Notes",
]
FORM_TYPE = {"Content-Type": "application/x-www-form-urlencoded"}


class RenderedForm(HTMLParser):
    """The name/value pairs a browser would submit for one form on the page, so a test can
    post exactly what the portal rendered instead of a hand-built approximation."""

    def __init__(self, html: str, action: str):
        super().__init__()
        self.action = action
        self.pairs: list[tuple[str, str]] = []
        self._inside = False
        self._textarea: str | None = None
        self._select: str | None = None
        self._select_options: list[str] = []
        self._select_chosen: str | None = None
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "form":
            self._inside = a.get("action") == self.action
            return
        if not self._inside:
            return
        if tag == "input" and a.get("name"):
            kind = a.get("type", "text")
            if kind in ("submit", "button"):
                return
            if kind in ("checkbox", "radio"):
                if "checked" in a:
                    self.pairs.append((a["name"], a.get("value", "on")))
            else:
                self.pairs.append((a["name"], a.get("value", "")))
        elif tag == "textarea" and a.get("name"):
            self._textarea, self._pending = a["name"], ""
        elif tag == "select" and a.get("name"):
            self._select, self._select_options, self._select_chosen = a["name"], [], None
        elif tag == "option" and self._select is not None:
            value = a.get("value", "")
            self._select_options.append(value)
            if "selected" in a:
                self._select_chosen = value

    def handle_data(self, data):
        if self._textarea is not None:
            self._pending += data

    def handle_endtag(self, tag):
        if tag == "form":
            self._inside = False
        elif tag == "textarea" and self._textarea is not None:
            self.pairs.append((self._textarea, self._pending))
            self._textarea = None
        elif tag == "select" and self._select is not None:
            # A browser submits the first option when none is marked selected.
            chosen = self._select_chosen
            if chosen is None and self._select_options:
                chosen = self._select_options[0]
            if chosen is not None:
                self.pairs.append((self._select, chosen))
            self._select = None


async def _setup(browser, client):
    token = (await otp_login(client, "owner@example.com"))["access_token"]
    headers = auth(token)
    event_id = (await create_event(client, token))["id"]
    await web_login(browser, "owner@example.com")
    return headers, event_id


async def _ingest(client, headers, event_id, captured_at="2026-05-04T10:00:00-07:00", **fields):
    key = str(uuid.uuid4())
    body = {"client_uuid": key, "captured_at": captured_at, "source_type": "manual", **fields}
    response = await client.post(
        f"/v1/events/{event_id}/leads", json=body, headers={**headers, "Idempotency-Key": key}
    )
    assert response.status_code in (200, 201), response.text
    return response.json()


async def _question(client, headers, event_id, key, **over):
    body = {"key": key, "label": key.replace("_", " ").title(), "field_type": "text", **over}
    response = await client.post(
        f"/v1/events/{event_id}/custom-fields", json=body, headers=headers
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _post(browser, path, page, **data):
    return await browser.post(
        path, headers={"Origin": ORIGIN}, data={"csrf_token": csrf(page), **data}
    )


async def _submit(browser, path, pairs):
    return await browser.post(
        path, headers={"Origin": ORIGIN, **FORM_TYPE}, content=urlencode(pairs)
    )


async def _detail_form(browser, lead_id) -> list[tuple[str, str]]:
    page = await browser.get(f"/admin/leads/{lead_id}")
    assert page.status_code == 200, page.text
    return RenderedForm(page.text, f"/admin/leads/{lead_id}").pairs


# --- access ---------------------------------------------------------------------------- #


async def test_every_lead_route_refuses_a_session_whose_admin_was_demoted(browser, client):
    """A live management session stops working the moment the account loses the role — on the
    list, the detail page, the photo download, the export page, and every POST."""
    headers, event_id = await _setup(browser, client)
    lead = await _ingest(client, headers, event_id, email="ada@example.com", company="Analytical")
    created = await client.post(
        "/v1/users", json={"email": "second@example.com", "role": "admin"}, headers=headers
    )
    assert created.status_code == 201, created.text
    await otp_login(client, "second@example.com")
    assert (await web_login(browser, "second@example.com")).status_code == 303
    page = await browser.get(f"/admin/leads/{lead['id']}")
    assert page.status_code == 200
    token = csrf(page)
    async with SessionLocal() as db:
        await db.execute(
            update(User).where(User.email == "second@example.com").values(role="member")
        )
        await db.commit()
    for path in (
        f"/admin/events/{event_id}/leads",
        f"/admin/leads/{lead['id']}",
        f"/admin/leads/{lead['id']}/photo",
        f"/admin/events/{event_id}/export",
    ):
        response = await browser.get(path)
        assert response.status_code == 403, (path, response.status_code)
        assert "ada@example.com" not in response.text and "Analytical" not in response.text
    for path, extra in (
        (f"/admin/leads/{lead['id']}", {}),
        (f"/admin/leads/{lead['id']}/delete", {"confirm": "1"}),
        (f"/admin/events/{event_id}/export", {"format": "csv"}),
        (f"/admin/events/{event_id}/leads/search", {"q": "Analytical"}),
    ):
        response = await browser.post(
            path, headers={"Origin": ORIGIN}, data={"csrf_token": token, **extra}
        )
        assert response.status_code == 403, (path, response.status_code)
        assert "ada@example.com" not in response.text
    assert (await client.get(f"/v1/leads/{lead['id']}", headers=headers)).status_code == 200


@pytest.mark.parametrize(
    "attack",
    ["no_origin", "foreign_origin", "cross_site_fetch", "wrong_token", "wrong_content_type"],
)
async def test_every_lead_form_refuses_a_request_another_site_could_make(
    browser, client, attack
):
    headers, event_id = await _setup(browser, client)
    lead = await _ingest(client, headers, event_id, email="ada@example.com", company="Analytical")
    page = await browser.get(f"/admin/leads/{lead['id']}")
    token = csrf(page)
    request = {
        "no_origin": ({}, token, FORM_TYPE),
        "foreign_origin": ({"Origin": "https://evil.example"}, token, FORM_TYPE),
        "cross_site_fetch": ({"Origin": ORIGIN, "Sec-Fetch-Site": "cross-site"}, token, FORM_TYPE),
        "wrong_token": ({"Origin": ORIGIN}, "forged", FORM_TYPE),
        "wrong_content_type": ({"Origin": ORIGIN}, token, {"Content-Type": "application/json"}),
    }[attack]
    extra_headers, sent_token, content_type = request
    for path, extra in (
        (
            f"/admin/leads/{lead['id']}",
            {"company": "Rewritten", "expected_updated_at": lead["updated_at"]},
        ),
        (f"/admin/leads/{lead['id']}/delete", {"confirm": "1"}),
        (f"/admin/events/{event_id}/export", {"format": "csv"}),
        (f"/admin/events/{event_id}/leads/search", {"q": "Analytical"}),
    ):
        response = await browser.post(
            path,
            headers={**extra_headers, **content_type},
            content=urlencode({"csrf_token": sent_token, **extra}),
        )
        assert response.status_code in (403, 422), (attack, path, response.status_code)
    after = (await client.get(f"/v1/leads/{lead['id']}", headers=headers)).json()
    assert after["company"] == "Analytical" and after["updated_at"] == lead["updated_at"]


async def test_delete_is_post_only_and_confirms_before_it_fences_the_photo(browser, client):
    headers, event_id = await _setup(browser, client)
    lead = await _ingest(client, headers, event_id, email="ada@example.com", first_name="Ada")
    async with SessionLocal() as db:
        await db.execute(
            update(Lead)
            .where(Lead.id == uuid.UUID(lead["id"]))
            .values(image_object_key="owner/badge.jpg")
        )
        await db.commit()
    assert (await browser.get(f"/admin/leads/{lead['id']}/delete")).status_code == 405
    page = await browser.get(f"/admin/leads/{lead['id']}")
    unconfirmed = await _post(browser, f"/admin/leads/{lead['id']}/delete", page)
    assert unconfirmed.status_code == 200 and "Delete this lead?" in unconfirmed.text
    assert (await client.get(f"/v1/leads/{lead['id']}", headers=headers)).status_code == 200
    # The confirmation page's own form is the only thing that carries confirm=1.
    confirm_pairs = RenderedForm(unconfirmed.text, f"/admin/leads/{lead['id']}/delete").pairs
    assert ("confirm", "1") in confirm_pairs
    done = await _submit(browser, f"/admin/leads/{lead['id']}/delete", confirm_pairs)
    assert done.status_code == 303, done.text
    assert (await client.get(f"/v1/leads/{lead['id']}", headers=headers)).status_code == 404
    async with SessionLocal() as db:
        row = (
            await db.execute(select(AdminActivity).where(AdminActivity.action == "lead.deleted"))
        ).scalar_one()
        assert row.counts == {"photos_scheduled_for_deletion": 1}
        image = (
            await db.execute(
                select(CaptureImage).where(CaptureImage.object_key == "owner/badge.jpg")
            )
        ).scalar_one()
        # Fenced past the signed PUT's expiry, so a late upload cannot recreate the object.
        assert image.delete_after >= image.upload_expires_at


# --- the correction form --------------------------------------------------------------- #


async def test_the_correction_form_the_page_renders_can_always_be_saved(browser, client):
    """Nothing caps how many lead questions an event may hold, so the portal can render a form
    with more controls than its own parser accepts. An admin must never be locked out of
    correcting a lead by a configuration the portal itself allowed."""
    headers, event_id = await _setup(browser, client)
    lead = await _ingest(client, headers, event_id, email="ada@example.com")
    for i in range(40):
        await _question(client, headers, event_id, f"question_{i:02d}")
    # The 41st is refused: the cap keeps the capture form and this form usable.
    too_many = await client.post(
        f"/v1/events/{event_id}/custom-fields",
        json={"key": "question_40", "label": "Question 40", "field_type": "text"},
        headers=headers,
    )
    assert too_many.status_code == 422 and "at most 40 active questions" in too_many.text
    pairs = await _detail_form(browser, lead["id"])
    response = await _submit(browser, f"/admin/leads/{lead['id']}", pairs)
    assert response.status_code == 303, (
        f"{len(pairs)} rendered controls were refused with {response.status_code}"
    )


async def test_repeated_and_unknown_names_in_the_correction_form_cannot_smuggle_a_value(
    browser, client
):
    """The multi-entry form no longer rejects repeated names (checkbox groups need them), so a
    repeated scalar must resolve deterministically and a name the form never rendered must be
    ignored rather than written to the row."""
    headers, event_id = await _setup(browser, client)
    lead = await _ingest(
        client, headers, event_id, email="ada@example.com", company="Analytical", last_name="L"
    )
    pairs = await _detail_form(browser, lead["id"])
    extra = [
        ("company", "Second"),  # repeated scalar: the last value wins, like a browser's own form
        ("dedup_state", "duplicate"),
        ("scorable", "false"),
        ("captured_by", str(uuid.uuid4())),
        ("event_id", str(uuid.uuid4())),
        ("edited_fields", '["email"]'),
    ]
    response = await _submit(browser, f"/admin/leads/{lead['id']}", pairs + extra)
    assert response.status_code == 303, response.text
    after = (await client.get(f"/v1/leads/{lead['id']}", headers=headers)).json()
    assert after["company"] == "Second"
    async with SessionLocal() as db:
        row = (
            await db.execute(select(Lead).where(Lead.id == uuid.UUID(lead["id"])))
        ).scalar_one()
        assert row.dedup_state == "primary"
        assert row.scorable is True
        assert str(row.event_id) == event_id
        assert set(row.edited_fields) == {"company"}


async def test_an_answer_longer_than_the_form_limit_survives_an_unrelated_edit(browser, client):
    """A phone (or the API) may store an answer longer than the portal's text control allows.
    Correcting the lead's notes must not silently shorten the attendee's answer."""
    headers, event_id = await _setup(browser, client)
    question = await _question(client, headers, event_id, "long_answer")
    long_answer = "y" * 9000
    lead = await _ingest(
        client,
        headers,
        event_id,
        email="ada@example.com",
        custom_values=[{"field_id": question["id"], "key": "long_answer", "value": long_answer}],
    )
    assert lead["custom_values"][0]["value"] == long_answer
    pairs = await _detail_form(browser, lead["id"])
    pairs = [(name, "Spoke at the booth" if name == "notes" else value) for name, value in pairs]
    response = await _submit(browser, f"/admin/leads/{lead['id']}", pairs)
    assert response.status_code in (200, 303, 409, 422), response.text
    after = (await client.get(f"/v1/leads/{lead['id']}", headers=headers)).json()
    stored = {cv["key"]: cv["value"] for cv in after["custom_values"]}
    assert stored["long_answer"] == long_answer, (
        f"the answer was rewritten to {len(stored['long_answer'])} characters by an edit that "
        "only touched the notes"
    )


async def test_a_save_that_changes_nothing_is_not_a_correction(browser, client):
    headers, event_id = await _setup(browser, client)
    lead = await _ingest(
        client, headers, event_id, email="ada@example.com", last_name="L", company="C"
    )
    await client.patch(f"/v1/leads/{lead['id']}", json={"notes": "from the booth"}, headers=headers)
    edited = (await client.get(f"/v1/leads/{lead['id']}", headers=headers)).json()
    async with SessionLocal() as db:
        before = len(
            (
                await db.execute(
                    select(AdminActivity).where(AdminActivity.action == "lead.corrected")
                )
            )
            .scalars()
            .all()
        )
    pairs = await _detail_form(browser, lead["id"])
    assert (await _submit(browser, f"/admin/leads/{lead['id']}", pairs)).status_code == 303
    after = (await client.get(f"/v1/leads/{lead['id']}", headers=headers)).json()
    assert after["updated_at"] == edited["updated_at"]
    async with SessionLocal() as db:
        rows = (
            (
                await db.execute(
                    select(AdminActivity).where(AdminActivity.action == "lead.corrected")
                )
            )
            .scalars()
            .all()
        )
        assert len(rows) == before  # the booth edit above is recorded; the no-op save is not


async def _pending_photo_lead(browser, client, monkeypatch):
    from tests.test_extraction import _ingest_photo, _patch_storage, _use_stub

    _use_stub(monkeypatch)
    _patch_storage(monkeypatch, b"canned badge")
    headers, event_id = await _setup(browser, client)
    token = headers["Authorization"].split(" ", 1)[1]
    lead_id, key = await _ingest_photo(client, token, event_id)
    return headers, token, lead_id, key


async def _corrections_of(lead_id) -> int:
    async with SessionLocal() as db:
        return len(
            (
                await db.execute(
                    select(AdminActivity).where(
                        AdminActivity.action == "lead.corrected",
                        AdminActivity.target_id == uuid.UUID(lead_id),
                    )
                )
            )
            .scalars()
            .all()
        )


async def test_an_unchanged_portal_save_of_a_pending_photo_lead_claims_nothing(
    browser, client, monkeypatch
):
    """#103 lets an explicit clear claim an empty photo-lead field. The portal form submits
    every field, blanks included, so a blank it merely rendered must not count as a clear:
    the save stays a no-op and the extraction still fills every empty field."""
    from tests.test_extraction import _run_worker

    headers, token, lead_id, key = await _pending_photo_lead(browser, client, monkeypatch)
    before = (await client.get(f"/v1/leads/{lead_id}", headers=headers)).json()
    pairs = await _detail_form(browser, lead_id)
    assert dict(pairs).get("company") == ""
    assert (await _submit(browser, f"/admin/leads/{lead_id}", pairs)).status_code == 303
    after = (await client.get(f"/v1/leads/{lead_id}", headers=headers)).json()
    assert after["updated_at"] == before["updated_at"]
    assert after["updated_by"] is None
    assert await _corrections_of(lead_id) == 0
    await _run_worker(client, token, lead_id, key)
    lead = (await client.get(f"/v1/leads/{lead_id}", headers=headers)).json()
    assert lead["company"] == "Analytical Engines"
    assert lead["email"] == "ada@analyticalengines.example"


async def test_a_portal_notes_edit_on_a_pending_photo_lead_leaves_blanks_to_extraction(
    browser, client, monkeypatch
):
    from tests.test_extraction import _run_worker

    headers, token, lead_id, key = await _pending_photo_lead(browser, client, monkeypatch)
    pairs = await _detail_form(browser, lead_id)
    pairs = [(n, "Spoke at the booth" if n == "notes" else v) for n, v in pairs]
    assert (await _submit(browser, f"/admin/leads/{lead_id}", pairs)).status_code == 303
    assert await _corrections_of(lead_id) == 1
    await _run_worker(client, token, lead_id, key)
    lead = (await client.get(f"/v1/leads/{lead_id}", headers=headers)).json()
    assert lead["notes"] == "Spoke at the booth"
    assert lead["company"] == "Analytical Engines"
    assert lead["job_title"] == "Chief Mathematician"


@pytest.mark.parametrize(
    "field_type,options,submitted,stored",
    [
        ("text", None, "Analytical Engines", "Analytical Engines"),
        ("number", None, "12000", 12000),
        ("number", None, "1.5", 1.5),
        ("number", None, "-0", 0),
        ("boolean", None, "yes", True),
        ("boolean", None, "no", False),
        ("single_select", ["Platform", "Pricing"], "Pricing", "Pricing"),
    ],
)
async def test_each_question_type_is_coerced_the_way_the_phone_stores_it(
    browser, client, field_type, options, submitted, stored
):
    headers, event_id = await _setup(browser, client)
    body = {"field_type": field_type}
    if options:
        body["options"] = options
    question = await _question(client, headers, event_id, "answer", **body)
    lead = await _ingest(client, headers, event_id, email="ada@example.com")
    pairs = await _detail_form(browser, lead["id"])
    pairs = [(n, v) for n, v in pairs if n != f"cf_{question['id']}"]
    pairs.append((f"cf_{question['id']}", submitted))
    response = await _submit(browser, f"/admin/leads/{lead['id']}", pairs)
    assert response.status_code == 303, response.text
    after = (await client.get(f"/v1/leads/{lead['id']}", headers=headers)).json()
    assert after["custom_values"][0]["value"] == stored
    assert type(after["custom_values"][0]["value"]) is type(stored)


async def test_an_answer_is_cleared_by_emptying_its_control(browser, client):
    headers, event_id = await _setup(browser, client)
    question = await _question(client, headers, event_id, "interest")
    lead = await _ingest(
        client,
        headers,
        event_id,
        email="ada@example.com",
        custom_values=[{"field_id": question["id"], "key": "interest", "value": "Platform"}],
    )
    pairs = await _detail_form(browser, lead["id"])
    assert (f"cf_{question['id']}", "Platform") in pairs
    pairs = [(n, "" if n == f"cf_{question['id']}" else v) for n, v in pairs]
    assert (await _submit(browser, f"/admin/leads/{lead['id']}", pairs)).status_code == 303
    after = (await client.get(f"/v1/leads/{lead['id']}", headers=headers)).json()
    assert after["custom_values"] == []


# --- rendering ------------------------------------------------------------------------- #


PAYLOADS = (
    "<script>alert(1)</script>",
    '"><img src=x onerror=alert(1)>',
    "</textarea><b>stolen</b>",
    "<svg onload=alert(1)>",
    "</textarea></form><script>steal()</script>",
)


async def test_attendee_text_that_looks_like_markup_is_escaped_everywhere(browser, client):
    """Lead fields are attendee- and OCR-controlled. Nothing an attendee typed may close a
    control or open a script on the list, the detail form, the delete confirmation, the search
    echo, or the conflict panel."""
    headers, event_id = await _setup(browser, client)
    lead = await _ingest(
        client,
        headers,
        event_id,
        email="ada@example.com",
        first_name=PAYLOADS[0],
        last_name=PAYLOADS[1],
        company=PAYLOADS[2],
        job_title=PAYLOADS[3],
        notes=PAYLOADS[4],
    )
    detail = await browser.get(f"/admin/leads/{lead['id']}")
    search = await _post(
        browser, f"/admin/events/{event_id}/leads/search", detail, q=PAYLOADS[0]
    )
    pages = {
        "list": await browser.get(f"/admin/events/{event_id}/leads"),
        "detail": detail,
        "confirm": await _post(browser, f"/admin/leads/{lead['id']}/delete", detail),
        "search_echo": await browser.get(search.headers["location"]),
    }
    for name, response in pages.items():
        assert response.status_code == 200, (name, response.status_code)
        for payload in PAYLOADS:
            assert payload not in response.text, (name, payload)
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in detail.text
    assert "&lt;/textarea&gt;&lt;/form&gt;" in detail.text  # the notes textarea stays closed
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in pages["list"].text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in pages["search_echo"].text
    # The conflict panel renders the other writer's values; check that path too.
    await client.patch(
        f"/v1/leads/{lead['id']}", json={"company": "<b>Elsewhere</b>"}, headers=headers
    )
    stale = await _submit(
        browser,
        f"/admin/leads/{lead['id']}",
        RenderedForm(detail.text, f"/admin/leads/{lead['id']}").pairs,
    )
    assert stale.status_code == 409
    assert "<b>Elsewhere</b>" not in stale.text and "&lt;b&gt;Elsewhere" in stale.text


# --- search, filters, paging ----------------------------------------------------------- #


async def test_the_search_term_never_reaches_a_url_a_redirect_or_the_access_log(browser, client):
    headers, event_id = await _setup(browser, client)
    term = "Analytical"
    for i in range(4):
        await _ingest(client, headers, event_id, email=f"a{i}@example.com", company=term)
    await _ingest(client, headers, event_id, email="other@example.com", company="Globex")
    page = await browser.get(f"/admin/events/{event_id}/leads?review=all&limit=2")
    search = await _post(
        browser,
        f"/admin/events/{event_id}/leads/search",
        page,
        q=term,
        review="all",
        limit="2",
    )
    assert search.status_code == 303
    location = search.headers["location"]
    assert term not in location and location.endswith("/leads?review=all&limit=2")
    listed = await browser.get(location)
    assert "Showing 2 of 4 matching leads" in listed.text
    assert "other@example.com" not in listed.text
    # The next-page link carries the cursor and the filters, never the term.
    marker = 'rel="next"'
    assert marker in listed.text
    import html as html_module

    next_url = html_module.unescape(
        listed.text.split(marker)[0].rsplit('href="', 1)[1].split('"')[0]
    )
    assert term not in next_url and "cursor=" in next_url
    second = await browser.get(next_url)
    assert "of 4 matching leads" in second.text and "other@example.com" not in second.text
    # Uvicorn's access log keeps the path and drops every portal query string.
    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        '%s "%s %s HTTP/%s" %d',
        ("client", "GET", next_url, "1.1", 200),
        None,
    )
    assert RedactAdminQuery().filter(record)
    assert "cursor=" not in record.getMessage() and term not in record.getMessage()
    assert f"/admin/events/{event_id}/leads" in record.getMessage()


async def test_capture_dates_are_read_in_a_zone_whose_midnight_disappears(browser, client):
    """Havana jumps 00:00 -> 01:00 on 2026-03-08, so that calendar day has no midnight. The
    range boundaries must still fall on the first and last real instant of the local day."""
    token = (await otp_login(client, "owner@example.com"))["access_token"]
    headers = auth(token)
    event_id = (
        await client.post(
            "/v1/events",
            json={"name": "Havana", "timezone": "America/Havana", "starts_at": "2026-03-07"},
            headers=headers,
        )
    ).json()["id"]
    await web_login(browser, "owner@example.com")
    # 04:59Z is 23:59 on 7 March (EST); 05:01Z is 01:01 on 8 March (EDT, the first real minute).
    for stamp, address in (("04:59", "a@x.com"), ("05:01", "b@x.com")):
        await _ingest(
            client, headers, event_id, captured_at=f"2026-03-08T{stamp}:00+00:00", email=address
        )
    before = await browser.get(f"/admin/events/{event_id}/leads?to=2026-03-07")
    assert "1 of 1 matching" in before.text
    assert "a@x.com" in before.text and "b@x.com" not in before.text
    after = await browser.get(f"/admin/events/{event_id}/leads?from=2026-03-08")
    assert "1 of 1 matching" in after.text
    assert "b@x.com" in after.text and "a@x.com" not in after.text
    both = await browser.get(f"/admin/events/{event_id}/leads?from=2026-03-07&to=2026-03-08")
    assert "2 of 2 matching" in both.text


@pytest.mark.parametrize(
    "query,expected",
    [
        ("?from=&to=&captured_by=&source=", 200),
        ("?limit=0", 200),
        ("?limit=-5", 200),
        ("?limit=100", 200),
        ("?hot=yes", 422),  # only "1" turns the filter on; anything else is refused
        ("?limit=1e3", 422),
        ("?limit=", 422),
        ("?from=2026-02-30", 422),
        ("?from=99999-01-01", 422),
        ("?from=05/05/2026", 422),
        ("?review=maybe", 422),
        ("?source=fax", 422),
        ("?show=everything", 422),
        ("?captured_by=not-a-uuid", 422),
    ],
)
async def test_filter_values_the_form_can_never_produce_are_answered_not_crashed(
    browser, client, query, expected
):
    headers, event_id = await _setup(browser, client)
    await _ingest(client, headers, event_id, email="ada@example.com")
    response = await browser.get(f"/admin/events/{event_id}/leads{query}")
    assert response.status_code == expected, (query, response.status_code)
    assert response.status_code != 500


async def test_a_capturer_who_never_captured_here_gives_an_empty_list_not_an_error(
    browser, client
):
    headers, event_id = await _setup(browser, client)
    await _ingest(client, headers, event_id, email="ada@example.com")
    stranger = (
        await client.post(
            "/v1/users", json={"email": "stranger@example.com", "role": "member"}, headers=headers
        )
    ).json()["id"]
    response = await browser.get(f"/admin/events/{event_id}/leads?captured_by={stranger}")
    assert response.status_code == 200
    assert "0 of 0 matching" in response.text and "ada@example.com" not in response.text
    assert "No leads match these filters." in response.text
    # Someone who has no account at all is the same answer, not a 404 or a 500.
    unknown = await browser.get(f"/admin/events/{event_id}/leads?captured_by={uuid.uuid4()}")
    assert unknown.status_code == 200 and "0 of 0 matching" in unknown.text


# --- export ---------------------------------------------------------------------------- #


async def test_the_portal_export_is_the_marketo_contract_byte_for_byte(browser, client):
    headers, event_id = await _setup(browser, client)
    question = await _question(client, headers, event_id, "campaign")
    await _ingest(
        client,
        headers,
        event_id,
        email="jane@acme.com",
        first_name="Jane",
        last_name="Doe",
        company="Acme, Inc.",
        job_title="Senior Engineer",
        phone_raw="(415) 555-0100",
        country="United States",
        linkedin_url="https://linkedin.com/in/janedoe",
        notes='Wants "a demo", follow up',
        hot_flag=True,
        opted_in=True,
        custom_values=[{"field_id": question["id"], "key": "campaign", "value": "RSAC"}],
    )
    await _ingest(client, headers, event_id, first_name="Grace", last_name="Hopper", company="USN")
    page = await browser.get(f"/admin/events/{event_id}/export")
    portal_csv = await _post(browser, f"/admin/events/{event_id}/export", page, format="csv")
    api_csv = await client.get(f"/v1/events/{event_id}/export?format=csv", headers=headers)
    assert portal_csv.status_code == 200 and api_csv.status_code == 200
    assert portal_csv.content == api_csv.content
    reader = csv.reader(io.StringIO(portal_csv.content.decode()))
    assert next(reader) == MARKETO_COLUMNS
    rows = list(csv.DictReader(io.StringIO(portal_csv.content.decode())))
    assert [r["Email"] for r in rows] == ["jane@acme.com"]  # the email-less lead is CSV-excluded
    assert rows[0]["Conference Notes"] == (
        'Notes: Wants "a demo", follow up; LinkedIn: https://linkedin.com/in/janedoe; '
        "campaign: RSAC; Hot lead: yes"
    )
    assert rows[0]["List Upload Opt-In"] == "Yes"
    assert rows[0]["Campaign Member Status"] == ""
    for response in (portal_csv, api_csv):
        assert response.headers["x-export-rows"] == "1"
        assert response.headers["x-export-leads"] == "2"
        assert "no-store" in response.headers["cache-control"]
        datetime.fromisoformat(response.headers["x-export-generated-at"])
    assert portal_csv.headers["x-content-type-options"] == "nosniff"
    portal_json = await _post(browser, f"/admin/events/{event_id}/export", page, format="json")
    api_json = await client.get(f"/v1/events/{event_id}/export?format=json", headers=headers)
    assert json.loads(portal_json.content) == api_json.json()
    assert json.loads(portal_json.content)["count"] == 2
    async with SessionLocal() as db:
        rows = (
            (
                await db.execute(
                    select(AdminActivity).where(AdminActivity.action.like("export.%"))
                )
            )
            .scalars()
            .all()
        )
        assert len(rows) == 4
        csv_counts = [r.counts for r in rows if r.action == "export.csv_generated"]
        assert csv_counts == [{"leads": 2, "rows": 1}, {"leads": 2, "rows": 1}]
        assert [r.counts for r in rows if r.action == "export.json_generated"] == [
            {"leads": 2},
            {"leads": 2},
        ]


async def test_the_export_page_counts_match_what_the_files_actually_contain(browser, client):
    headers, event_id = await _setup(browser, client)
    await _ingest(client, headers, event_id, email="with@example.com", last_name="A", company="A")
    await _ingest(client, headers, event_id, first_name="No", last_name="Email", company="B")
    page = await browser.get(f"/admin/events/{event_id}/export")
    assert page.status_code == 200
    counts = {
        label: int(page.text.split(label)[1].split("<dd>")[1].split("</dd>")[0])
        for label in (
            "Primary leads",
            "Rows in the CSV (leads with an email)",
            "Left out of the CSV (no email)",
            "Duplicate records (never exported)",
            "Still needing review (exported anyway)",
        )
    }
    exported = await _post(browser, f"/admin/events/{event_id}/export", page, format="csv")
    body = list(csv.DictReader(io.StringIO(exported.content.decode())))
    assert counts["Primary leads"] == int(exported.headers["x-export-leads"])
    assert counts["Rows in the CSV (leads with an email)"] == len(body)
    assert len(body) == int(exported.headers["x-export-rows"])
    assert counts["Left out of the CSV (no email)"] == counts["Primary leads"] - len(body)


async def test_an_event_with_no_leads_exports_an_empty_file_not_an_error(browser, client):
    _, event_id = await _setup(browser, client)
    page = await browser.get(f"/admin/events/{event_id}/export")
    assert "<dd>0</dd>" in page.text
    empty_csv = await _post(browser, f"/admin/events/{event_id}/export", page, format="csv")
    assert empty_csv.status_code == 200 and empty_csv.headers["x-export-rows"] == "0"
    assert list(csv.reader(io.StringIO(empty_csv.content.decode()))) == [MARKETO_COLUMNS]
    empty_json = await _post(browser, f"/admin/events/{event_id}/export", page, format="json")
    assert json.loads(empty_json.content)["leads"] == []
    for bad in ("xlsx", "", "CSV", "csv,json"):
        response = await _post(browser, f"/admin/events/{event_id}/export", page, format=bad)
        assert response.status_code == 422, bad


# --- history --------------------------------------------------------------------------- #


async def test_no_attendee_value_ever_reaches_the_activity_history(browser, client):
    """Corrections, deletions, and exports all write history. Nothing an attendee typed or a
    badge carried may appear in any column of any row (spec AUDIT-1)."""
    headers, event_id = await _setup(browser, client)
    question = await _question(client, headers, event_id, "interest")
    secrets = [
        "ada@example.com",
        "Lovelace",
        "Analytical Engines",
        "Wants a private demo",
        "+1 415 555 0100",
        "https://linkedin.com/in/ada",
        "Platform",
    ]
    lead = await _ingest(
        client,
        headers,
        event_id,
        email=secrets[0],
        first_name="Ada",
        last_name=secrets[1],
        company=secrets[2],
        notes=secrets[3],
        phone_raw=secrets[4],
        linkedin_url=secrets[5],
        custom_values=[{"field_id": question["id"], "key": "interest", "value": secrets[6]}],
    )
    pairs = await _detail_form(browser, lead["id"])
    pairs = [(n, "Wants a public demo" if n == "notes" else v) for n, v in pairs]
    assert (await _submit(browser, f"/admin/leads/{lead['id']}", pairs)).status_code == 303
    page = await browser.get(f"/admin/events/{event_id}/export")
    assert (
        await _post(browser, f"/admin/events/{event_id}/export", page, format="json")
    ).status_code == 200
    detail = await browser.get(f"/admin/leads/{lead['id']}")
    confirm = await _post(browser, f"/admin/leads/{lead['id']}/delete", detail)
    confirm_pairs = RenderedForm(confirm.text, f"/admin/leads/{lead['id']}/delete").pairs
    assert (
        await _submit(browser, f"/admin/leads/{lead['id']}/delete", confirm_pairs)
    ).status_code == 303
    async with SessionLocal() as db:
        rows = (await db.execute(select(AdminActivity))).scalars().all()
    assert {r.action for r in rows} >= {"lead.corrected", "lead.deleted", "export.json_generated"}
    dumped = json.dumps(
        [
            {
                "action": r.action,
                "changed_fields": r.changed_fields,
                "counts": r.counts,
                "target_type": r.target_type,
                "target_id": str(r.target_id),
                "outcome": r.outcome,
                "request_id": r.request_id,
            }
            for r in rows
        ]
    )
    for secret in secrets + ["Wants a public demo", "Ada"]:
        assert secret not in dumped, (secret, dumped)


async def test_the_review_and_source_filters_select_the_rows_they_name(browser, client):
    headers, event_id = await _setup(browser, client)
    reviewed = await _ingest(
        client, headers, event_id, email="done@example.com", last_name="D", company="C"
    )
    assert reviewed["needs_review"] is False
    await _ingest(client, headers, event_id, first_name="Open", last_name="Review")
    key = str(uuid.uuid4())
    badge = await client.post(
        f"/v1/events/{event_id}/leads",
        json={
            "client_uuid": key,
            "captured_at": "2026-05-04T10:00:00-07:00",
            "source_type": "qr",
            "email": "badge@example.com",
            "last_name": "Badge",
            "company": "Scanned",
            "badge_raw_payload": "BEGIN:VCARD\nEND:VCARD",
        },
        headers={**headers, "Idempotency-Key": key},
    )
    assert badge.status_code == 201, badge.text
    base = f"/admin/events/{event_id}/leads"
    done = await browser.get(base + "?review=done")
    assert "2 of 2 matching" in done.text and "Open Review" not in done.text
    scanned = await browser.get(base + "?source=qr")
    assert "1 of 1 matching" in scanned.text and "badge@example.com" in scanned.text
    typed = await browser.get(base + "?source=manual")
    assert "2 of 2 matching" in typed.text and "badge@example.com" not in typed.text
    combined = await browser.get(base + "?source=manual&review=done")
    assert "1 of 1 matching" in combined.text and "done@example.com" in combined.text


async def test_a_single_choice_answer_outside_the_question_options_is_refused(browser, client):
    headers, event_id = await _setup(browser, client)
    question = await _question(
        client,
        headers,
        event_id,
        "interest",
        field_type="single_select",
        options=["Platform", "Pricing"],
    )
    lead = await _ingest(client, headers, event_id, email="ada@example.com")
    pairs = await _detail_form(browser, lead["id"])
    pairs = [(n, v) for n, v in pairs if n != f"cf_{question['id']}"]
    pairs.append((f"cf_{question['id']}", "Something else"))
    response = await _submit(browser, f"/admin/leads/{lead['id']}", pairs)
    assert response.status_code == 422
    assert "Choose one of the options for Interest." in response.text
    after = (await client.get(f"/v1/leads/{lead['id']}", headers=headers)).json()
    assert after["custom_values"] == [] and after["updated_at"] == lead["updated_at"]


async def test_the_conflict_panel_marks_a_flag_a_colleague_changed(browser, client):
    headers, event_id = await _setup(browser, client)
    lead = await _ingest(client, headers, event_id, email="ada@example.com", company="Analytical")
    assert lead["hot_flag"] is False
    pairs = await _detail_form(browser, lead["id"])
    await client.patch(f"/v1/leads/{lead['id']}", json={"hot_flag": True}, headers=headers)
    # The admin's form still says "not hot"; the flag is the only thing that differs.
    response = await _submit(browser, f"/admin/leads/{lead['id']}", pairs)
    assert response.status_code == 409, response.text
    panel = response.text.split('<section class="conflict"')[1].split("</section>")[0]
    assert '<div class="differs"><dt>Hot lead</dt><dd>Yes</dd></div>' in panel
    assert '<div class=""><dt>Company</dt><dd>Analytical</dd></div>' in panel


async def test_a_storage_failure_that_is_not_a_client_error_is_still_a_plain_message(
    browser, client, monkeypatch
):
    """The photo reader's last `except` must answer with the same page as a known storage
    failure, never with a traceback or a credential in the body."""
    from app.core import storage

    headers, event_id = await _setup(browser, client)
    lead = await _ingest(client, headers, event_id, email="ada@example.com")
    async with SessionLocal() as db:
        await db.execute(
            update(Lead)
            .where(Lead.id == uuid.UUID(lead["id"]))
            .values(image_object_key="owner/badge.jpg")
        )
        await db.commit()

    def broken(key, **kwargs):
        raise RuntimeError("PRIVATE endpoint https://minio:9000 key AKIAEXAMPLE denied")

    monkeypatch.setattr(storage, "get_object", broken)
    response = await browser.get(f"/admin/leads/{lead['id']}/photo")
    assert response.status_code == 503
    assert "Photo storage did not respond" in response.text
    for secret in ("PRIVATE", "AKIAEXAMPLE", "minio", "RuntimeError", "Traceback"):
        assert secret not in response.text, secret


# --- AI-4124: the badge photo, its name and type, the badge reading, multiple choice ------ #


async def _photo_lead(browser, client, key="owner/badge.jpg") -> str:
    headers, event_id = await _setup(browser, client)
    lead = await _ingest(client, headers, event_id, email="ada@example.com")
    async with SessionLocal() as db, db.begin():
        await db.execute(
            update(Lead).where(Lead.id == uuid.UUID(lead["id"])).values(image_object_key=key)
        )
    return lead["id"]


HEIC = b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00"
WEBP = b"RIFF\x24\x00\x00\x00WEBPVP8 rest"


@pytest.mark.parametrize(
    ("key", "data", "download_name", "inline_type"),
    [
        # The bytes decide, whatever the phone named the upload.
        ("owner/badge.jpg", HEIC, "{id}.heic", None),
        ("owner/badge.heic", b"\xff\xd8\xff\xdbjpeg", "{id}.jpg", "image/jpeg"),
        ("owner/badge.jpg", WEBP, "{id}.webp", "image/webp"),
        # Unknown bytes keep a minted alphanumeric extension, lower-cased, or none at all.
        ("owner/BADGE.TIFF", b"II*\x00tiff", "{id}.tiff", None),
        ("owner/badge", b"II*\x00tiff", "{id}", None),
        ("owner.d/badge", b"II*\x00tiff", "{id}", None),  # a dot in the folder is not an ext
        ("owner/badge.j%22pg", b"II*\x00tiff", "{id}", None),  # never a quote in the header
        ("owner/badge.", b"", "{id}", None),  # an empty object is not an image
    ],
)
async def test_the_photo_name_and_inline_type_come_from_the_bytes(
    browser, client, monkeypatch, key, data, download_name, inline_type
):
    from app.core import storage

    lead_id = await _photo_lead(browser, client, key)
    monkeypatch.setattr(storage, "get_object", lambda k, **kw: data)
    r = await browser.get(f"/admin/leads/{lead_id}/photo")
    assert r.status_code == 200 and r.content == data
    expected = "lead-" + download_name.format(id=lead_id)
    assert r.headers["content-disposition"] == f'attachment; filename="{expected}"'
    assert r.headers["content-type"] == "application/octet-stream"
    r = await browser.get(f"/admin/leads/{lead_id}/photo?inline=1")
    if inline_type is None:
        assert r.status_code == 415 and r.headers["content-type"].startswith("text/html")
        assert "Download it instead." in r.text
    else:
        assert r.status_code == 200 and r.headers["content-type"] == inline_type
        assert r.headers["content-disposition"] == f'inline; filename="{expected}"'
        assert r.headers["x-content-type-options"] == "nosniff"


async def test_the_inline_photo_is_a_manager_only_route_like_the_download(
    browser, client, monkeypatch
):
    """`?inline=1` must not open a second door: signed out it redirects, a member gets 403,
    and storage is never read for either."""
    from app.core import storage

    reads = []
    monkeypatch.setattr(storage, "get_object", lambda k, **kw: reads.append(k) or b"\xff\xd8\xff")
    lead_id = await _photo_lead(browser, client)
    async with SessionLocal() as db, db.begin():
        await db.execute(
            update(User).where(User.email == "owner@example.com").values(role="member")
        )
    r = await browser.get(f"/admin/leads/{lead_id}/photo?inline=1")
    assert r.status_code == 403 and r.headers["content-type"].startswith("text/html")
    browser.cookies.clear()
    r = await browser.get(f"/admin/leads/{lead_id}/photo?inline=1")
    assert r.status_code == 303 and r.headers["location"] == "/admin/auth/sign-in"
    assert reads == []


async def test_a_storage_head_that_hangs_cannot_hold_the_lead_page(browser, client, monkeypatch):
    """The page asks storage whether the photo exists (one HEAD, 5 s limit). A HEAD that never
    returns must cost the page at most that limit and say storage did not respond."""
    import time

    from app.core import storage

    lead_id = await _photo_lead(browser, client)
    monkeypatch.setattr(storage, "object_size", lambda key: time.sleep(7) or 1)
    started = time.monotonic()
    page = await browser.get(f"/admin/leads/{lead_id}")
    elapsed = time.monotonic() - started
    assert page.status_code == 200
    assert "Photo storage did not respond." in page.text
    assert "Download original photo" not in page.text and "photo?inline=1" not in page.text
    assert elapsed < 6.5, elapsed


async def test_a_lead_without_a_photo_asks_storage_nothing(browser, client, monkeypatch):
    from app.core import storage

    def never(key):
        raise AssertionError("a lead without a photo must not reach storage")

    monkeypatch.setattr(storage, "object_size", never)
    headers, event_id = await _setup(browser, client)
    lead = await _ingest(client, headers, event_id, email="ada@example.com")
    page = await browser.get(f"/admin/leads/{lead['id']}")
    assert page.status_code == 200
    assert 'id="photo-title"' not in page.text
    assert "<dt>Original photo</dt><dd>None</dd>" in page.text


async def test_a_photo_error_page_keeps_the_navigation_for_the_signed_in_manager(
    browser, client, monkeypatch
):
    """AI-4124 item 14 promises that a live owner or admin keeps the navigation on error
    pages. The photo route builds its error pages itself (no photo, gone, too large, storage
    down, not showable inline) and tells the admin who just opened it to "Return to sign-in".
    """
    from app.core import storage

    lead_id = await _photo_lead(browser, client)
    monkeypatch.setattr(storage, "get_object", lambda k, **kw: b"<html>not a photo")
    page = await browser.get(f"/admin/leads/{lead_id}/photo?inline=1")
    assert page.status_code == 415
    assert 'aria-label="Management"' in page.text
    assert "Return to sign-in" not in page.text
    async with SessionLocal() as db, db.begin():
        await db.execute(
            update(Lead).where(Lead.id == uuid.UUID(lead_id)).values(image_object_key=None)
        )
    page = await browser.get(f"/admin/leads/{lead_id}/photo")
    assert page.status_code == 404
    assert 'aria-label="Management"' in page.text
    assert "Return to sign-in" not in page.text


def _job(state="failed", error=None):
    from types import SimpleNamespace

    return SimpleNamespace(state=state, error=error)


def _lead(extraction_state, needs_review=False, overall_confidence=None):
    from types import SimpleNamespace

    return SimpleNamespace(
        extraction_state=extraction_state,
        needs_review=needs_review,
        overall_confidence=overall_confidence,
    )


@pytest.mark.parametrize(
    ("lead", "job", "shown"),
    [
        (_lead(None), None, "Not used"),
        (_lead("pending"), _job("queued", "image_fetch_failed: X"), "Reading the badge photo now."),
        # A failure with no job row, or a code the table does not know, still says something.
        (
            _lead("failed"),
            None,
            "Could not read the badge photo. The AI badge reader did not answer.",
        ),
        (
            _lead("failed"),
            _job(error="APITimeoutError"),
            "Could not read the badge photo. The AI badge reader did not answer.",
        ),
        (
            _lead("failed"),
            _job(error="photo_detached"),
            "Could not read the badge photo. The photo was removed before it could be read.",
        ),
        (
            _lead("failed"),
            _job(error="attempt_cut_off"),
            "Could not read the badge photo. Reading the photo took too long and was stopped.",
        ),
        # The worker turns review on with every failure, so the hand-entry hint shows.
        (
            _lead("failed", needs_review=True),
            _job("refused"),
            "Could not read the badge photo. The AI could not read this badge. Enter the details "
            "by hand.",
        ),
        (
            _lead("failed"),
            _job("refused"),
            "Could not read the badge photo. The AI could not read this badge.",
        ),
        (
            _lead("needs_review", needs_review=True),
            None,
            "Read from the badge photo. Check the details.",
        ),
        (
            _lead("needs_review", needs_review=True, overall_confidence=0.0),
            None,
            "Read from the badge photo. Check the details. The AI was 0% sure.",
        ),
        (
            _lead("needs_review", needs_review=True, overall_confidence=0.995),
            None,
            "Read from the badge photo. Check the details. The AI was 100% sure.",
        ),
        # Once a person cleared review, the confidence no longer matters to anyone.
        (_lead("done", overall_confidence=0.4), _job("done"), "Read from the badge photo."),
    ],
)
def test_the_badge_reading_covers_every_outcome(lead, job, shown):
    from app.web.app import _extraction_summary

    assert _extraction_summary(lead, job) == shown


def test_a_worker_error_never_reaches_the_page_as_text():
    """The worker records `image_fetch_failed: <ExceptionName>` and raw provider error names;
    only the fixed sentences may be shown."""
    from app.web.app import _extraction_summary

    for error in (
        "image_fetch_failed: EndpointConnectionError https://minio:9000 AKIAEXAMPLE",
        "extraction_failed: AuthenticationError sk-ant-secret",
        "<script>alert(1)</script>",
    ):
        text = _extraction_summary(_lead("failed"), _job(error=error))
        for secret in ("minio", "AKIA", "sk-ant", "Error", "<script>"):
            assert secret not in text, (error, text)


@pytest.mark.parametrize(
    ("stored", "chosen"),
    [
        ("GenAI, ML", ["GenAI", "ML"]),
        (" GenAI ,,ML , ", ["GenAI", "ML"]),
        ("", []),
        (["  AI ", "", "ML"], ["AI", "ML"]),
        ([], []),
        (None, []),
        ({"AI": True}, []),
        (7, []),
        ("Café, 日本語", ["Café", "日本語"]),
    ],
)
def test_a_stored_multiple_choice_answer_becomes_its_exact_options(stored, chosen):
    from app.web.app import _chosen_options

    assert _chosen_options(stored) == chosen


async def test_a_refusal_by_another_question_keeps_the_exact_ticks(browser, client):
    """The refusal page re-renders the posted ticks through the same exact-match path as the
    stored answer: posting "GenAI" must not come back with "AI" ticked as well."""
    import re

    headers, event_id = await _setup(browser, client)
    topics = await _question(
        client, headers, event_id, "topics", field_type="multi_select",
        options=["AI", "GenAI", "ML"],
    )
    budget = await _question(client, headers, event_id, "budget", field_type="number")
    lead = await _ingest(
        client, headers, event_id, email="ada@example.com",
        custom_values=[{"field_id": topics["id"], "key": "topics", "value": "ML"}],
    )
    page = await browser.get(f"/admin/leads/{lead['id']}")
    form = RenderedForm(page.text, f"/admin/leads/{lead['id']}").pairs
    form = [(k, v) for k, v in form if k not in (f"cf_{topics['id']}", f"cf_{budget['id']}")]
    form += [(f"cf_{topics['id']}", "GenAI"), (f"cf_{budget['id']}", "lots")]
    r = await browser.post(
        f"/admin/leads/{lead['id']}", headers={"Origin": ORIGIN, **FORM_TYPE},
        content=urlencode(form),
    )
    assert r.status_code == 422 and "Enter a number for Budget." in r.text
    ticked = re.findall(
        rf'<input type="checkbox" name="cf_{topics["id"]}" value="([^"]*)" checked>', r.text
    )
    assert ticked == ["GenAI"], ticked
    assert 'value="lots"' in r.text


async def test_a_crossed_email_save_answers_409_with_the_navigation(
    browser, client, monkeypatch
):
    """Two saves that cross on the email index fail the transaction (EmailRace); the handler
    answers the fixed email_taken page, and the signed-in manager keeps the navigation."""
    from app.core import leads as corrections

    headers, event_id = await _setup(browser, client)
    lead = await _ingest(client, headers, event_id, email="ada@example.com")
    page = await browser.get(f"/admin/leads/{lead['id']}")

    async def crossed(*args, **kwargs):
        raise corrections.EmailRace()

    monkeypatch.setattr(corrections, "correct", crossed)
    form = [
        (k, "grace@example.com" if k == "email" else v)
        for k, v in RenderedForm(page.text, f"/admin/leads/{lead['id']}").pairs
    ]
    r = await browser.post(
        f"/admin/leads/{lead['id']}", headers={"Origin": ORIGIN, **FORM_TYPE},
        content=urlencode(form),
    )
    assert r.status_code == 409
    assert "Another lead in this event already uses that email." in r.text
    assert 'aria-label="Management"' in r.text and "Return to sign-in" not in r.text
