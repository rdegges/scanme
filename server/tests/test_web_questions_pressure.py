"""Hostile and lossy paths through the portal Questions page (spec FORM-1, PR 9).

`test_web_questions.py` covers the happy round trip and the ordinary refusals. This file covers
what the page must survive without saving the wrong thing: a stale revision on every action, the
ends of the reorder, the option rules reached through the form, retired-field tampering, access
that is taken away while the page is open, hostile text everywhere the page echoes it, the
transport limits, and the input nobody bounded.
"""

import asyncio
import re
import uuid

import pytest
from sqlalchemy import select, update

from app.database import SessionLocal
from app.models import AdminActivity, Event, EventCustomField, User
from tests.helpers import auth, create_event, otp_login
from tests.test_web_auth import ORIGIN, csrf, web_login
from tests.test_web_auth import browser as browser  # noqa: PLC0414 — reused fixture

HOSTILE = '"><script>alert(1)</script>'


async def _post(browser, ev, page, **data):
    return await browser.post(
        f"/admin/events/{ev}/questions",
        headers={"Origin": ORIGIN},
        data={"csrf_token": csrf(page), **data},
    )


async def _owner(client):
    token = (await otp_login(client, "owner@example.com"))["access_token"]
    return token, auth(token)


async def _add(client, o, ev, *, key, label=None, field_type="text", **body):
    r = await client.post(
        f"/v1/events/{ev}/custom-fields",
        json={"key": key, "label": label or key.title(), "field_type": field_type, **body},
        headers=o,
    )
    assert r.status_code == 201, r.text
    return r.json()


async def _fields(client, o, ev):
    r = await client.get(f"/v1/events/{ev}/custom-fields?include_retired=true", headers=o)
    assert r.status_code == 200, r.text
    return r.json()


async def _state(client, o, ev):
    """Everything a save could change, including the event revision."""
    event = (await client.get(f"/v1/events/{ev}", headers=o)).json()
    return {
        "revision": event["configuration_revision"],
        "fields": [
            (f["key"], f["label"], f["required"], f["options"], f["sort_order"], f["deleted_at"])
            for f in await _fields(client, o, ev)
        ],
    }


async def _activity() -> list[str]:
    async with SessionLocal() as db:
        rows = (await db.execute(select(AdminActivity.action))).scalars().all()
    return sorted(rows)


async def _open(browser, client):
    """An owner signed in to the portal, with an event holding two questions.

    Returns (headers, event_id, {key: field}, page) with the page built at the current revision.
    """
    token, o = await _owner(client)
    ev = (await create_event(client, token))["id"]
    budget = await _add(client, o, ev, key="budget_usd", label="Budget (USD)", field_type="number")
    interest = await _add(
        client,
        o,
        ev,
        key="interest",
        label="Interest",
        field_type="single_select",
        options=["Platform", "Pricing"],
        sort_order=1,
    )
    await web_login(browser, "owner@example.com")
    page = await browser.get(f"/admin/events/{ev}/questions")
    assert page.status_code == 200
    return o, ev, {"budget_usd": budget, "interest": interest}, page


# --- the revision precondition, on every action ------------------------------------------- #


@pytest.mark.parametrize("action", ["edit", "move_down", "retire", "restore"])
async def test_every_action_refuses_a_stale_revision_and_changes_nothing(browser, client, action):
    """EVT-3 through the Questions page: a form built at an older revision must be refused with
    the current list, whichever button was pressed — not merged into someone else's change."""
    o, ev, fields, page = await _open(browser, client)
    if action == "restore":
        fid = fields["interest"]["id"]
        r = await client.delete(f"/v1/events/{ev}/custom-fields/{fid}", headers=o)
        assert r.status_code == 204, r.text
    target = fields["interest" if action != "move_down" else "budget_usd"]
    before = await _state(client, o, ev)
    body = {"field_id": target["id"], "action": action}
    if action == "edit":
        body |= {"label": "Renamed", "options": "Platform\nPricing\nSupport", "required": "on"}
    # The page was rendered at revision 3 (or 4 after the retirement); submit revision 2.
    r = await _post(browser, ev, page, expected_revision=str(before["revision"] - 1), **body)
    assert r.status_code == 409, r.text
    assert "changed this event first" in r.text
    assert f'name="expected_revision" value="{before["revision"]}"' in r.text
    assert await _state(client, o, ev) == before


