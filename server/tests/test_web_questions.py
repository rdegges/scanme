"""The portal Questions page (spec FORM-1, PR 9): add, edit, reorder, retire, restore, preview."""

from tests.helpers import auth, create_event, otp_login
from tests.test_web_auth import ORIGIN, csrf, web_login
from tests.test_web_auth import browser as browser  # noqa: PLC0414 — reused fixture


async def _post(browser, path, page, **data):
    return await browser.post(
        path, headers={"Origin": ORIGIN}, data={"csrf_token": csrf(page), **data}
    )


async def _fields(client, o, ev):
    return (
        await client.get(f"/v1/events/{ev}/custom-fields?include_retired=true", headers=o)
    ).json()


async def test_add_edit_move_retire_restore(browser, client):
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    o = auth(tok)
    ev = (await create_event(client, tok))["id"]
    await web_login(browser, "owner@example.com")
    page = await browser.get(f"/admin/events/{ev}/questions")
    assert page.status_code == 200 and "No custom questions yet" in page.text
    assert "Not a live iPhone" in page.text
    assert "answer key" in page.text and "Conference Notes" in page.text and "JSON" in page.text
    assert "export column" not in page.text
    # Add two questions; keys follow the iOS slug convention.
    r = await _post(
        browser,
        f"/admin/events/{ev}/questions",
        page,
        expected_revision="1",
        action="add",
        label="Budget (USD)",
        field_type="number",
        options="",
        required="on",
    )
    assert r.status_code == 303 and r.headers["location"].endswith("/questions?saved=2")
    page = await browser.get(r.headers["location"])
    assert "Questions saved." in page.text and "budget_usd" in page.text
    r = await _post(
        browser,
        f"/admin/events/{ev}/questions",
        page,
        expected_revision="2",
        action="add",
        label="Interest",
        field_type="single_select",
        options="Platform\nPricing\n",
        required="",
    )
    assert r.status_code == 303
    fields = {f["key"]: f for f in await _fields(client, o, ev)}
    assert (
        fields["budget_usd"]["required"] is True and fields["budget_usd"]["field_type"] == "number"
    )
    assert (
        fields["interest"]["options"] == ["Platform", "Pricing"]
        and fields["interest"]["sort_order"] == 1
    )
    # Preview lists them in order with the required marker.
    page = await browser.get(f"/admin/events/{ev}/questions")
    assert page.text.index("Budget (USD)") < page.text.index("Pick one: Platform, Pricing")
    assert 'aria-label="required"' in page.text
    # Edit: relabel, append an option, un-require.
    r = await _post(
        browser,
        f"/admin/events/{ev}/questions",
        page,
        expected_revision="3",
        action="edit",
        field_id=fields["interest"]["id"],
        label="Product interest",
        options="Pricing\nPlatform\nSupport",
        required="",
    )
    assert r.status_code == 303, r.text
    fields = {f["key"]: f for f in await _fields(client, o, ev)}
    assert fields["interest"]["label"] == "Product interest" and fields["interest"]["options"] == [
        "Pricing",
        "Platform",
        "Support",
    ]
    # Removing an option is refused with the entries kept and the warning armed.
    page = await browser.get(f"/admin/events/{ev}/questions")
    r = await _post(
        browser,
        f"/admin/events/{ev}/questions",
        page,
        expected_revision="4",
        action="edit",
        field_id=fields["interest"]["id"],
        label="Product interest",
        options="Pricing",
        required="",
    )
    assert (
        r.status_code == 422
        and "removed or renamed" in r.text
        and 'data-warn-unsaved="dirty"' in r.text
    )
    # Move down / up.
    r = await _post(
        browser,
        f"/admin/events/{ev}/questions",
        page,
        expected_revision="4",
        action="move_down",
        field_id=fields["budget_usd"]["id"],
    )
    assert r.status_code == 303
    assert [
        f["key"] for f in (await client.get(f"/v1/events/{ev}/custom-fields", headers=o)).json()
    ] == ["interest", "budget_usd"]
    page = await browser.get(f"/admin/events/{ev}/questions")
    r = await _post(
        browser,
        f"/admin/events/{ev}/questions",
        page,
        expected_revision="5",
        action="move_up",
        field_id=fields["budget_usd"]["id"],
    )
    assert r.status_code == 303
    assert [
        f["key"] for f in (await client.get(f"/v1/events/{ev}/custom-fields", headers=o)).json()
    ] == ["budget_usd", "interest"]
    # Retire and restore keep the same id, key, and options.
    page = await browser.get(f"/admin/events/{ev}/questions")
    r = await _post(
        browser,
        f"/admin/events/{ev}/questions",
        page,
        expected_revision="6",
        action="retire",
        field_id=fields["interest"]["id"],
    )
    assert r.status_code == 303
    page = await browser.get(f"/admin/events/{ev}/questions")
    assert "Retired" in page.text and 'value="restore"' in page.text
    assert [
        f["key"] for f in (await client.get(f"/v1/events/{ev}/custom-fields", headers=o)).json()
    ] == ["budget_usd"]
    r = await _post(
        browser,
        f"/admin/events/{ev}/questions",
        page,
        expected_revision="7",
        action="restore",
        field_id=fields["interest"]["id"],
    )
    assert r.status_code == 303
    back = {f["key"]: f for f in await _fields(client, o, ev)}
    assert (
        back["interest"]["id"] == fields["interest"]["id"]
        and back["interest"]["deleted_at"] is None
    )
    assert back["interest"]["options"] == ["Pricing", "Platform", "Support"]


