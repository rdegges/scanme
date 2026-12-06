"""The portal lead pages (spec LEAD-1 / EXP-1, PR 10): paged list with search and filters,
detail and correction with the `updated_at` precondition, original-photo download, deletion
with confirmation, and the whole-event export with counts."""

import csv
import html
import io
import json
import re
import uuid
from datetime import datetime
from urllib.parse import urlencode

import pytest
from sqlalchemy import select, update

from app.database import SessionLocal
from app.models import AdminActivity, Lead, User, WebSession
from tests.helpers import auth, create_event, otp_login
from tests.test_web_auth import ORIGIN, csrf, web_login
from tests.test_web_auth import browser as browser  # noqa: PLC0414 — reused fixture


async def _post(browser, path, page, **data):
    return await browser.post(
        path, headers={"Origin": ORIGIN}, data={"csrf_token": csrf(page), **data}
    )


async def _post_multi(browser, path, page, pairs):
    body = urlencode([("csrf_token", csrf(page)), *pairs])
    return await browser.post(
        path,
        headers={"Origin": ORIGIN, "Content-Type": "application/x-www-form-urlencoded"},
        content=body,
    )


async def _setup(browser, client):
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    o = auth(tok)
    ev = (await create_event(client, tok))["id"]
    await web_login(browser, "owner@example.com")
    return o, ev


async def _ingest(client, o, ev, captured_at="2026-05-04T10:00:00-07:00", **fields):
    key = str(uuid.uuid4())
    body = {"client_uuid": key, "captured_at": captured_at, "source_type": "manual", **fields}
    r = await client.post(
        f"/v1/events/{ev}/leads", json=body, headers={**o, "Idempotency-Key": key}
    )
    assert r.status_code in (200, 201), r.text  # 200: a duplicate of an existing email
    return r.json()


async def _duplicate(client, o, ev, **fields) -> str:
    """A duplicate record, the way the extraction worker files one it discovers by OCR (ingest
    of a known email returns the existing primary instead)."""
    me = (await client.get("/v1/me", headers=o)).json()["id"]
    async with SessionLocal() as db, db.begin():
        row = Lead(
            event_id=uuid.UUID(ev),
            captured_by=uuid.UUID(me),
            client_uuid=uuid.uuid4(),
            captured_at=datetime.fromisoformat("2026-05-04T12:00:00-07:00"),
            source_type="photo",
            dedup_state="duplicate",
            **fields,
        )
        db.add(row)
        await db.flush()
        return str(row.id)


def _form(lead: dict, **over) -> dict:
    """The correction form as the page renders it for this lead, with overrides."""
    data = {
        name: lead.get(name) or ""
        for name in (
            "first_name",
            "last_name",
            "email",
            "company",
            "job_title",
            "phone_raw",
            "country",
            "linkedin_url",
            "notes",
        )
    }
    if lead.get("hot_flag"):
        data["hot_flag"] = "on"
    if lead.get("needs_review"):
        data["needs_review"] = "on"
    data["expected_updated_at"] = lead["updated_at"]
    data.update(over)
    return data


async def test_list_pages_without_duplicates_across_equal_timestamps(browser, client):
    """Scenario 12: stable cursor paging by (captured_at, id); 7 leads share one timestamp."""
    o, ev = await _setup(browser, client)
    ids = set()
    for i in range(7):
        lead = await _ingest(client, o, ev, email=f"p{i}@example.com", last_name=f"P{i}")
        ids.add(lead["id"])
    for i in range(3):
        lead = await _ingest(
            client, o, ev, captured_at="2026-05-04T11:00:00-07:00", email=f"q{i}@example.com"
        )
        ids.add(lead["id"])
    seen: list[str] = []
    url = f"/admin/events/{ev}/leads?limit=3"
    visited = {url}
    pages = 0
    while url:
        r = await browser.get(url)
        assert r.status_code == 200, r.text
        pages += 1
        seen += [part.split('"')[0] for part in r.text.split('href="/admin/leads/')[1:]]
        marker = 'rel="next"'
        if marker in r.text:
            url = html.unescape(r.text.split(marker)[0].rsplit('href="', 1)[1].split('"')[0])
            assert url not in visited, "the next link must move forward"
            visited.add(url)
        else:
            url = None
    assert pages == 4 and len(seen) == 10 and len(set(seen)) == 10 and set(seen) == ids
    # A garbage cursor is a form error, not a 500, and the first page still renders.
    r = await browser.get(f"/admin/events/{ev}/leads?cursor=%%%")
    assert r.status_code == 422 and "page marker" in r.text
    # The default page is 50 rows, and the cap is 100 however large the request.
    r = await browser.get(f"/admin/events/{ev}/leads?limit=9999")
    assert r.status_code == 200
    r = await browser.get(f"/admin/events/{ev}/leads?limit=abc")
    assert r.status_code == 422


async def test_search_lives_in_the_session_not_the_url(browser, client):
    o, ev = await _setup(browser, client)
    await _ingest(client, o, ev, email="ada@acme.com", first_name="Ada", company="Analytical")
    await _ingest(client, o, ev, email="bob@globex.com", first_name="Bob", company="Globex")
    page = await browser.get(f"/admin/events/{ev}/leads?review=all&hot=1")
    r = await _post(browser, f"/admin/events/{ev}/leads/search", page, q="Analyt", review="all")
    assert r.status_code == 303
    assert "Analyt" not in r.headers["location"]  # the term never reaches the URL
    assert r.headers["location"].endswith("/leads?review=all")  # the other filters ride along
    listed = await browser.get(r.headers["location"])
    assert "ada@acme.com" in listed.text and "bob@globex.com" not in listed.text
    assert 'value="Analyt"' in listed.text and "1 of 1 matching lead" in listed.text
    async with SessionLocal() as db:
        rows = (await db.execute(select(WebSession.filters))).scalars().all()
        assert {"q": "Analyt"} in [f.get(ev) for f in rows]
    # Another event keeps its own term; clearing removes this one.
    r = await _post(browser, f"/admin/events/{ev}/leads/search", listed, q="")
    listed = await browser.get(r.headers["location"])
    assert "bob@globex.com" in listed.text
    # The term is bounded.
    r = await _post(browser, f"/admin/events/{ev}/leads/search", listed, q="x" * 500)
    assert r.status_code == 303
    async with SessionLocal() as db:
        rows = (await db.execute(select(WebSession.filters))).scalars().all()
        assert max(len(f.get(ev, {}).get("q", "")) for f in rows) == 200