async def test_moving_past_the_first_and_last_positions_changes_nothing(browser, client):
    """The ends of the list are reachable by keyboard, script, and a stale page. Neither end may
    reorder anything, invent a revision, or write an activity record; a fresh no-op redirects
    without a "Saved" flash, and a stale one is the honest conflict."""
    o, ev, fields, page = await _open(browser, client)
    before = await _state(client, o, ev)
    actions_before = await _activity()
    for action, key in (("move_up", "budget_usd"), ("move_down", "interest")):
        r = await _post(
            browser,
            ev,
            page,
            expected_revision=str(before["revision"]),
            action=action,
            field_id=fields[key]["id"],
        )
        assert r.status_code == 303, r.text
        assert r.headers["location"].endswith("/questions")  # no "Saved" for a non-change
        assert await _state(client, o, ev) == before
    # A stale revision at the ends is still a conflict, not a quiet 303.
    r = await _post(
        browser,
        ev,
        page,
        expected_revision="1",
        action="move_up",
        field_id=fields["budget_usd"]["id"],
    )
    assert r.status_code == 409, r.text
    assert await _state(client, o, ev) == before
    assert await _activity() == actions_before


# --- refusals must not save half the change ------------------------------------------------ #


async def test_a_refused_option_change_does_not_save_the_label_and_required_with_it(
    browser, client
):
    """One submit is one change. The inline editor posts label, options, and required together;
    if the option rule refuses the save, the label and the required flag must not be written
    either — a 422 that persists two of three fields (without moving the revision or writing an
    activity record) is a lie to the admin and a silent divergence for every phone."""
    o, ev, fields, page = await _open(browser, client)
    before = await _state(client, o, ev)
    r = await _post(
        browser,
        ev,
        page,
        expected_revision=str(before["revision"]),
        action="edit",
        field_id=fields["interest"]["id"],
        label="Renamed by mistake",
        options="Platform",  # drops "Pricing": refused by FORM-1
        required="on",
    )
    assert r.status_code == 422 and "removed or renamed" in r.text
    assert await _state(client, o, ev) == before


@pytest.mark.parametrize(
    ("case", "options"),
    [
        ("removed", "Platform"),
        ("renamed", "Platform\nPricing!"),
        ("emptied", ""),
        ("blank lines only", "   \n\t"),
        ("duplicated", "Platform\nPricing\nPlatform"),
    ],
)
async def test_the_option_rules_hold_through_the_form(browser, client, case, options):
    """FORM-1's option contract is the core's, not the API schema's: reaching it through the
    textarea must refuse the same edits and keep the stored list exactly as it was."""
    o, ev, fields, page = await _open(browser, client)
    before = await _state(client, o, ev)
    r = await _post(
        browser,
        ev,
        page,
        expected_revision=str(before["revision"]),
        action="edit",
        field_id=fields["interest"]["id"],
        label="Interest",  # unchanged, so only the option rule can refuse this save
        options=options,
        required="",
    )
    assert r.status_code == 422, (case, r.status_code, r.text[:400])
    assert await _state(client, o, ev) == before


async def test_appending_and_reordering_options_is_allowed_through_the_form(browser, client):
    """The other half of the rule: the page must still be able to make the changes FORM-1 allows."""
    o, ev, fields, page = await _open(browser, client)
    rev = (await _state(client, o, ev))["revision"]
    r = await _post(
        browser,
        ev,
        page,
        expected_revision=str(rev),
        action="edit",
        field_id=fields["interest"]["id"],
        label="Interest",
        options="Pricing\n Platform \nSupport",  # reorder, trim, append
        required="on",
    )
    assert r.status_code == 303, r.text
    stored = {f["key"]: f for f in await _fields(client, o, ev)}["interest"]
    assert stored["options"] == ["Pricing", "Platform", "Support"]
    assert stored["required"] is True
    assert (await _state(client, o, ev))["revision"] == rev + 1


async def test_a_multi_select_option_with_a_comma_is_refused_through_the_form(browser, client):
    """The iOS multi-select encoding joins selections with commas, so a comma in an option would
    be indistinguishable from two answers."""
    token, o = await _owner(client)
    ev = (await create_event(client, token))["id"]
    field = await _add(
        client, o, ev, key="tags", field_type="multi_select", options=["Dev"], label="Tags"
    )
    await web_login(browser, "owner@example.com")
    page = await browser.get(f"/admin/events/{ev}/questions")
    before = await _state(client, o, ev)
    r = await _post(
        browser,
        ev,
        page,
        expected_revision=str(before["revision"]),
        action="edit",
        field_id=field["id"],
        label="Tags",
        options="Dev\nSec, Ops",
        required="",
    )
    assert r.status_code == 422 and "comma" in r.text
    assert await _state(client, o, ev) == before
    # And on the way in, through the add form.
    r = await _post(
        browser,
        ev,
        page,
        expected_revision=str(before["revision"]),
        action="add",
        label="Regions",
        field_type="multi_select",
        options="EMEA\nAPAC, Japan",
        required="",
    )
    assert r.status_code == 422 and "comma" in r.text
    assert await _state(client, o, ev) == before