async def test_conflict_duplicate_key_and_validation(browser, client):
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    o = auth(tok)
    ev = (await create_event(client, tok))["id"]
    await web_login(browser, "owner@example.com")
    page = await browser.get(f"/admin/events/{ev}/questions")
    # A colleague adds a question from the phone while the page is open: the stale save conflicts.
    r = await client.post(
        f"/v1/events/{ev}/custom-fields",
        json={"key": "interest", "label": "Interest", "field_type": "text"},
        headers=o,
    )
    assert r.status_code == 201
    r = await _post(
        browser,
        f"/admin/events/{ev}/questions",
        page,
        expected_revision="1",
        action="add",
        label="Budget",
        field_type="text",
        options="",
        required="",
    )
    assert r.status_code == 409 and "changed this event first" in r.text and "Interest" in r.text
    assert "(revision" not in r.text  # no engineer wording in the conflict (AI-4124)
    assert 'name="expected_revision" value="2"' in r.text
    # Same key as an existing question → conflict message, nothing added.
    page = await browser.get(f"/admin/events/{ev}/questions")
    r = await _post(
        browser,
        f"/admin/events/{ev}/questions",
        page,
        expected_revision="2",
        action="add",
        label="Interest!",
        field_type="text",
        options="",
        required="",
    )
    assert r.status_code == 409 and "already exists" in r.text
    for body in (
        dict(label="???", field_type="text", options=""),
        dict(label="Pick", field_type="single_select", options=""),
        dict(label="Tags", field_type="multi_select", options="a,b\nc"),
        dict(label="x" * 121, field_type="text", options=""),
    ):
        r = await _post(
            browser,
            f"/admin/events/{ev}/questions",
            page,
            expected_revision="2",
            action="add",
            required="",
            **body,
        )
        assert r.status_code == 422, (body, r.text)
    assert len(await _fields(client, o, ev)) == 1
    r = await _post(
        browser, f"/admin/events/{ev}/questions", page, expected_revision="2", action="bogus"
    )
    assert r.status_code == 422
    r = await _post(
        browser,
        f"/admin/events/{ev}/questions",
        page,
        expected_revision="x",
        action="add",
        label="A",
        field_type="text",
        options="",
        required="",
    )
    assert r.status_code == 400


async def test_questions_page_needs_a_management_session(browser, client):
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    ev = (await create_event(client, tok))["id"]
    r = await browser.get(f"/admin/events/{ev}/questions")  # bookmark after expiry: sign-in
    assert r.status_code == 303 and r.headers["location"] == "/admin/auth/sign-in"
    await otp_login(client, "member@example.com")
    assert (await web_login(browser, "member@example.com")).status_code == 403
    await web_login(browser, "owner@example.com")
    page = await browser.get(f"/admin/events/{ev}/questions")
    r = await browser.post(
        f"/admin/events/{ev}/questions",
        data={
            "csrf_token": csrf(page),
            "expected_revision": "1",
            "action": "add",
            "label": "A",
            "field_type": "text",
        },
    )
    assert r.status_code == 403  # no Origin