async def test_filters_narrow_the_list_and_count_honestly(browser, client):
    o, ev = await _setup(browser, client)
    rep = auth((await otp_login(client, "rep@example.com"))["access_token"])
    await _ingest(client, o, ev, email="a@x.com", last_name="A", company="AC", hot_flag=True)
    await _ingest(client, rep, ev, email="b@x.com", last_name="B", company="BC")
    await _ingest(client, rep, ev, captured_at="2026-05-06T09:00:00-07:00", last_name="C")
    # A duplicate record is hidden by default and shown on request.
    await _duplicate(client, o, ev, email="a@x.com", last_name="Again")
    base = f"/admin/events/{ev}/leads"
    r = await browser.get(base)
    assert "3 of 3 matching leads" in r.text and "3 primary leads" in r.text
    assert "Again" not in r.text
    r = await browser.get(base + "?hot=1")
    assert "1 of 1 matching lead" in r.text and "b@x.com" not in r.text
    r = await browser.get(base + "?review=open")
    assert "of 1 matching" in r.text  # only the email-less C needs review
    rep_id = (await client.get("/v1/me", headers=rep)).json()["id"]
    r = await browser.get(base + f"?captured_by={rep_id}")
    assert "2 of 2 matching" in r.text and "a@x.com" not in r.text
    r = await browser.get(base + "?from=2026-05-05&to=2026-05-06")
    assert "1 of 1 matching" in r.text and ">C<" in r.text or "C</a>" in r.text
    r = await browser.get(base + "?show=duplicates")
    assert "1 of 1 matching duplicate record" in r.text and "Again" in r.text
    r = await browser.get(base + "?from=05/05/2026")
    assert r.status_code == 422 and "YYYY-MM-DD" in r.text
    for bad in ("?review=x", "?source=fax", "?show=all", "?captured_by=nope"):
        assert (await browser.get(base + bad)).status_code == 422, bad


async def test_detail_correction_saves_only_changed_fields_and_clears_explicitly(browser, client):
    o, ev = await _setup(browser, client)
    f = (
        await client.post(
            f"/v1/events/{ev}/custom-fields",
            json={
                "key": "interest",
                "label": "Interest",
                "field_type": "single_select",
                "options": ["Platform", "Pricing"],
            },
            headers=o,
        )
    ).json()
    lead = await _ingest(
        client,
        o,
        ev,
        email="ada@example.com",
        first_name="Ada",
        last_name="Lovelace",
        company="Analytical",
        notes="call back",
        custom_values=[{"field_id": f["id"], "key": "interest", "value": "Platform"}],
    )
    page = await browser.get(f"/admin/leads/{lead['id']}")
    assert page.status_code == 200 and 'value="Analytical"' in page.text
    assert f'name="expected_updated_at" value="{lead["updated_at"]}"' in page.text
    current = (await client.get(f"/v1/leads/{lead['id']}", headers=o)).json()
    r = await _post(
        browser,
        f"/admin/leads/{lead['id']}",
        page,
        **_form(current, company="Analytical Engines", notes="", **{f"cf_{f['id']}": "Pricing"}),
    )
    assert r.status_code == 303, r.text
    after = (await client.get(f"/v1/leads/{lead['id']}", headers=o)).json()
    assert after["company"] == "Analytical Engines" and after["notes"] is None
    assert after["first_name"] == "Ada" and after["email"] == "ada@example.com"
    assert [cv["value"] for cv in after["custom_values"]] == ["Pricing"]
    assert r.headers["location"].endswith(f"?saved={after['updated_at']}")
    saved_page = await browser.get(r.headers["location"])
    assert "Lead saved." in saved_page.text
    # Only the changed fields were recorded, never the values.
    async with SessionLocal() as db:
        row = (
            await db.execute(select(AdminActivity).where(AdminActivity.action == "lead.corrected"))
        ).scalar_one()
        assert set(row.changed_fields) == {"company", "notes", "custom_values"}
        assert "Analytical" not in json.dumps(row.changed_fields)


async def test_a_stale_correction_conflicts_and_keeps_the_entries(browser, client):
    o, ev = await _setup(browser, client)
    lead = await _ingest(client, o, ev, email="ada@example.com", company="Analytical")
    page = await browser.get(f"/admin/leads/{lead['id']}")
    # A teammate's phone saves first.
    r = await client.patch(f"/v1/leads/{lead['id']}", json={"company": "Elsewhere"}, headers=o)
    assert r.status_code == 200
    r = await _post(
        browser,
        f"/admin/leads/{lead['id']}",
        page,
        **_form(lead, company="Mine", notes="typed while offline"),
    )
    assert r.status_code == 409, r.text
    assert "saved this lead first" in r.text
    assert 'value="Mine"' in r.text and "typed while offline" in r.text  # entries kept
    assert "Elsewhere" in r.text and 'class="differs"' in r.text  # current values marked
    assert 'data-warn-unsaved="dirty"' in r.text
    current = (await client.get(f"/v1/leads/{lead['id']}", headers=o)).json()
    assert current["company"] == "Elsewhere" and current["notes"] is None
    # The re-rendered form carries the current updated_at, so the retry can succeed.
    assert f'name="expected_updated_at" value="{current["updated_at"]}"' in r.text
    r = await _post(browser, f"/admin/leads/{lead['id']}", page, **_form(current, company="Mine"))
    assert r.status_code == 303, r.text