# --- retired questions --------------------------------------------------------------------- #


@pytest.mark.parametrize("action", ["edit", "retire", "move_up", "move_down"])
async def test_a_retired_question_cannot_be_edited_moved_or_retired_again(browser, client, action):
    """A retired definition is frozen: the only thing that may happen to it is a restore."""
    o, ev, fields, page = await _open(browser, client)
    assert (
        await client.delete(f"/v1/events/{ev}/custom-fields/{fields['interest']['id']}", headers=o)
    ).status_code == 204
    before = await _state(client, o, ev)
    page = await browser.get(f"/admin/events/{ev}/questions")
    body = {"field_id": fields["interest"]["id"], "action": action}
    if action == "edit":
        body |= {"label": "Back from the dead", "options": "Platform\nPricing", "required": "on"}
    r = await _post(browser, ev, page, expected_revision=str(before["revision"]), **body)
    assert r.status_code == 404, (action, r.status_code)
    assert await _state(client, o, ev) == before


async def test_restore_only_applies_to_this_events_retired_questions(browser, client):
    """Restore reuses an existing row by id; an active field, a stranger's field, or a made-up id
    must not become one."""
    o, ev, fields, page = await _open(browser, client)
    other = (await create_event(client, (await _owner(client))[0], name="Other"))["id"]
    stranger = await _add(client, o, other, key="stranger", label="Stranger")
    before = await _state(client, o, ev)
    for field_id in (fields["budget_usd"]["id"], stranger["id"], str(uuid.uuid4())):
        r = await _post(
            browser,
            ev,
            page,
            expected_revision=str(before["revision"]),
            action="restore",
            field_id=field_id,
        )
        assert r.status_code == 404, (field_id, r.status_code)
        assert await _state(client, o, ev) == before
    assert (await _state(client, o, other))["fields"][0][0] == "stranger"


async def test_a_question_id_from_another_event_cannot_be_edited_through_this_event(
    browser, client
):
    """The event in the URL is the authority; a field id from elsewhere must not be found."""
    o, ev, fields, page = await _open(browser, client)
    other = (await create_event(client, (await _owner(client))[0], name="Other"))["id"]
    stranger = await _add(client, o, other, key="stranger", label="Stranger")
    before = await _state(client, o, other)
    r = await _post(
        browser,
        ev,
        page,
        expected_revision=str((await _state(client, o, ev))["revision"]),
        action="edit",
        field_id=stranger["id"],
        label="Taken over",
        required="on",
    )
    assert r.status_code == 404, r.text
    assert await _state(client, o, other) == before


# --- access -------------------------------------------------------------------------------- #


async def _db_state(ev: str) -> list[tuple]:
    """The same snapshot as `_state`, read as the database sees it (no API role needed)."""
    async with SessionLocal() as db:
        rows = (
            await db.execute(
                select(
                    EventCustomField.key,
                    EventCustomField.label,
                    EventCustomField.required,
                    EventCustomField.options,
                    EventCustomField.sort_order,
                    EventCustomField.deleted_at,
                ).where(EventCustomField.event_id == uuid.UUID(ev))
            )
        ).all()
        revision = (
            await db.execute(
                select(Event.configuration_revision).where(Event.id == uuid.UUID(ev))
            )
        ).scalar_one()
    return [revision, sorted(tuple(r) for r in rows)]


async def test_a_role_taken_away_stops_the_next_save(browser, client):
    """Section 3: members get the access-denied page. A page opened while the account still had
    management access must not be able to save after the role is removed."""
    o, ev, fields, page = await _open(browser, client)
    before = await _db_state(ev)
    revision = (await _state(client, o, ev))["revision"]
    async with SessionLocal() as db, db.begin():
        await db.execute(
            update(User).where(User.email == "owner@example.com").values(role="member")
        )
    assert (await browser.get(f"/admin/events/{ev}/questions")).status_code == 403
    r = await _post(
        browser,
        ev,
        page,
        expected_revision=str(revision),
        action="retire",
        field_id=fields["interest"]["id"],
    )
    assert r.status_code == 403, r.text
    assert await _db_state(ev) == before


