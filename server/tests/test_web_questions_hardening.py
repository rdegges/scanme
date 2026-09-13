"""The Questions page under pressure (spec FORM-1/FORM-2, scenario 4): stale forms, gaps a
phone left in the sort orders, a key that revives a retired question, a refused edit that must
not leak into the Add form, and legacy rows the editor has to render anyway."""

import uuid

from sqlalchemy import select, update

from app.database import SessionLocal
from app.models import EventCustomField
from tests.helpers import auth, create_event, otp_login
from tests.test_web_auth import ORIGIN, csrf, web_login
from tests.test_web_auth import browser as browser  # noqa: PLC0414 — reused fixture


async def _post(browser, path, page, **data):
    return await browser.post(
        path, headers={"Origin": ORIGIN}, data={"csrf_token": csrf(page), **data}
    )


async def _setup(browser, client):
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    o = auth(tok)
    ev = (await create_event(client, tok))["id"]
    await web_login(browser, "owner@example.com")
    return o, ev


async def _add(client, o, ev, key, **over):
    body = {"key": key, "label": key.title(), "field_type": "text", **over}
    r = await client.post(f"/v1/events/{ev}/custom-fields", json=body, headers=o)
    assert r.status_code == 201, r.text
    return r.json()


async def _revision(client, o, ev):
    return (await client.get(f"/v1/events/{ev}", headers=o)).json()["configuration_revision"]


async def test_a_stale_move_is_a_conflict_whatever_happened_meanwhile(browser, client):
    """Two stale-form shapes that used to slip past the revision check: the moved question was
    retired by a colleague (404 before), and the moved question is now first so the move is a
    no-op (a "Saved" flash before). Both are the honest conflict page and nothing changes."""
    o, ev = await _setup(browser, client)
    a = await _add(client, o, ev, "a", sort_order=0)
    b = await _add(client, o, ev, "b", sort_order=1)
    page = await browser.get(f"/admin/events/{ev}/questions")
    stale = await _revision(client, o, ev)
    # A colleague retires b from a phone; the open page still shows it.
    r = await client.delete(f"/v1/events/{ev}/custom-fields/{b['id']}", headers=o)
    assert r.status_code == 204
    r = await _post(
        browser,
        f"/admin/events/{ev}/questions",
        page,
        expected_revision=str(stale),
        action="move_up",
        field_id=b["id"],
    )
    assert r.status_code == 409 and "changed this event first" in r.text, r.text
    # A colleague moves a to the top; the stale page's "Move up" on a is now a no-op.
    now = await _revision(client, o, ev)
    r = await client.put(
        f"/v1/events/{ev}/custom-fields/order",
        json={"expected_revision": now, "field_ids": [a["id"]]},
        headers=o,
    )
    assert r.status_code == 200, r.text
    r = await _post(
        browser,
        f"/admin/events/{ev}/questions",
        page,
        expected_revision=str(stale),
        action="move_up",
        field_id=a["id"],
    )
    assert r.status_code == 409, r.text
    assert "Saved" not in r.text.split("<h1>")[1]
    # A fresh no-op move (already first) changes nothing and says nothing.
    page = await browser.get(f"/admin/events/{ev}/questions")
    before = await _revision(client, o, ev)
    r = await _post(
        browser,
        f"/admin/events/{ev}/questions",
        page,
        expected_revision=str(before),
        action="move_up",
        field_id=a["id"],
    )
    assert r.status_code == 303 and r.headers["location"].endswith("/questions"), r.headers
    assert await _revision(client, o, ev) == before


async def test_a_new_question_lands_after_the_highest_sort_order(browser, client):
    """Phones send arbitrary sort orders (10, 20, ...). Appending at `len(fields)` would slot a
    new question into the gap; it must come last, and so must a restored one."""
    o, ev = await _setup(browser, client)
    await _add(client, o, ev, "a", sort_order=10)
    await _add(client, o, ev, "b", sort_order=20)
    page = await browser.get(f"/admin/events/{ev}/questions")
    r = await _post(
        browser,
        f"/admin/events/{ev}/questions",
        page,
        expected_revision=str(await _revision(client, o, ev)),
        action="add",
        label="C",
        field_type="text",
        options="",
        required="",
    )
    assert r.status_code == 303, r.text
    detail = (await client.get(f"/v1/events/{ev}", headers=o)).json()
    assert [f["key"] for f in detail["custom_fields"]] == ["a", "b", "c"]
    c = detail["custom_fields"][2]
    assert (
        await client.delete(f"/v1/events/{ev}/custom-fields/{c['id']}", headers=o)
    ).status_code == 204
    await _add(client, o, ev, "d", sort_order=30)
    page = await browser.get(f"/admin/events/{ev}/questions")
    r = await _post(
        browser,
        f"/admin/events/{ev}/questions",
        page,
        expected_revision=str(await _revision(client, o, ev)),
        action="restore",
        field_id=c["id"],
    )
    assert r.status_code == 303, r.text
    detail = (await client.get(f"/v1/events/{ev}", headers=o)).json()
    assert [f["key"] for f in detail["custom_fields"]] == ["a", "b", "d", "c"]