async def test_invalid_and_over_long_entries_are_form_errors(browser, client):
    o, ev = await _setup(browser, client)
    lead = await _ingest(client, o, ev, email="ada@example.com")
    other = await _ingest(client, o, ev, email="bob@example.com")
    page = await browser.get(f"/admin/leads/{lead['id']}")
    r = await _post(
        browser, f"/admin/leads/{lead['id']}", page, **_form(lead, email="not-an-email")
    )
    assert r.status_code == 422 and "valid email" in r.text
    r = await _post(browser, f"/admin/leads/{lead['id']}", page, **_form(lead, company="x" * 201))
    assert r.status_code == 422 and "at most 200 characters" in r.text
    r = await _post(
        browser, f"/admin/leads/{lead['id']}", page, **_form(lead, email=other["email"])
    )
    assert r.status_code == 409 and "already uses that email" in r.text
    r = await _post(
        browser, f"/admin/leads/{lead['id']}", page, **_form(lead, expected_updated_at="soon")
    )
    assert r.status_code == 422 and "Reload the lead" in r.text  # a form error, not a sign-in one
    unchanged = (await client.get(f"/v1/leads/{lead['id']}", headers=o)).json()
    assert unchanged["updated_at"] == lead["updated_at"]


async def test_review_stays_on_while_a_required_answer_is_missing(browser, client):
    o, ev = await _setup(browser, client)
    f = (
        await client.post(
            f"/v1/events/{ev}/custom-fields",
            json={"key": "budget", "label": "Budget", "field_type": "number", "required": True},
            headers=o,
        )
    ).json()
    lead = await _ingest(client, o, ev, email="ada@example.com", last_name="L", company="C")
    assert lead["needs_review"] is True
    page = await browser.get(f"/admin/leads/{lead['id']}")
    r = await _post(
        browser, f"/admin/leads/{lead['id']}", page,
        **_form(lead, needs_review="", notes="Follow up next week"),
    )
    assert r.status_code == 303
    after = (await client.get(f"/v1/leads/{lead['id']}", headers=o)).json()
    assert after["needs_review"] is True  # cannot be cleared by erasure
    assert after["notes"] == "Follow up next week"
    saved = await browser.get(r.headers["location"])
    assert "Still needs review." in saved.text
    assert f'href="#cf_{f["id"]}">Budget</a>' in saved.text
    # A normal detail visit must not pretend an earlier save just happened.
    assert "Still needs review." not in (await browser.get(f"/admin/leads/{lead['id']}")).text
    r = await _post(
        browser,
        f"/admin/leads/{lead['id']}",
        page,
        **_form(after, needs_review="", **{f"cf_{f['id']}": "0"}),
    )
    assert r.status_code == 303, r.text
    after = (await client.get(f"/v1/leads/{lead['id']}", headers=o)).json()
    assert after["needs_review"] is False
    assert after["custom_values"][0]["value"] == 0  # zero is a real answer
    saved = await browser.get(r.headers["location"])
    assert 'role="status">Lead saved.</p>' in saved.text
    assert "Still needs review." not in saved.text
    r = await _post(
        browser, f"/admin/leads/{lead['id']}", page, **_form(after, **{f"cf_{f['id']}": "lots"})
    )
    assert r.status_code == 422 and "Enter a number for Budget" in r.text


async def test_review_explanation_only_links_missing_active_answers(browser, client):
    o, ev = await _setup(browser, client)
    fields = {}
    for key, body in (
        ("budget", {"field_type": "number"}),
        ("partner", {"field_type": "boolean"}),
        ("stack", {"field_type": "multi_select", "options": ["Python", "Go"]}),
        ("legacy", {"field_type": "text"}),
    ):
        created = await client.post(
            f"/v1/events/{ev}/custom-fields",
            json={"key": key, "label": key.title(), "required": True, **body},
            headers=o,
        )
        assert created.status_code == 201
        fields[key] = created.json()["id"]
    lead = await _ingest(client, o, ev, email="ada@example.com", last_name="L", company="C")
    retired = await client.delete(
        f"/v1/events/{ev}/custom-fields/{fields['legacy']}", headers=o
    )
    assert retired.status_code == 204
    page = await browser.get(f"/admin/leads/{lead['id']}")
    saved = await _post(
        browser, f"/admin/leads/{lead['id']}", page,
        **_form(lead, needs_review="", **{
            f"cf_{fields['budget']}": "0",
            f"cf_{fields['partner']}": "no",
        }),
    )
    assert saved.status_code == 303
    page = await browser.get(saved.headers["location"])
    status = page.text.split('role="status">')[1].split("</p>")[0]
    assert "Still needs review." in status
    assert f'href="#cf_{fields["stack"]}">Stack</a>' in status
    assert f'<fieldset id="cf_{fields["stack"]}"' in page.text
    assert all(label not in status for label in ("Budget", "Partner", "Legacy"))


async def test_multi_select_and_boolean_answers_round_trip(browser, client):
    o, ev = await _setup(browser, client)
    multi = (
        await client.post(
            f"/v1/events/{ev}/custom-fields",
            json={
                "key": "stack",
                "label": "Stack",
                "field_type": "multi_select",
                "options": ["Go", "Rust", "Python"],
            },
            headers=o,
        )
    ).json()
    flag = (
        await client.post(
            f"/v1/events/{ev}/custom-fields",
            json={"key": "partner", "label": "Partner", "field_type": "boolean"},
            headers=o,
        )
    ).json()
    lead = await _ingest(client, o, ev, email="ada@example.com")
    page = await browser.get(f"/admin/leads/{lead['id']}")
    pairs = [(k, v) for k, v in _form(lead).items()]
    pairs += [
        (f"cf_{multi['id']}", "Go"),
        (f"cf_{multi['id']}", "Python"),
        (f"cf_{flag['id']}", "yes"),
    ]
    r = await _post_multi(browser, f"/admin/leads/{lead['id']}", page, pairs)
    assert r.status_code == 303, r.text
    after = (await client.get(f"/v1/leads/{lead['id']}", headers=o)).json()
    values = {cv["key"]: cv["value"] for cv in after["custom_values"]}
    assert values == {"stack": ["Go", "Python"], "partner": True}
    detail = await browser.get(f"/admin/leads/{lead['id']}")
    assert detail.text.count("checked") >= 2 and '<option value="yes" selected>' in detail.text
    # An option that is not on the question is ignored; a bad boolean is refused.
    pairs = [(k, v) for k, v in _form(after).items()] + [(f"cf_{multi['id']}", "COBOL")]
    r = await _post_multi(browser, f"/admin/leads/{lead['id']}", detail, pairs)
    assert r.status_code == 303
    after = (await client.get(f"/v1/leads/{lead['id']}", headers=o)).json()
    assert "stack" not in {cv["key"] for cv in after["custom_values"]}
    r = await _post(
        browser,
        f"/admin/leads/{lead['id']}",
        detail,
        **_form(after, **{f"cf_{flag['id']}": "maybe"}),
    )
    assert r.status_code == 422 and "Choose Yes or No" in r.text