async def test_a_signed_out_browser_cannot_read_or_change_the_questions(browser, client):
    o, ev, fields, page = await _open(browser, client)
    before = await _state(client, o, ev)
    token = csrf(page)
    await browser.post(
        "/admin/auth/logout", headers={"Origin": ORIGIN}, data={"csrf_token": token}
    )
    r = await browser.get(f"/admin/events/{ev}/questions")
    assert r.status_code == 303 and r.headers["location"] == "/admin/auth/sign-in"
    r = await browser.post(
        f"/admin/events/{ev}/questions",
        headers={"Origin": ORIGIN},
        data={
            "csrf_token": token,
            "expected_revision": str(before["revision"]),
            "action": "retire",
            "field_id": fields["interest"]["id"],
        },
    )
    assert r.status_code in (401, 403), r.status_code
    assert await _state(client, o, ev) == before


# --- transport ----------------------------------------------------------------------------- #


async def test_the_form_transport_refuses_forged_and_oversized_submissions(browser, client):
    """Section 4: same-origin form posts only, bounded body, bounded field count."""
    o, ev, fields, page = await _open(browser, client)
    before = await _state(client, o, ev)
    good = {
        "expected_revision": str(before["revision"]),
        "action": "retire",
        "field_id": fields["interest"]["id"],
    }
    url = f"/admin/events/{ev}/questions"

    wrong_token = await browser.post(
        url, headers={"Origin": ORIGIN}, data={"csrf_token": "not-the-token", **good}
    )
    assert wrong_token.status_code == 403 and "could not be verified" in wrong_token.text

    no_token = await browser.post(url, headers={"Origin": ORIGIN}, data=good)
    assert no_token.status_code == 403

    foreign = await browser.post(
        url, headers={"Origin": "https://evil.example"}, data={"csrf_token": csrf(page), **good}
    )
    assert foreign.status_code == 403

    doubled = await browser.post(
        url,
        headers=[
            ("Origin", ORIGIN),
            ("Origin", ORIGIN),
            ("Content-Type", "application/x-www-form-urlencoded"),
        ],
        content=f"csrf_token={csrf(page)}&action=retire".encode(),
    )
    assert doubled.status_code == 403

    as_json = await browser.post(url, headers={"Origin": ORIGIN}, json={"csrf_token": csrf(page)})
    assert as_json.status_code == 422

    huge = await browser.post(
        url,
        headers={"Origin": ORIGIN},
        data={
            "csrf_token": csrf(page),
            "expected_revision": str(before["revision"]),
            "action": "add",
            "label": "Huge",
            "field_type": "single_select",
            "options": "\n".join(f"option {i} {'x' * 40}" for i in range(500)),
        },
    )
    assert huge.status_code == 413, huge.status_code

    stuffed = await browser.post(
        url,
        headers={"Origin": ORIGIN},
        data={"csrf_token": csrf(page), **good, **{f"extra{i}": str(i) for i in range(12)}},
    )
    assert stuffed.status_code == 422, stuffed.status_code

    # Nothing above may have retired the question.
    assert await _state(client, o, ev) == before


async def test_no_get_ever_changes_a_question(browser, client):
    """A prefetch, a pasted link, or a crawler following a crafted query string changes nothing."""
    o, ev, fields, page = await _open(browser, client)
    before = await _state(client, o, ev)
    fid = fields["interest"]["id"]
    for query in (
        f"?action=retire&field_id={fid}&expected_revision=3",
        f"?action=move_down&field_id={fid}&expected_revision=3",
        "?saved=99",
        "?action=add&label=Sneaky&field_type=text&expected_revision=3",
    ):
        r = await browser.get(f"/admin/events/{ev}/questions{query}")
        assert r.status_code == 200, (query, r.status_code)
        assert await _state(client, o, ev) == before
    # The saved banner is tied to the revision the redirect carried, not to any number.
    stale_banner = await browser.get(f"/admin/events/{ev}/questions?saved=99")
    assert "Questions saved." not in stale_banner.text


# --- text the admin controls ---------------------------------------------------------------- #