async def test_adding_a_question_whose_key_matches_a_retired_one_says_it_restored(
    browser, client
):
    """"Interest?" slugs to the retired key `interest`, so the add revives that question and its
    earlier answers. That is the right outcome (FORM-1: retired keys stay reserved), but the
    admin must be told they did not create a new question."""
    o, ev = await _setup(browser, client)
    old = await _add(client, o, ev, "interest", label="Interest")
    assert (
        await client.delete(f"/v1/events/{ev}/custom-fields/{old['id']}", headers=o)
    ).status_code == 204
    page = await browser.get(f"/admin/events/{ev}/questions")
    r = await _post(
        browser,
        f"/admin/events/{ev}/questions",
        page,
        expected_revision=str(await _revision(client, o, ev)),
        action="add",
        label="Interest?",
        field_type="text",
        options="",
        required="",
    )
    assert r.status_code == 303 and f"restored={old['id']}" in r.headers["location"]
    page = await browser.get(r.headers["location"])
    assert "had been retired under the same key" in page.text
    assert "<code>interest</code>" in page.text
    fields = (await client.get(f"/v1/events/{ev}/custom-fields", headers=o)).json()
    assert [f["id"] for f in fields] == [old["id"]] and fields[0]["label"] == "Interest?"
    # A forged or stale `restored` id renders the plain flash, never a 500.
    r = await browser.get(f"/admin/events/{ev}/questions?saved=1&restored={uuid.uuid4()}")
    assert r.status_code == 200 and "had been retired" not in r.text
    r = await browser.get(f"/admin/events/{ev}/questions?saved=1&restored=nope")
    assert r.status_code == 200


async def test_a_refused_row_edit_refills_its_own_row_not_the_add_form(browser, client):
    """A refused edit re-renders the page with the typed values in the row that was edited and
    arms the unsaved warning on that row alone; the Add form stays empty and unarmed."""
    o, ev = await _setup(browser, client)
    f = await _add(client, o, ev, "interest", field_type="single_select", options=["A", "B"])
    page = await browser.get(f"/admin/events/{ev}/questions")
    r = await _post(
        browser,
        f"/admin/events/{ev}/questions",
        page,
        expected_revision=str(await _revision(client, o, ev)),
        action="edit",
        field_id=f["id"],
        label="My retyped label",
        options="A",  # drops B: refused
        required="on",
    )
    assert r.status_code == 422 and "cannot be removed" in r.text, r.text
    row = r.text.split(f'id="label-{f["id"]}"')[1].split("</form>")[0]
    assert 'value="My retyped label"' in row and ">A</textarea>" in row and "checked" in row
    add_form = r.text.split('aria-labelledby="add-title"')[1].split(">")[0]  # rest of the tag
    assert 'data-warn-unsaved=""' in add_form
    assert 'id="new-label" name="label" type="text" maxlength="120" required value=""' in r.text
    edit_form = r.text.split(f'name="field_id" value="{f["id"]}"')[0].rsplit("<form", 1)[1]
    assert 'data-warn-unsaved="dirty"' in edit_form
    # Nothing persisted from the refused edit.
    saved = (await client.get(f"/v1/events/{ev}/custom-fields", headers=o)).json()[0]
    assert saved["label"] == "Interest" and saved["required"] is False
    assert saved["options"] == ["A", "B"]
    # A refused add arms the Add form and leaves the rows alone.
    r = await _post(
        browser,
        f"/admin/events/{ev}/questions",
        page,
        expected_revision=str(await _revision(client, o, ev)),
        action="add",
        label="???",
        field_type="text",
        options="",
        required="",
    )
    assert r.status_code == 422 and "at least one Latin letter or digit" in r.text
    add_form = r.text.split('aria-labelledby="add-title"')[1].split(">")[0]
    assert 'data-warn-unsaved="dirty"' in add_form and 'value="???"' in r.text


async def test_options_typed_for_a_text_question_are_ignored(browser, client):
    """The Add form always shows the options box; only choice questions have options."""
    o, ev = await _setup(browser, client)
    page = await browser.get(f"/admin/events/{ev}/questions")
    r = await _post(
        browser,
        f"/admin/events/{ev}/questions",
        page,
        expected_revision="1",
        action="add",
        label="Notes",
        field_type="text",
        options="a\nb",
        required="",
    )
    assert r.status_code == 303, r.text
    field = (await client.get(f"/v1/events/{ev}/custom-fields", headers=o)).json()[0]
    assert field["options"] is None


async def test_a_legacy_select_without_options_still_renders(browser, client):
    """Older rows can hold a select question with `options` NULL; the editor and the preview
    must still render the page so the admin can see and fix it."""
    o, ev = await _setup(browser, client)
    f = await _add(client, o, ev, "interest", field_type="single_select", options=["A"])
    async with SessionLocal() as db:
        await db.execute(
            update(EventCustomField)
            .where(EventCustomField.id == uuid.UUID(f["id"]))
            .values(options=None)
        )
        await db.commit()
        row = (
            await db.execute(
                select(EventCustomField).where(EventCustomField.id == uuid.UUID(f["id"]))
            )
        ).scalar_one()
        assert row.options is None
    page = await browser.get(f"/admin/events/{ev}/questions")
    assert page.status_code == 200 and "Pick one: " in page.text