def _checked_options(page, field_id) -> list[str]:
    """The ticked boxes of one multiple-choice question, in page order."""
    return re.findall(
        rf'<input type="checkbox" name="cf_{field_id}" value="([^"]*)" checked>', page.text
    )


async def test_a_phone_multi_select_ticks_only_its_exact_options(browser, client):
    """AI-4124: the phone stores a multiple-choice answer as "GenAI, ML". The page tested
    `"AI" in "GenAI, ML"`, so AI showed ticked too, and an untouched save stored it."""
    o, ev = await _setup(browser, client)
    multi = (
        await client.post(
            f"/v1/events/{ev}/custom-fields",
            json={
                "key": "topics",
                "label": "Topics",
                "field_type": "multi_select",
                "options": ["AI", "GenAI", "ML"],
            },
            headers=o,
        )
    ).json()
    lead = await _ingest(
        client,
        o,
        ev,
        email="ada@example.com",
        custom_values=[{"field_id": multi["id"], "key": "topics", "value": "GenAI, ML"}],
    )
    page = await browser.get(f"/admin/leads/{lead['id']}")
    ticked = _checked_options(page, multi["id"])
    assert ticked == ["GenAI", "ML"], ticked
    # Save the form exactly as shown: only the options the attendee chose are stored.
    pairs = [(k, v) for k, v in _form(lead).items()]
    pairs += [(f"cf_{multi['id']}", option) for option in ticked]
    r = await _post_multi(browser, f"/admin/leads/{lead['id']}", page, pairs)
    assert r.status_code == 303, r.text
    after = (await client.get(f"/v1/leads/{lead['id']}", headers=o)).json()
    assert {cv["key"]: cv["value"] for cv in after["custom_values"]} == {"topics": ["GenAI", "ML"]}


async def test_an_email_refusal_keeps_every_answer_on_the_form(browser, client):
    """AI-4124: email was checked before the answers were read, so its refusal page showed
    every question blank and the next save erased the stored answers."""
    o, ev = await _setup(browser, client)
    fields = {}
    for key, body in (
        ("interest", {"field_type": "text"}),
        ("topics", {"field_type": "multi_select", "options": ["AI", "GenAI"]}),
    ):
        r = await client.post(
            f"/v1/events/{ev}/custom-fields",
            json={"key": key, "label": key.title(), **body},
            headers=o,
        )
        fields[key] = r.json()["id"]
    lead = await _ingest(
        client,
        o,
        ev,
        email="ada@example.com",
        custom_values=[
            {"field_id": fields["interest"], "key": "interest", "value": "stored-interest"},
            {"field_id": fields["topics"], "key": "topics", "value": ["GenAI"]},
        ],
    )
    page = await browser.get(f"/admin/leads/{lead['id']}")
    pairs = [(k, v) for k, v in _form(lead, email="not-an-email").items()]
    pairs += [(f"cf_{fields['interest']}", "typed-interest"), (f"cf_{fields['topics']}", "AI")]
    r = await _post_multi(browser, f"/admin/leads/{lead['id']}", page, pairs)
    assert r.status_code == 422 and "Enter a valid email address." in r.text
    assert 'value="typed-interest"' in r.text
    assert _checked_options(r, fields["topics"]) == ["AI"]
    stored = (await client.get(f"/v1/leads/{lead['id']}", headers=o)).json()
    assert {cv["key"]: cv["value"] for cv in stored["custom_values"]} == {
        "interest": "stored-interest",
        "topics": ["GenAI"],
    }


async def test_retired_answers_show_separately_and_survive_saves(browser, client):
    o, ev = await _setup(browser, client)
    old = (
        await client.post(
            f"/v1/events/{ev}/custom-fields",
            json={"key": "legacy", "label": "Legacy", "field_type": "text"},
            headers=o,
        )
    ).json()
    lead = await _ingest(
        client,
        o,
        ev,
        email="ada@example.com",
        custom_values=[{"field_id": old["id"], "key": "legacy", "value": "kept"}],
    )
    assert (
        await client.delete(f"/v1/events/{ev}/custom-fields/{old['id']}", headers=o)
    ).status_code == 204
    page = await browser.get(f"/admin/leads/{lead['id']}")
    assert "Answers to retired questions" in page.text and ">kept<" in page.text
    assert f'name="cf_{old["id"]}"' not in page.text  # not an editable control
    current = (await client.get(f"/v1/leads/{lead['id']}", headers=o)).json()
    r = await _post(browser, f"/admin/leads/{lead['id']}", page, **_form(current, notes="n"))
    assert r.status_code == 303
    after = (await client.get(f"/v1/leads/{lead['id']}", headers=o)).json()
    assert {cv["key"]: cv["value"] for cv in after["custom_values"]} == {"legacy": "kept"}


async def test_delete_confirms_first_and_then_removes(browser, client):
    o, ev = await _setup(browser, client)
    lead = await _ingest(client, o, ev, email="ada@example.com", first_name="Ada", last_name="L")
    page = await browser.get(f"/admin/leads/{lead['id']}")
    r = await _post(browser, f"/admin/leads/{lead['id']}/delete", page)
    assert r.status_code == 200 and "Delete this lead?" in r.text and "Ada L" in r.text
    assert (await client.get(f"/v1/leads/{lead['id']}", headers=o)).status_code == 200
    assert (await browser.get(f"/admin/leads/{lead['id']}/delete")).status_code in (404, 405)
    r = await _post(browser, f"/admin/leads/{lead['id']}/delete", page, confirm="1")
    assert r.status_code == 303 and r.headers["location"].endswith("/leads?deleted=1")
    assert (await client.get(f"/v1/leads/{lead['id']}", headers=o)).status_code == 404
    listed = await browser.get(r.headers["location"])
    assert "The lead was deleted." in listed.text
    async with SessionLocal() as db:
        row = (
            await db.execute(select(AdminActivity).where(AdminActivity.action == "lead.deleted"))
        ).scalar_one()
        assert row.counts == {"photos_scheduled_for_deletion": 0}
    assert (await browser.get(f"/admin/leads/{lead['id']}")).status_code == 404