async def test_hostile_text_is_escaped_everywhere_the_page_echoes_it(browser, client):
    """A question label is explanatory text, never HTML (FORM-1). It is echoed into an input
    value, a button's aria-label, a textarea, and the preview; every one of those must escape."""
    token, o = await _owner(client)
    ev = (await create_event(client, token))["id"]
    await _add(
        client,
        o,
        ev,
        key="hostile",
        label=HOSTILE,
        field_type="single_select",
        options=['<img src=x onerror=alert(1)>', 'A & B', '"quoted"'],
    )
    await web_login(browser, "owner@example.com")
    page = await browser.get(f"/admin/events/{ev}/questions")
    assert page.status_code == 200
    body = page.text
    assert "<script>alert(1)</script>" not in body
    assert "<img src=x" not in body
    assert body.count("&lt;script&gt;alert(1)&lt;/script&gt;") >= 3  # input, aria-labels, preview
    assert "&lt;img src=x onerror=alert(1)&gt;" in body  # textarea and preview
    assert "&amp; B" in body and "&#34;quoted&#34;" in body
    # The same text echoed back into the add form after a refusal (a select with no options).
    refused = await _post(
        browser,
        ev,
        page,
        expected_revision="2",
        action="add",
        label=HOSTILE,
        field_type="single_select",
        options="",
        required="",
    )
    assert refused.status_code == 422, refused.status_code
    assert "<script>alert(1)</script>" not in refused.text
    assert refused.text.count("&lt;script&gt;alert(1)&lt;/script&gt;") >= 4  # draft + stored


async def test_a_control_character_in_a_label_is_refused_not_stored(browser, client):
    """A NUL byte reaches Postgres as a 500 if it is not refused first."""
    o, ev, fields, page = await _open(browser, client)
    before = await _state(client, o, ev)
    for label in ("Bad\x00label", "Two\nlines", "Tab\there"):
        r = await _post(
            browser,
            ev,
            page,
            expected_revision=str(before["revision"]),
            action="add",
            label=label,
            field_type="text",
            options="",
            required="",
        )
        assert r.status_code == 422, (repr(label), r.status_code)
        assert await _state(client, o, ev) == before


# --- the derived key ------------------------------------------------------------------------ #


@pytest.mark.parametrize(
    ("label", "key"),
    [
        ("  Budget (USD)  ", "budget_usd"),
        # ScanmeKitChecks in this PR asserts CustomFieldKey.slug("Café  Größe?") == "cafe_grosse".
        ("Café  Größe?", "cafe_grosse"),
        ("2026 plans", "2026_plans"),
        ("___", None),  # nothing to derive a key from
        ("???", None),
        ("Бюджет", None),  # no ASCII letters survive the fold
        ("😀", None),
    ],
)
async def test_the_key_is_derived_from_the_question_the_way_the_phone_derives_it(
    browser, client, label, key
):
    """FORM-1: new keys use the mobile slug convention, and the export column is that key."""
    token, o = await _owner(client)
    ev = (await create_event(client, token))["id"]
    await web_login(browser, "owner@example.com")
    page = await browser.get(f"/admin/events/{ev}/questions")
    r = await _post(
        browser,
        ev,
        page,
        expected_revision="1",
        action="add",
        label=label,
        field_type="text",
        options="",
        required="",
    )
    if key is None:
        assert r.status_code == 422, r.status_code
        assert await _fields(client, o, ev) == []
    else:
        assert r.status_code == 303, r.text
        stored = (await _fields(client, o, ev))[0]
        assert stored["key"] == key
        assert stored["label"] == label.strip()


async def test_two_questions_that_derive_the_same_key_are_refused_not_merged(browser, client):
    """Distinct questions must not share an export column. The second one is refused, and the
    message has to be enough for an admin to understand why."""
    token, o = await _owner(client)
    ev = (await create_event(client, token))["id"]
    await web_login(browser, "owner@example.com")
    page = await browser.get(f"/admin/events/{ev}/questions")
    assert (
        await _post(
            browser,
            ev,
            page,
            expected_revision="1",
            action="add",
            label="Budget (USD)",
            field_type="text",
            options="",
            required="",
        )
    ).status_code == 303
    page = await browser.get(f"/admin/events/{ev}/questions")
    r = await _post(
        browser,
        ev,
        page,
        expected_revision="2",
        action="add",
        label="Budget: USD!",
        field_type="number",
        options="",
        required="",
    )
    assert r.status_code == 409 and "already exists" in r.text
    assert [f["key"] for f in await _fields(client, o, ev)] == ["budget_usd"]
    # Long questions are truncated to 80 characters before the comparison, so two different
    # long questions can collide on a key neither admin ever typed.
    long_a = "Which of the following budget ranges best describes your annual spend today"
    r = await _post(
        browser,
        ev,
        page,
        expected_revision="2",
        action="add",
        label=long_a,
        field_type="text",
        options="",
        required="",
    )
    assert r.status_code == 303, r.text
    keys = [f["key"] for f in await _fields(client, o, ev)]
    assert max(len(k) for k in keys) <= 80
    page = await browser.get(f"/admin/events/{ev}/questions")
    r = await _post(
        browser,
        ev,
        page,
        expected_revision="3",
        action="add",
        label=long_a + " in euros",
        field_type="text",
        options="",
        required="",
    )
    assert r.status_code in (303, 409), r.status_code


async def test_a_label_at_and_over_the_limit(browser, client):
    o, ev, fields, page = await _open(browser, client)
    rev = (await _state(client, o, ev))["revision"]
    at_limit = "a" * 120
    r = await _post(
        browser,
        ev,
        page,
        expected_revision=str(rev),
        action="add",
        label=at_limit,
        field_type="text",
        options="",
        required="",
    )
    assert r.status_code == 303, r.text
    page = await browser.get(f"/admin/events/{ev}/questions")
    r = await _post(
        browser,
        ev,
        page,
        expected_revision=str(rev + 1),
        action="add",
        label="b" * 121,
        field_type="text",
        options="",
        required="",
    )
    assert r.status_code == 422
    assert sorted(f["label"] for f in await _fields(client, o, ev)) == sorted(
        ["Budget (USD)", "Interest", at_limit]
    )


# --- what the page does not tell the admin -------------------------------------------------- #


async def test_the_add_form_says_when_it_restored_a_retired_question(browser, client):
    """Adding a question whose derived key matches a RETIRED one resurrects that row (same UUID,
    so every historical answer under it comes back into the export). That is FORM-1's reserved
    key at work, and the flash tells the admin what happened."""
    o, ev, fields, page = await _open(browser, client)
    retired_id = fields["interest"]["id"]
    assert (
        await client.delete(f"/v1/events/{ev}/custom-fields/{retired_id}", headers=o)
    ).status_code == 204
    page = await browser.get(f"/admin/events/{ev}/questions")
    rev = (await _state(client, o, ev))["revision"]
    r = await _post(
        browser,
        ev,
        page,
        expected_revision=str(rev),
        action="add",
        label="Interest",
        field_type="single_select",
        options="Platform\nPricing\nSupport",
        required="on",
    )
    assert r.status_code == 303, r.text
    landed = await browser.get(r.headers["location"])
    back = {f["key"]: f for f in await _fields(client, o, ev)}["interest"]
    assert back["id"] == retired_id and back["deleted_at"] is None
    assert "had been retired under the same key" in landed.text
    assert "<code>interest</code>" in landed.text


async def test_options_typed_for_a_text_question_are_ignored(browser, client):
    """The add form shows the Options box for every answer type; options typed before choosing
    "Text" are dropped, never stored on a type that has no options (and the API refuses them
    outright)."""
    o, ev, fields, page = await _open(browser, client)
    rev = (await _state(client, o, ev))["revision"]
    r = await _post(
        browser,
        ev,
        page,
        expected_revision=str(rev),
        action="add",
        label="Notes",
        field_type="text",
        options="Platform\nPricing",
        required="",
    )
    assert r.status_code == 303, r.text
    stored = {f["key"]: f for f in await _fields(client, o, ev)}["notes"]
    assert stored["field_type"] == "text"
    assert stored["options"] is None
    landed = await browser.get(r.headers["location"])
    assert f'id="options-{stored["id"]}"' not in landed.text  # no options box for text
    r = await client.post(
        f"/v1/events/{ev}/custom-fields",
        json={"key": "notes2", "label": "N", "field_type": "text", "options": ["x"]},
        headers=o,
    )
    assert r.status_code == 422 and "Only choice questions have options" in r.text


async def test_options_are_bounded_in_count_and_length(browser, client):
    """`_clean_options` caps a question at 50 options of at most 120 characters each; a phone
    picker and the preview render every one of them."""
    o, ev, fields, page = await _open(browser, client)
    rev = (await _state(client, o, ev))["revision"]
    many = "\n".join(f"Option {i}" for i in range(200))
    r = await _post(
        browser,
        ev,
        page,
        expected_revision=str(rev),
        action="add",
        label="Many",
        field_type="single_select",
        options=many,
        required="",
    )
    assert r.status_code == 422 and "at most 50 options" in r.text
    assert "many" not in {f["key"] for f in await _fields(client, o, ev)}
    r = await _post(
        browser,
        ev,
        page,
        expected_revision=str(rev),
        action="add",
        label="One long one",
        field_type="single_select",
        options="x" * 12_000,
        required="",
    )
    assert r.status_code == 422 and "at most 120 characters" in r.text
    fifty = "\n".join(f"Option {i}" for i in range(50))
    r = await _post(
        browser,
        ev,
        page,
        expected_revision=str(rev),
        action="add",
        label="Fifty",
        field_type="single_select",
        options=fifty,
        required="",
    )
    assert r.status_code == 303, r.text
    assert len({f["key"]: f for f in await _fields(client, o, ev)}["fifty"]["options"]) == 50