async def test_photo_download_messages_are_distinct(browser, client, monkeypatch):
    from botocore.exceptions import ClientError

    from app.core import storage

    o, ev = await _setup(browser, client)
    plain = await _ingest(client, o, ev, email="ada@example.com")
    r = await browser.get(f"/admin/leads/{plain['id']}/photo")
    assert r.status_code == 404 and "No original photo is attached" in r.text
    async with SessionLocal() as db:
        await db.execute(
            update(Lead).where(Lead.id == uuid.UUID(plain["id"])).values(image_object_key="x/y.jpg")
        )
        await db.commit()

    def missing(key, **kw):
        raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")

    monkeypatch.setattr(storage, "get_object", missing)
    r = await browser.get(f"/admin/leads/{plain['id']}/photo")
    assert r.status_code == 404 and "no longer stored" in r.text

    def too_large(key, **kw):
        raise storage.ObjectTooLarge("big")

    monkeypatch.setattr(storage, "get_object", too_large)
    r = await browser.get(f"/admin/leads/{plain['id']}/photo")
    assert r.status_code == 413 and "larger than the download limit" in r.text

    def down(key, **kw):
        raise ClientError({"Error": {"Code": "503"}}, "GetObject")

    monkeypatch.setattr(storage, "get_object", down)
    r = await browser.get(f"/admin/leads/{plain['id']}/photo")
    assert r.status_code == 503 and "did not respond" in r.text

    monkeypatch.setattr(storage, "get_object", lambda key, **kw: b"\xff\xd8bytes")
    r = await browser.get(f"/admin/leads/{plain['id']}/photo")
    assert r.status_code == 200 and r.content == b"\xff\xd8bytes"
    assert r.headers["content-type"].startswith("application/octet-stream")
    assert "no-store" in r.headers["cache-control"]
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["content-disposition"].startswith("attachment;")


async def _with_photo(browser, client, key="x/y.jpg"):
    o, ev = await _setup(browser, client)
    lead = await _ingest(client, o, ev, email="ada@example.com")
    async with SessionLocal() as db:
        await db.execute(
            update(Lead).where(Lead.id == uuid.UUID(lead["id"])).values(image_object_key=key)
        )
        await db.commit()
    return lead["id"]


async def test_the_photo_is_offered_only_while_storage_still_has_it(
    browser, client, monkeypatch
):
    """AI-4124: the detail page offered "Download original photo" for an original that storage
    no longer held, and the download then 404ed. The page asks storage first, shows the photo
    inline when it is there, and says plainly when it is gone or storage is down."""
    from app.core import storage

    lead_id = await _with_photo(browser, client)
    monkeypatch.setattr(storage, "object_size", lambda key: None)
    page = await browser.get(f"/admin/leads/{lead_id}")
    assert page.status_code == 200
    assert "Download original photo" not in page.text
    assert "Photo no longer in storage." in page.text
    assert "photo?inline=1" not in page.text

    monkeypatch.setattr(storage, "object_size", lambda key: 2048)
    page = await browser.get(f"/admin/leads/{lead_id}")
    assert "Download original photo" in page.text
    img = f'<img class="badge-photo" src="/admin/leads/{lead_id}/photo?inline=1" alt="'
    assert img in page.text

    # A type browsers cannot show (HEIC from the phone) is offered as a download only.
    async with SessionLocal() as db, db.begin():
        await db.execute(
            update(Lead).where(Lead.id == uuid.UUID(lead_id)).values(image_object_key="x/y.heic")
        )
    page = await browser.get(f"/admin/leads/{lead_id}")
    assert "Download original photo" in page.text and "photo?inline=1" not in page.text
    assert "The browser cannot show this type of photo." in page.text

    def down(key):
        raise RuntimeError("storage credentials in a message")

    monkeypatch.setattr(storage, "object_size", down)
    page = await browser.get(f"/admin/leads/{lead_id}")
    assert page.status_code == 200
    assert "Photo storage did not respond." in page.text
    assert "Download original photo" not in page.text and "credentials" not in page.text


async def test_the_photo_is_named_and_shown_by_its_real_type(browser, client, monkeypatch):
    from app.core import storage

    lead_id = await _with_photo(browser, client)
    jpeg, png = b"\xff\xd8\xff\xe0rest", b"\x89PNG\r\n\x1a\nrest"
    monkeypatch.setattr(storage, "get_object", lambda key, **kw: png)
    r = await browser.get(f"/admin/leads/{lead_id}/photo")
    assert r.headers["content-disposition"] == f'attachment; filename="lead-{lead_id}.png"'
    assert r.headers["content-type"].startswith("application/octet-stream")
    r = await browser.get(f"/admin/leads/{lead_id}/photo?inline=1")
    assert r.status_code == 200 and r.content == png
    assert r.headers["content-type"] == "image/png"
    assert r.headers["content-disposition"] == f'inline; filename="lead-{lead_id}.png"'
    assert r.headers["x-content-type-options"] == "nosniff"
    assert "no-store" in r.headers["cache-control"]

    monkeypatch.setattr(storage, "get_object", lambda key, **kw: jpeg)
    r = await browser.get(f"/admin/leads/{lead_id}/photo?inline=1")
    assert r.headers["content-type"] == "image/jpeg"
    assert r.headers["content-disposition"].endswith(f'lead-{lead_id}.jpg"')

    # Bytes that are not a known image are never served inline; the download keeps the
    # extension the upload key was minted with.
    monkeypatch.setattr(storage, "get_object", lambda key, **kw: b"<html>not a photo")
    r = await browser.get(f"/admin/leads/{lead_id}/photo?inline=1")
    assert r.status_code == 415 and "not a photo" not in r.text
    r = await browser.get(f"/admin/leads/{lead_id}/photo")
    assert r.headers["content-disposition"] == f'attachment; filename="lead-{lead_id}.jpg"'


async def test_the_badge_reading_is_described_in_plain_words(browser, client, monkeypatch):
    """AI-4124: the page showed "Extraction: failed" with no reason, and kept showing the raw
    "needs_review · confidence 95%" after a person had cleared review."""
    from app.core import storage
    from app.models import ExtractionJob

    monkeypatch.setattr(storage, "object_size", lambda key: 2048)
    lead_id = await _with_photo(browser, client)

    async def shown(**lead_values):
        job = lead_values.pop("job", None)
        async with SessionLocal() as db, db.begin():
            await db.execute(
                update(Lead).where(Lead.id == uuid.UUID(lead_id)).values(**lead_values)
            )
            if job is not None:
                db.add(ExtractionJob(lead_id=uuid.UUID(lead_id), image_object_key="x/y.jpg", **job))
        text = html.unescape((await browser.get(f"/admin/leads/{lead_id}")).text)
        return re.search(r"<dt>Badge reading</dt><dd>(.*?)</dd>", text).group(1)

    assert await shown(
        extraction_state="needs_review", needs_review=True, overall_confidence=0.62
    ) == "Read from the badge photo. Check the details. The AI was 62% sure."
    assert await shown(needs_review=False) == "Read from the badge photo."
    assert await shown(
        extraction_state="failed",
        needs_review=True,
        job={"state": "failed", "error": "image_fetch_failed: EndpointConnectionError"},
    ) == "Could not read the badge photo. The photo could not be loaded from storage."
    assert await shown(
        extraction_state="needs_review",
        job={"state": "failed", "error": "extraction_provider_unavailable"},
    ) == (
        "No AI badge reader is set up on this server yet. The photo is kept and is read once "
        "one is set up."
    )
    assert await shown(job={"state": "refused"}) == (
        "The AI could not read this badge. Enter the details by hand."
    )
    # Once someone has cleared review, there is nothing left to enter by hand.
    assert await shown(needs_review=False) == "The AI could not read this badge."


async def test_the_consent_decision_and_its_time_are_shown(browser, client):
    """AI-4124: the Consent row showed only the basis and the method, never what the
    attendee decided."""
    o, ev = await _setup(browser, client)
    lead = await _ingest(client, o, ev, email="ada@example.com")
    page = html.unescape((await browser.get(f"/admin/leads/{lead['id']}")).text)
    assert "<dt>Consent</dt><dd>Not asked</dd>" in page
    async with SessionLocal() as db, db.begin():
        await db.execute(
            update(Lead)
            .where(Lead.id == uuid.UUID(lead["id"]))
            .values(
                consent_decision="declined",
                consent_method="attendee_screen",
                consent_timestamp=datetime.fromisoformat("2026-05-04T17:30:00+00:00"),
            )
        )
    page = html.unescape((await browser.get(f"/admin/leads/{lead['id']}")).text)
    # The event is in America/Los_Angeles: human times in its zone, like the event pages.
    assert (
        "<dt>Consent</dt><dd>Declined, May 4, 2026, 10:30 AM Los Angeles time (PDT)</dd>" in page
    )
    assert "<dt>Captured</dt><dd>May 4, 2026, 10:00 AM Los Angeles time (PDT) by " in page
    assert "(America/Los_Angeles)" not in page
    assert "<dt>Consent basis</dt>" in page


async def test_a_lead_without_a_name_goes_by_one_name_everywhere(browser, client):
    """AI-4124: the same lead was "(no name)" in the list, its email or "Lead" on its page,
    and "Unnamed lead" on the Marketo page."""
    o, ev = await _setup(browser, client)
    lead = await _ingest(client, o, ev, email="nameless@example.com")
    listing = await browser.get(f"/admin/events/{ev}/leads")
    assert f'href="/admin/leads/{lead["id"]}">Unnamed lead</a>' in listing.text
    assert "(no name)" not in listing.text
    detail = await browser.get(f"/admin/leads/{lead['id']}")
    assert "<h1>Unnamed lead</h1>" in detail.text
    confirm = await _post(browser, f"/admin/leads/{lead['id']}/delete", detail)
    assert "Unnamed lead" in confirm.text and "nameless@example.com" in confirm.text


async def test_an_error_page_keeps_the_navigation_for_a_signed_in_manager(browser, client):
    """AI-4124: every error page offered "Return to sign-in" and hid the navigation, even to
    an admin who was signed in and had only followed a stale link."""
    missing = f"/admin/leads/{uuid.uuid4()}"
    page = await browser.get("/admin/no-such-page")
    assert page.status_code == 404 and "Return to sign-in" in page.text
    assert 'aria-label="Management"' not in page.text
    await _setup(browser, client)
    page = await browser.get(missing)
    assert page.status_code == 404
    assert 'aria-label="Management"' in page.text and "Sign out" in page.text
    assert 'href="/admin/events">Back to events</a>' in page.text
    assert "Return to sign-in" not in page.text
    # A member is not a manager: the page stays signed out.
    async with SessionLocal() as db, db.begin():
        await db.execute(
            update(User).where(User.email == "owner@example.com").values(role="member")
        )
    page = await browser.get(missing)
    assert page.status_code == 403 and 'aria-label="Management"' not in page.text