# --- the page's own controls ---------------------------------------------------------------- #


def _buttons(html: str, action: str) -> list[str]:
    return re.findall(rf'<button[^>]*value="{action}"[^>]*>', html)


async def test_the_move_buttons_are_disabled_at_the_ends_of_the_list(browser, client):
    """The template disables Move up on the first question and Move down on the last; a control
    that looks available but does nothing is how the silent no-op above gets reached."""
    o, ev, fields, page = await _open(browser, client)
    ups, downs = _buttons(page.text, "move_up"), _buttons(page.text, "move_down")
    assert len(ups) == len(downs) == 2, (ups, downs)
    assert "disabled" in ups[0] and "disabled" not in ups[1]
    assert "disabled" in downs[-1], downs
    assert "disabled" not in downs[0]


async def test_each_portal_action_records_one_administration_record(browser, client):
    """ACT-1: every configuration change made in the portal is attributable afterwards."""
    o, ev, fields, page = await _open(browser, client)
    async with SessionLocal() as db, db.begin():
        await db.execute(AdminActivity.__table__.delete())
    rev = (await _state(client, o, ev))["revision"]
    steps = [
        dict(action="add", label="Notes", field_type="text", options="", required=""),
        dict(action="edit", field_id=fields["budget_usd"]["id"], label="Budget", required="on"),
        dict(action="move_down", field_id=fields["budget_usd"]["id"]),
        dict(action="retire", field_id=fields["interest"]["id"]),
        dict(action="restore", field_id=fields["interest"]["id"]),
    ]
    for step in steps:
        page = await browser.get(f"/admin/events/{ev}/questions")
        r = await _post(browser, ev, page, expected_revision=str(rev), **step)
        assert r.status_code == 303, (step["action"], r.status_code, r.text[:300])
        rev += 1
    assert await _activity() == sorted(
        [
            "custom_field.created",
            "custom_field.updated",
            "custom_field.reordered",
            "custom_field.retired",
            "custom_field.restored",
        ]
    )
    async with SessionLocal() as db:
        actors = (await db.execute(select(AdminActivity.actor_id).distinct())).scalars().all()
        owner_id = (
            await db.execute(select(User.id).where(User.email == "owner@example.com"))
        ).scalar_one()
    assert actors == [owner_id]


async def test_two_admins_adding_the_same_question_at_once_leave_one_field(client):
    """`add_field` claims the event lock makes concurrent adds of one key serialize into a
    conflict rather than a 500 on the unique index. Both submissions omit the precondition, so
    only the lock can decide."""
    token, o = await _owner(client)
    ev = (await create_event(client, token))["id"]
    body = {"key": "budget_usd", "label": "Budget (USD)", "field_type": "text"}
    results = await asyncio.gather(
        client.post(f"/v1/events/{ev}/custom-fields", json=body, headers=o),
        client.post(f"/v1/events/{ev}/custom-fields", json=body, headers=o),
    )
    codes = sorted(r.status_code for r in results)
    assert codes == [201, 409], [(r.status_code, r.text) for r in results]
    assert [f["key"] for f in await _fields(client, o, ev)] == ["budget_usd"]
    async with SessionLocal() as db:
        event = (await db.execute(select(Event).where(Event.id == uuid.UUID(ev)))).scalar_one()
        count = len(
            (
                await db.execute(
                    select(EventCustomField).where(EventCustomField.event_id == uuid.UUID(ev))
                )
            )
            .scalars()
            .all()
        )
    assert event.configuration_revision == 2 and count == 1


async def test_the_add_form_is_covered_by_the_unsaved_changes_warning(browser, client):
    """Spec section 4: "Navigation warns about unsaved changes." `forms.js` only watches forms
    that carry `data-warn-unsaved`, and the Add a question form does not have the attribute, so
    a typed-but-unsaved question is lost silently — on a new event there is no such form on the
    page at all, dirty or not."""
    token, o = await _owner(client)
    ev = (await create_event(client, token))["id"]
    await web_login(browser, "owner@example.com")
    page = await browser.get(f"/admin/events/{ev}/questions")
    assert 'src="/admin/static/forms.js"' in page.text  # the warning script is loaded
    assert "data-warn-unsaved" in page.text
    refused = await _post(
        browser,
        ev,
        page,
        expected_revision="1",
        action="add",
        label="Half typed",
        field_type="single_select",
        options="",
        required="",
    )
    assert refused.status_code == 422
    assert 'data-warn-unsaved="dirty"' in refused.text