async def test_export_page_counts_and_files_match_the_api(browser, client):
    o, ev = await _setup(browser, client)
    await _ingest(
        client, o, ev, email="jane@acme.com", first_name="Jane", last_name="Doe", company="Acme"
    )
    await _ingest(
        client, o, ev, email="bob@globex.com", first_name="Bob", last_name="S", company="Globex"
    )
    await _ingest(client, o, ev, first_name="Grace", last_name="Hopper", company="USN")
    await _duplicate(client, o, ev, email="jane@acme.com", last_name="Dup")
    page = await browser.get(f"/admin/events/{ev}/export")
    assert page.status_code == 200 and "Export entire event" in page.text
    body = page.text
    for label, number in (
        ("Primary leads", 3),
        ("Rows in the CSV", 2),
        ("Left out of the CSV", 1),
        ("Duplicate records", 1),
        ("Still needing review", 1),
    ):
        assert f"{label}" in body and f"<dd>{number}</dd>" in body.split(label)[1][:200], label
    r = await _post(browser, f"/admin/events/{ev}/export", page, format="csv")
    assert r.status_code == 200, r.text
    api = await client.get(f"/v1/events/{ev}/export?format=csv", headers=o)
    assert r.content == api.content  # same bytes, same contract
    assert r.headers["x-export-rows"] == "2" and api.headers["x-export-rows"] == "2"
    assert "no-store" in r.headers["cache-control"]
    assert r.headers["content-disposition"] == f'attachment; filename="scanme-{ev}.csv"'
    datetime.fromisoformat(r.headers["x-export-generated-at"])
    rows = list(csv.DictReader(io.StringIO(r.content.decode())))
    assert [row["Email"] for row in rows] == ["jane@acme.com", "bob@globex.com"]
    r = await _post(browser, f"/admin/events/{ev}/export", page, format="json")
    assert r.status_code == 200
    payload = json.loads(r.content)
    assert payload["count"] == 3
    api_json = (await client.get(f"/v1/events/{ev}/export?format=json", headers=o)).json()
    assert payload["leads"] == api_json["leads"] and payload["count"] == api_json["count"]
    assert r.headers["x-export-rows"] == "3"
    r = await _post(browser, f"/admin/events/{ev}/export", page, format="xlsx")
    assert r.status_code == 422
    async with SessionLocal() as db:
        rows = (
            (await db.execute(select(AdminActivity).where(AdminActivity.action.like("export.%"))))
            .scalars()
            .all()
        )
        assert sorted((r.action, r.counts["leads"]) for r in rows) == [
            ("export.csv_generated", 3),
            ("export.csv_generated", 3),
            ("export.json_generated", 3),
            ("export.json_generated", 3),
        ]
        assert {r.counts.get("rows") for r in rows if r.action == "export.csv_generated"} == {2}


async def test_lead_pages_need_a_management_session(browser, client):
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    o = auth(tok)
    ev = (await create_event(client, tok))["id"]
    lead = await _ingest(client, o, ev, email="ada@example.com")
    for path in (
        f"/admin/events/{ev}/leads",
        f"/admin/leads/{lead['id']}",
        f"/admin/leads/{lead['id']}/photo",
        f"/admin/events/{ev}/export",
    ):
        r = await browser.get(path)
        assert r.status_code == 303 and r.headers["location"] == "/admin/auth/sign-in", path
        assert "ada@example.com" not in r.text
    for path in (
        f"/admin/leads/{lead['id']}",
        f"/admin/leads/{lead['id']}/delete",
        f"/admin/events/{ev}/export",
        f"/admin/events/{ev}/leads/search",
    ):
        r = await browser.post(
            path, headers={"Origin": ORIGIN}, data={"csrf_token": "forged", "confirm": "1"}
        )
        assert r.status_code in (401, 403), path
    assert (await client.get(f"/v1/leads/{lead['id']}", headers=o)).status_code == 200
    await otp_login(client, "member@example.com")
    assert (await web_login(browser, "member@example.com")).status_code == 403
    # No management session was issued, so the pages send the browser to sign-in.
    assert (await browser.get(f"/admin/leads/{lead['id']}")).status_code == 303
    assert (await browser.get(f"/admin/events/{ev}/export")).status_code == 303
    # A member's native access to the lead is unchanged.
    m = auth((await otp_login(client, "member@example.com"))["access_token"])
    assert (await client.get(f"/v1/leads/{lead['id']}", headers=m)).status_code == 200


async def test_the_list_shows_capture_time_in_the_event_time_zone(browser, client):
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    o = auth(tok)
    r = await client.post(
        "/v1/events",
        json={"name": "Tokyo", "timezone": "Asia/Tokyo", "starts_at": "2026-05-04"},
        headers=o,
    )
    ev = r.json()["id"]
    await web_login(browser, "owner@example.com")
    await _ingest(client, o, ev, captured_at="2026-05-04T23:30:00+00:00", email="a@x.com")
    listed = await browser.get(f"/admin/events/{ev}/leads")
    # 23:30 UTC is the next morning in Tokyo; the column header names the zone once.
    assert re.search(r">May 5(, 2026)?, 8:30 AM<", listed.text), listed.text
    assert '<th scope="col">Captured (Tokyo time)</th>' in listed.text
    # The date filter is read in the event's zone too.
    assert (
        "1 of 1 matching" in (await browser.get(f"/admin/events/{ev}/leads?from=2026-05-05")).text
    )
    assert "0 of 0 matching" in (await browser.get(f"/admin/events/{ev}/leads?to=2026-05-04")).text


async def test_the_overview_links_to_leads_and_export(browser, client):
    o, ev = await _setup(browser, client)
    page = await browser.get(f"/admin/events/{ev}")
    assert f'href="/admin/events/{ev}/leads"' in page.text
    assert f'href="/admin/events/{ev}/export"' in page.text