async def test_a_refused_inline_edit_stays_in_its_own_row(browser, client):
    """A refused or conflicted inline edit comes back in the row it was typed in; the Add form
    stays empty, so the next "Add question" cannot create a second question from that text."""
    o, ev, fields, page = await _open(browser, client)
    before = await _state(client, o, ev)
    r = await _post(
        browser,
        ev,
        page,
        expected_revision=str(before["revision"]),
        action="edit",
        field_id=fields["interest"]["id"],
        label="Product interest",
        options="Platform",  # refused: drops an option
        required="",
    )
    assert r.status_code == 422
    add_form = re.search(r'<input id="new-label"[^>]*>', r.text).group(0)
    assert 'value=""' in add_form, add_form
    row = re.search(rf'<input id="label-{fields["interest"]["id"]}"[^>]*>', r.text).group(0)
    assert 'value="Product interest"' in row, row
    # The same leak on the conflict path.
    r = await _post(
        browser,
        ev,
        page,
        expected_revision="1",
        action="edit",
        field_id=fields["interest"]["id"],
        label="Typed in the row editor",
        options="Platform\nPricing",
        required="",
    )
    assert r.status_code == 409
    add_form = re.search(r'<input id="new-label"[^>]*>', r.text).group(0)
    assert 'value=""' in add_form, add_form
    row = re.search(rf'<input id="label-{fields["interest"]["id"]}"[^>]*>', r.text).group(0)
    assert 'value="Typed in the row editor"' in row, row


@pytest.mark.parametrize(
    ("field_type", "options"),
    [("text", ""), ("multi_select", "Platform\nPricing"), ("single_select", "Platform")],
)
async def test_a_restore_may_not_change_the_definition_it_restores(
    browser, client, field_type, options
):
    """FORM-1: a restore keeps the same UUID, key, type, and scope, and preserves every old
    select value — otherwise answers already stored under that key change meaning. Adding a
    question whose derived key matches a retired one must be refused when the definition
    differs, with a message that tells the admin to use a new key."""
    o, ev, fields, page = await _open(browser, client)
    fid = fields["interest"]["id"]
    retired = await client.delete(f"/v1/events/{ev}/custom-fields/{fid}", headers=o)
    assert retired.status_code == 204, retired.text
    page = await browser.get(f"/admin/events/{ev}/questions")
    before = await _state(client, o, ev)
    r = await _post(
        browser,
        ev,
        page,
        expected_revision=str(before["revision"]),
        action="add",
        label="Interest",
        field_type=field_type,
        options=options,
        required="",
    )
    assert r.status_code == 409, (field_type, r.status_code)
    assert "restore it from the Retired list" in r.text
    assert await _state(client, o, ev) == before


async def test_a_malformed_field_id_is_refused_before_anything_is_looked_up(browser, client):
    o, ev, fields, page = await _open(browser, client)
    before = await _state(client, o, ev)
    for action in ("edit", "retire", "move_up", "restore"):
        r = await _post(
            browser,
            ev,
            page,
            expected_revision=str(before["revision"]),
            action=action,
            field_id="not-a-uuid",
            label="X",
        )
        assert r.status_code == 422, (action, r.status_code)
    assert await _state(client, o, ev) == before


async def test_the_same_refused_edit_through_the_api_rolls_back(client):
    """The other half of the partial-write finding above: the native API raises out of the
    request transaction, so the identical refusal keeps the label and the required flag. The
    difference is the portal handler, which catches `EventInvalid` and then returns normally —
    `get_db` commits everything the refused call already assigned."""
    token, o = await _owner(client)
    ev = (await create_event(client, token))["id"]
    field = await _add(
        client,
        o,
        ev,
        key="interest",
        label="Interest",
        field_type="single_select",
        options=["Platform", "Pricing"],
    )
    before = await _state(client, o, ev)
    r = await client.patch(
        f"/v1/events/{ev}/custom-fields/{field['id']}",
        json={"label": "Renamed by mistake", "required": True, "options": ["Platform"]},
        headers=o,
    )
    assert r.status_code == 422, r.text
    assert await _state(client, o, ev) == before