async def test_a_refused_answer_keeps_every_other_typed_answer_and_stored_values(browser, client):
    """Scenario 12: a 422 on one question must not drop the entries for the others, or the next
    save would clear answers the admin never meant to touch."""
    o, ev = await _setup(browser, client)
    fields = {}
    for key, ftype in (("a_text", "text"), ("b_number", "number"), ("c_text", "text")):
        r = await client.post(
            f"/v1/events/{ev}/custom-fields",
            json={"key": key, "label": key, "field_type": ftype},
            headers=o,
        )
        fields[key] = r.json()
    lead = await _ingest(
        client,
        o,
        ev,
        email="ada@example.com",
        custom_values=[{"field_id": fields["c_text"]["id"], "key": "c_text", "value": "stored-c"}],
    )
    page = await browser.get(f"/admin/leads/{lead['id']}")
    r = await _post(
        browser,
        f"/admin/leads/{lead['id']}",
        page,
        **_form(
            lead,
            **{
                f"cf_{fields['a_text']['id']}": "typed-a",
                f"cf_{fields['b_number']['id']}": "abc",
                f"cf_{fields['c_text']['id']}": "typed-c",
            },
        ),
    )
    assert r.status_code == 422 and "Enter a number for b_number" in r.text
    assert 'value="typed-a"' in r.text and 'value="typed-c"' in r.text and 'value="abc"' in r.text
    for bad in ("nan", "inf", "1e400", "-Infinity"):
        r = await _post(
            browser,
            f"/admin/leads/{lead['id']}",
            page,
            **_form(lead, **{f"cf_{fields['b_number']['id']}": bad}),
        )
        assert r.status_code == 422, (bad, r.status_code)
    stored = (await client.get(f"/v1/leads/{lead['id']}", headers=o)).json()
    assert {cv["key"]: cv["value"] for cv in stored["custom_values"]} == {"c_text": "stored-c"}


async def test_event_scope_answers_are_left_alone_by_a_portal_save(browser, client):
    o, ev = await _setup(browser, client)
    r = await client.post(
        f"/v1/events/{ev}/custom-fields",
        json={"key": "booth", "label": "Booth", "field_type": "text", "scope": "event"},
        headers=o,
    )
    assert r.status_code == 201, r.text
    booth = r.json()
    lead = await _ingest(
        client,
        o,
        ev,
        email="ada@example.com",
        custom_values=[{"field_id": booth["id"], "key": "booth", "value": "keep-me"}],
    )
    page = await browser.get(f"/admin/leads/{lead['id']}")
    assert f'name="cf_{booth["id"]}"' not in page.text  # not a lead question: not on the form
    r = await _post(browser, f"/admin/leads/{lead['id']}", page, **_form(lead, notes="n"))
    assert r.status_code == 303, r.text
    after = (await client.get(f"/v1/leads/{lead['id']}", headers=o)).json()
    assert {cv["key"]: cv["value"] for cv in after["custom_values"]} == {"booth": "keep-me"}


async def test_clear_search_button_and_literal_wildcards(browser, client):
    o, ev = await _setup(browser, client)
    await _ingest(client, o, ev, email="a@x.com", company="100% Cotton")
    await _ingest(client, o, ev, email="b@x.com", company="Under_score")
    await _ingest(client, o, ev, email="c@x.com", company="Plain")
    page = await browser.get(f"/admin/events/{ev}/leads")
    r = await _post(browser, f"/admin/events/{ev}/leads/search", page, q="%")
    listed = await browser.get(r.headers["location"])
    assert "1 of 1 matching" in listed.text and "100% Cotton" in listed.text
    r = await _post(browser, f"/admin/events/{ev}/leads/search", listed, q="___")
    listed = await browser.get(r.headers["location"])
    assert "0 of 0 matching" in listed.text
    # The Clear button sends its own field alongside the typed term, as a browser does.
    r = await browser.post(
        f"/admin/events/{ev}/leads/search",
        headers={"Origin": ORIGIN},
        data={"csrf_token": csrf(listed), "q": "___", "clear": "1"},
    )
    assert r.status_code == 303, r.text
    listed = await browser.get(r.headers["location"])
    assert "3 of 3 matching" in listed.text


async def test_odd_dates_and_tampered_cursors_are_form_errors(browser, client):
    import base64

    o, ev = await _setup(browser, client)
    await _ingest(client, o, ev, email="a@x.com")
    base = f"/admin/events/{ev}/leads"
    for query in ("?to=9999-12-31", "?from=0001-01-01", "?from=1969-12-31"):
        r = await browser.get(base + query)
        assert r.status_code == 422 and "between 1970 and 2100" in r.text, query
        assert "a@x.com" in r.text  # the first page still renders
    for raw in (
        '["2026-05-04T10:00:00+00:00", 5]',
        f'["0001-01-01T00:00:00+14:00", "{uuid.uuid4()}"]',
        f'["2026-05-04T10:00:00", "{uuid.uuid4()}"]',
    ):
        cursor = base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")
        r = await browser.get(base + f"?cursor={cursor}")
        assert r.status_code == 422 and "page marker" in r.text, raw


@pytest.mark.filterwarnings("error::FutureWarning")
@pytest.mark.parametrize("cursor", ["ab+/", "////", "a+b/c+d/"])
def test_a_cursor_with_standard_base64_characters_is_refused_without_a_warning(cursor):
    # DEFECT PROOF (AI-5062). Python 3.15 warns that urlsafe_b64decode will discard '+' and
    # '/' in a future release; app.core.activity.decode_cursor now refuses them before it
    # decodes, but this sibling still hands them to the decoder. A hand-edited page marker
    # must be refused (LeadInvalid, the existing contract) without the warning.
    from app.core import leads

    with pytest.raises(leads.LeadInvalid):
        leads.decode_cursor(cursor)


async def test_json_export_bytes_are_identical_on_both_transports(browser, client):
    o, ev = await _setup(browser, client)
    await _ingest(client, o, ev, email="jose@example.com", first_name="José", company="Ünïcode")
    page = await browser.get(f"/admin/events/{ev}/export")
    r = await _post(browser, f"/admin/events/{ev}/export", page, format="json")
    api = await client.get(f"/v1/events/{ev}/export?format=json", headers=o)
    assert r.content == api.content and "José" in r.content.decode("utf-8")
    assert r.headers["content-type"].startswith("application/json")


async def test_an_event_holds_at_most_forty_active_questions(client):
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    o = auth(tok)
    ev = (await create_event(client, tok))["id"]
    for i in range(40):
        r = await client.post(
            f"/v1/events/{ev}/custom-fields",
            json={"key": f"q{i:02d}", "label": f"Q {i}", "field_type": "text"},
            headers=o,
        )
        assert r.status_code == 201, r.text
    r = await client.post(
        f"/v1/events/{ev}/custom-fields",
        json={"key": "q40", "label": "Q 40", "field_type": "text"},
        headers=o,
    )
    assert r.status_code == 422 and "at most 40 active questions" in r.json()["detail"]
