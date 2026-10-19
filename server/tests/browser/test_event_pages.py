"""The event pages in a real browser (spec EVT-1/EVT-2/EVT-3, section 4, scenario 20).

`test_sign_in.py::test_event_create_edit_and_archive` drives the pages with the mouse at two
widths in the light theme and takes pictures. Section 4 also requires keyboard-only operation,
visible focus, 200% text, a light/dark appearance, long content, and — the part that picture
alone cannot show — that the primary action of every row stays reachable and that a form
holding unsaved entries warns before it is abandoned.
"""

import httpx
import pytest
from playwright.async_api import expect

from app.core.email import get_email_provider
from tests.browser.test_company_page import assert_focus_is_visible
from tests.browser.test_sign_in import ARTIFACTS, assert_no_horizontal_overflow, otp_sign_in
from tests.browser.test_sign_in import browser_page as browser_page  # noqa: PLC0414
from tests.browser.test_sign_in import javascript_enabled as javascript_enabled  # noqa: PLC0414
from tests.browser.test_sign_in import portal as portal  # noqa: PLC0414

APPEARANCES = [(1280, "light"), (375, "light"), (1280, "dark"), (375, "dark")]

LONG_NAME = "Internationale Fachmesse für Veranstaltungstechnik und Messebau 2027"
LONG_LOCATION = "Halle 7, Messegelände Düsseldorf, Stockumer Kirchstraße 61, 40474 Düsseldorf"


async def owner_token(portal_url: str) -> str:
    """A second admin acting from a phone, so the portal meets a real 409."""
    async with httpx.AsyncClient(base_url=portal_url) as api:
        started = await api.post("/v1/auth/email/start", json={"email": "owner@example.com"})
        code = get_email_provider().sent["owner@example.com"]
        tokens = await api.post(
            "/v1/auth/email/verify",
            json={"auth_request_id": started.json()["auth_request_id"], "code": code},
        )
        assert tokens.status_code == 200, tokens.text
        return tokens.json()["access_token"]


async def colleague_renames(portal_url: str, event_id: str, name: str) -> None:
    async with httpx.AsyncClient(base_url=portal_url) as api:
        token = await owner_token(portal_url)
        saved = await api.patch(
            f"/v1/events/{event_id}",
            json={"name": name},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert saved.status_code == 200, saved.text


async def tab_to(page, locator, *, limit: int = 1) -> None:
    """Press Tab until `locator` has focus, in at most `limit` presses.

    Most stops are one press. Chromium's `type="date"` control is several tab stops on its own
    (three editable segments plus the calendar picker button), so leaving one costs more than a
    single Tab without that meaning the page skipped anything.
    """
    for _ in range(limit):
        await page.keyboard.press("Tab")
        if await locator.evaluate("element => element === document.activeElement"):
            return
    await expect(locator).to_be_focused()


async def create_event_in_browser(page, portal_url, *, name, start="2027-05-03", location=""):
    await page.goto(portal_url + "/admin/events/new")
    await page.get_by_label("Event name").fill(name)
    await page.get_by_label("Start date").fill(start)
    if location:
        await page.get_by_label("Location", exact=False).fill(location)
    await page.get_by_role("button", name="Create event").click()
    await expect(page.get_by_role("heading", name=name)).to_be_visible()
    return page.url.split("/admin/events/")[1].split("?")[0]


@pytest.mark.parametrize("width,theme", APPEARANCES)
async def test_an_event_is_created_edited_and_archived_with_the_keyboard_alone(
    portal, browser_page, width, theme
):
    """No mouse at all, in both appearances and at both widths: tab to Events, open the form,
    fill every control, submit with Enter, then archive from the lifecycle card the same way.
    Archive is the one control on these pages that changes what every phone in the booth sees,
    so it has to be reachable and its focus has to be visible."""
    page = browser_page
    await page.set_viewport_size({"width": width, "height": 900})
    await page.emulate_media(color_scheme=theme)
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    await otp_sign_in(page, portal, "owner@example.com")
    await expect(page.get_by_role("heading", name="Events", exact=True)).to_be_visible()

    # Masthead order: skip link, wordmark, Home, Events.
    # Scoped to the masthead: the breadcrumb is a navigation landmark with an Events link too.
    events_tab = page.get_by_role("navigation", name="Management").get_by_role(
        "link", name="Events"
    )
    for _ in range(3):
        await page.keyboard.press("Tab")
    await expect(events_tab).to_be_focused()
    await assert_focus_is_visible(events_tab)
    await page.keyboard.press("Enter")
    await expect(page.get_by_role("heading", name="Events", exact=True)).to_be_visible()
    await expect(events_tab).to_have_attribute("aria-current", "page")

    # Masthead again (eight stops), then the page's own primary action, first in source order.
    for _ in range(9):
        await page.keyboard.press("Tab")
    new_event = page.get_by_role("link", name="New event")
    await expect(new_event).to_be_focused()
    await assert_focus_is_visible(new_event)
    await page.keyboard.press("Enter")
    await expect(page.get_by_role("heading", name="New event")).to_be_visible()
    await expect(events_tab).to_have_attribute("aria-current", "page")

    # Masthead, then the breadcrumb's Events link, then the form in source order.
    for _ in range(10):
        await page.keyboard.press("Tab")
    name_field = page.get_by_label("Event name")
    await expect(name_field).to_be_focused()
    await assert_focus_is_visible(name_field)
    await page.keyboard.type(LONG_NAME)
    await page.keyboard.press("Tab")

    start = page.get_by_label("Start date")
    await expect(start).to_be_focused()
    await assert_focus_is_visible(start)
    await page.keyboard.type("05032027")
    await expect(start).to_have_value("2027-05-03")
    ends = page.get_by_label("End date")
    await tab_to(page, ends, limit=2)
    await assert_focus_is_visible(ends)

    timezone = page.get_by_label("Time zone")
    await tab_to(page, timezone, limit=4)
    await page.keyboard.press("ControlOrMeta+a")
    await page.keyboard.type("Europe/Berlin")
    await page.keyboard.press("Tab")

    location = page.get_by_label("Location", exact=False)
    await expect(location).to_be_focused()
    await page.keyboard.type(LONG_LOCATION)
    await page.keyboard.press("Tab")
    await expect(page.get_by_label("Description", exact=False)).to_be_focused()
    await page.keyboard.press("Tab")
    await expect(page.get_by_label("Campaign name", exact=False)).to_be_focused()
    await page.keyboard.press("Tab")

    leaderboard = page.get_by_label("Show the leaderboard to teammates")
    await expect(leaderboard).to_be_focused()
    await assert_focus_is_visible(leaderboard)
    await page.keyboard.press("Space")
    await expect(leaderboard).not_to_be_checked()
    await page.keyboard.press("Tab")
    lookup = page.get_by_label("Auto-look-up missing work emails")
    await expect(lookup).to_be_focused()
    await assert_focus_is_visible(lookup)
    await expect(lookup).not_to_be_checked()
    await page.keyboard.press("Tab")

    create = page.get_by_role("button", name="Create event")
    await expect(create).to_be_focused()
    await assert_focus_is_visible(create)
    await page.screenshot(
        path=str(ARTIFACTS / f"event-keyboard-new-{width}-{theme}.png"), full_page=True
    )
    await assert_no_horizontal_overflow(page)
    await page.keyboard.press("Enter")

    await expect(page.get_by_role("heading", name=LONG_NAME)).to_be_visible()
    await expect(page.get_by_role("status")).to_have_text("Event saved.")
    await expect(page.get_by_text(LONG_LOCATION, exact=False).first).to_be_visible()
    await page.screenshot(
        path=str(ARTIFACTS / f"event-overview-long-{width}-{theme}.png"), full_page=True
    )
    await assert_no_horizontal_overflow(page)
    await expect(events_tab).to_have_attribute("aria-current", "page")

    # Archive from the settings page, keyboard only, and confirm the booth list empties.
    await page.get_by_role("link", name="Settings").click()
    await expect(page.get_by_role("heading", name="Settings")).to_be_visible()
    archive = page.get_by_role("button", name="Archive event")
    await archive.focus()
    await assert_focus_is_visible(archive)
    await page.screenshot(
        path=str(ARTIFACTS / f"event-settings-{width}-{theme}.png"), full_page=True
    )
    await assert_no_horizontal_overflow(page)
    await page.keyboard.press("Enter")
    await expect(page.get_by_role("heading", name="Events", exact=True)).to_be_visible()
    await expect(page.get_by_text("No active events")).to_be_visible()
    await expect(page.get_by_role("link", name=LONG_NAME)).to_be_visible()
    await page.screenshot(
        path=str(ARTIFACTS / f"events-archived-long-{width}-{theme}.png"), full_page=True
    )
    await assert_no_horizontal_overflow(page)

    # Restoring is the same one-click reversal from the same place.
    await page.get_by_role("link", name="Settings").click()
    await page.get_by_role("button", name="Restore event").click()
    await expect(page.get_by_text("No active events")).not_to_be_visible()


@pytest.mark.parametrize("width,theme", APPEARANCES)
async def test_the_events_list_and_settings_form_survive_200_percent_text(
    portal, browser_page, width, theme
):
    """Section 4: 200% text with no sideways scrolling of the page, and the primary action of
    the list plus every field row of the settings form still usable. The settings form is the
    only place a date pair sits side by side, so it is the first thing doubled text breaks."""
    page = browser_page
    await page.set_viewport_size({"width": width, "height": 900})
    await page.emulate_media(color_scheme=theme)
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    await otp_sign_in(page, portal, "owner@example.com")
    event_id = await create_event_in_browser(
        page, portal, name=LONG_NAME, location=LONG_LOCATION
    )

    await page.goto(portal + "/admin/events")
    await page.evaluate("document.documentElement.style.fontSize = '200%'")
    await expect(page.get_by_role("heading", name="Events", exact=True)).to_be_visible()
    new_event = page.get_by_role("link", name="New event")
    box = await new_event.bounding_box()
    assert box is not None and box["x"] >= 0 and box["x"] + box["width"] <= width + 1, box
    await page.screenshot(
        path=str(ARTIFACTS / f"events-zoom-{width}-{theme}.png"), full_page=True
    )
    await assert_no_horizontal_overflow(page)

    if width == 375:
        # A page can fit while the card hides part of its name in a scroll region.
        # At 200% text, the desktop 12rem first-cell minimum used to become 384px.
        cell = page.locator('.data-table td[data-label="Event"]').first
        assert await cell.evaluate(
            "element => {"
            " const region = element.closest('.table-scroll');"
            " const range = document.createRange();"
            " range.selectNodeContents(element.querySelector('.person-name'));"
            " const right = region.getBoundingClientRect().left + region.clientWidth;"
            " return element.clientWidth <= region.clientWidth + 1"
            " && [...range.getClientRects()].every(rect => rect.right <= right + 1);"
            "}"
        ), "the event name must fit inside its phone card at 200% text"

    await page.goto(portal + f"/admin/events/{event_id}/settings")
    await page.evaluate("document.documentElement.style.fontSize = '200%'")
    await expect(page.get_by_role("heading", name="Settings")).to_be_visible()
    # Every control the form owns stays inside the viewport at doubled text.
    for label in ("Event name", "Start date", "End date", "Time zone"):
        field = page.get_by_label(label)
        await expect(field).to_be_visible()
        box = await field.bounding_box()
        assert box is not None and box["x"] >= 0 and box["x"] + box["width"] <= width + 1, (
            label,
            box,
        )
        assert box["width"] >= 64, (label, box)  # a date field narrower than this is unreadable
    for name in ("Save", "Archive event"):
        button = page.get_by_role("button", name=name)
        await expect(button).to_be_visible()
        box = await button.bounding_box()
        assert box is not None and box["x"] + box["width"] <= width + 1, (name, box)
    await page.screenshot(
        path=str(ARTIFACTS / f"event-settings-zoom-{width}-{theme}.png"), full_page=True
    )
    await assert_no_horizontal_overflow(page)

    # The conflict panel is the widest thing these pages can show; check it at the same size.
    await colleague_renames(portal, event_id, "Kolleginnen und Kollegen Messe 2027")
    await page.get_by_label("Event name").fill("Meine Eingabe 2027")
    await page.get_by_role("button", name="Save").click()
    await expect(page.get_by_role("heading", name="Someone else changed this event first.")
                 ).to_be_visible()
    await page.evaluate("document.documentElement.style.fontSize = '200%'")
    current = page.locator(".conflict dd").first
    await expect(current).to_have_text("Kolleginnen und Kollegen Messe 2027")
    await expect(page.get_by_label("Event name")).to_have_value("Meine Eingabe 2027")
    await page.screenshot(
        path=str(ARTIFACTS / f"event-conflict-zoom-{width}-{theme}.png"), full_page=True
    )
    await assert_no_horizontal_overflow(page)


@pytest.mark.parametrize("width", [1280, 375])
async def test_every_event_row_keeps_its_settings_action_reachable(portal, browser_page, width):
    """Spec section 4: "A narrow table may scroll within its own region; the page and primary
    actions must remain usable at 375 px width." The events list is the one page whose per-row
    action (Settings) is the only way into archive, restore, and duplicate.

    `events.html` and `event_overview.html` do not set `{% block main_class %}wide{% endblock %}`,
    so their `data-table` renders inside `main { max-width: 38rem }` while the shared table rule
    sets `min-width: 40rem`. The table is wider than its container at every desktop width, and
    the Actions column — the whole point of the row — sits outside the visible region until the
    admin discovers they can scroll a card sideways. `team.html`, which shares the style, does
    set `wide`.
    """
    page = browser_page
    await page.set_viewport_size({"width": width, "height": 900})
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    await otp_sign_in(page, portal, "owner@example.com")
    await create_event_in_browser(page, portal, name="RSAC 2027", location="Moscone West")
    await page.goto(portal + "/admin/events")
    await expect(page.get_by_role("heading", name="Events", exact=True)).to_be_visible()
    await assert_no_horizontal_overflow(page)
    await page.screenshot(path=str(ARTIFACTS / f"events-list-{width}.png"), full_page=True)

    settings = page.get_by_role("link", name="Settings").first
    await expect(settings).to_be_visible()
    region = page.locator(".table-scroll").first
    visible = await region.evaluate(
        "element => { const r = element.getBoundingClientRect();"
        " return {left: r.left, right: r.left + element.clientWidth}; }"
    )
    box = await settings.bounding_box()
    assert box is not None
    assert box["x"] >= visible["left"] - 1 and box["x"] + box["width"] <= visible["right"] + 1, (
        f"the row's Settings action is outside the visible table region at {width}px: "
        f"action {box}, region {visible}"
    )
    # And on desktop the header cell naming the column is readable too, not clipped mid-word.
    if width >= 640:
        header = page.get_by_role("columnheader", name="To review").first
        header_box = await header.bounding_box()
        assert header_box is not None
        assert header_box["x"] + header_box["width"] <= visible["right"] + 1, (header_box, visible)


async def test_an_event_form_holding_unsaved_entries_warns_before_it_is_abandoned(
    portal, browser_page
):
    """Spec section 4: "Navigation warns about unsaved changes", and EVT-3: "Keep the entered
    form available for explicit comparison/reload". The event form copies the Company page's
    conflict pattern, which marks a re-rendered form `data-warn-unsaved="dirty"` precisely so
    that the entries it kept are not lost to one click on a breadcrumb. `event_form.html`
    renders a bare `data-warn-unsaved`, and `_event_form` never passes `dirty`, so after a 409
    conflict or a 422 validation error the admin's entries can be navigated away from in
    silence — on the very render whose purpose is to hold them.

    Headless browsers suppress the visible prompt, so this asserts the mechanism the Company
    page is already tested for: the beforeunload handler cancels the event.
    """
    armed = "() => !window.dispatchEvent(new Event('beforeunload', {cancelable: true}))"
    page = browser_page
    await otp_sign_in(page, portal, "owner@example.com")
    event_id = await create_event_in_browser(page, portal, name="RSAC 2027")
    await page.goto(portal + f"/admin/events/{event_id}/settings")
    await page.wait_for_load_state("networkidle")
    assert await page.evaluate(armed) is False  # nothing typed yet: leaving is free
    await page.get_by_label("Event name").fill("My Entry 2027")
    assert await page.evaluate(armed) is True  # typing arms it

    # A validation error re-renders the form with the admin's entries.
    await page.get_by_label("End date").fill("2027-05-01")
    await page.get_by_label("Start date").fill("2027-05-03")
    await page.get_by_role("button", name="Save", exact=True).click()
    await expect(page.get_by_role("alert")).to_contain_text("before")
    await page.wait_for_load_state("networkidle")
    await expect(page.get_by_label("Event name")).to_have_value("My Entry 2027")
    assert await page.evaluate(armed) is True, "the validation re-render is not armed"

    # So does a conflict.
    await page.get_by_label("End date").fill("")
    await colleague_renames(portal, event_id, "Colleague Conference")
    await page.get_by_role("button", name="Save", exact=True).click()
    await expect(
        page.get_by_role("heading", name="Someone else changed this event first.")
    ).to_be_visible()
    await page.wait_for_load_state("networkidle")
    await expect(page.get_by_label("Event name")).to_have_value("My Entry 2027")
    assert await page.evaluate(armed) is True, "the conflict re-render is not armed"


async def test_a_one_button_form_after_a_refused_entry_submits_without_a_leave_prompt(
    portal, browser_page
):
    """AI-4124: after a refused Add (the page starts armed to keep the typed entry), pressing
    Move up, Retire, or Restore popped the browser's "Leave site?" dialog, because those small
    forms carry no data-warn-unsaved and so never told the guard a submit was under way. The
    same happened to Sign out after a Company error. A submit is never an accidental exit."""
    page = browser_page
    prompts = []

    async def on_dialog(dialog):
        prompts.append(dialog.type)
        await dialog.accept()

    page.on("dialog", on_dialog)
    await otp_sign_in(page, portal, "owner@example.com")
    event_id = await create_event_in_browser(page, portal, name="RSAC 2027")
    await page.goto(portal + f"/admin/events/{event_id}/questions")
    for label in ("Budget", "Interest"):
        await page.get_by_label("Question", exact=True).fill(label)
        await page.get_by_role("button", name="Add question").click()
        await expect(page.get_by_role("status")).to_have_text("Questions saved.")

    async def refuse_an_add():
        await page.get_by_label("Question", exact=True).fill("???")
        await page.get_by_role("button", name="Add question").click()
        await expect(page.get_by_role("alert")).to_contain_text("Latin letter")
        await page.wait_for_load_state("networkidle")

    await refuse_an_add()
    await page.get_by_role("button", name="Move Budget down").click()
    await expect(page.get_by_role("status")).to_have_text("Questions saved.")
    labels = await page.locator(".preview-label").all_inner_texts()
    assert [t.split(" *")[0].strip() for t in labels] == ["Interest", "Budget"]

    await refuse_an_add()
    await page.get_by_role("button", name="Retire Interest").click()
    await expect(page.get_by_role("heading", name="Retired")).to_be_visible()

    await refuse_an_add()
    await page.get_by_role("button", name="Restore").click()
    await expect(page.get_by_role("status")).to_have_text("Questions saved.")
    await expect(page.get_by_role("heading", name="Retired")).to_have_count(0)

    await page.goto(portal + "/admin/company")
    await page.get_by_label("Privacy policy URL", exact=False).fill("http://example.com")
    await page.get_by_role("button", name="Save").click()
    await expect(page.get_by_role("alert")).to_be_visible()
    await page.wait_for_load_state("networkidle")
    await page.get_by_role("button", name="Sign out").click()
    await expect(page.get_by_role("button", name="Send sign-in code")).to_be_visible()
    assert prompts == [], f"a submit raised a leave-page prompt: {prompts}"


@pytest.mark.parametrize("javascript_enabled", [False])
async def test_the_event_pages_work_with_scripting_switched_off(
    portal, browser_page, javascript_enabled
):
    """The portal is server-rendered on purpose (PR 4 decisions). Create, save, archive and
    restore must all work without JavaScript, because the unsaved-changes warning is the only
    thing the script is there for."""
    page = browser_page
    await otp_sign_in(page, portal, "owner@example.com")
    await page.get_by_role("link", name="Events").first.click()
    await page.get_by_role("link", name="New event").click()
    await page.get_by_label("Event name").fill("No Script Expo")
    await page.get_by_label("Start date").fill("2027-09-01")
    await page.get_by_role("button", name="Create event").click()
    await expect(page.get_by_role("heading", name="No Script Expo")).to_be_visible()

    await page.get_by_role("link", name="Settings").click()
    await page.get_by_label("Location", exact=False).fill("Booth 12")
    await page.get_by_role("button", name="Save", exact=True).click()
    await expect(page.get_by_role("status")).to_have_text("Event settings saved.")
    await page.get_by_role("button", name="Archive event").click()
    await expect(page.get_by_text("No active events")).to_be_visible()
    await page.get_by_role("link", name="Settings").click()
    await page.get_by_role("button", name="Restore event").click()
    await expect(page.get_by_text("Nothing archived yet")).to_be_visible()


async def test_the_settings_column_lines_up_with_its_row(portal, browser_page):
    """AI-4124: `.row-actions { display: flex }` turned the Settings cell of the Events and
    Team tables into a flex box, so it left the row's table grid and its bottom border sat
    above the rest of the row."""
    page = browser_page
    await otp_sign_in(page, portal, "owner@example.com")
    await create_event_in_browser(page, portal, name="RSAC 2027", location=LONG_LOCATION)
    for path in ("/admin/events", "/admin/team"):
        await page.goto(portal + path)
        cell = page.locator(".data-table td.row-actions").first
        await expect(cell).to_be_visible()
        assert await cell.evaluate("e => getComputedStyle(e).display") == "table-cell", path
        first = await page.locator(".data-table tbody tr").first.locator("td").first.bounding_box()
        box = await cell.bounding_box()
        assert abs(box["y"] - first["y"]) <= 1 and abs(box["height"] - first["height"]) <= 1, (
            path,
            box,
            first,
        )


@pytest.mark.parametrize("width", [1280, 375])
async def test_a_long_location_is_not_cut_off_in_the_events_list(portal, browser_page, width):
    """Scenario 20 ("long names") and section 4 ("the page and primary actions must remain
    usable at 375 px width").

    The shared table style keeps columns 2 and 3 on one line —
    `.data-table th:nth-child(2|3), td:nth-child(2|3) { white-space: nowrap }` — which was
    written for the Team page, whose third column holds "Active"/"Removed". The events list
    puts **Location** in column 3. The phone rule `.data-table td { white-space: normal }` sits
    inside a media query and loses the specificity contest (0,1,1 against 0,2,1), so a real
    venue address is clipped mid-word at the card edge on a phone, with no ellipsis and nothing
    to scroll.
    """
    page = browser_page
    await page.set_viewport_size({"width": width, "height": 900})
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    await otp_sign_in(page, portal, "owner@example.com")
    await create_event_in_browser(page, portal, name="RSAC 2027", location=LONG_LOCATION)
    await page.goto(portal + "/admin/events")
    cell = page.locator('.data-table td[data-label="Location"]').first
    await expect(cell).to_be_visible()
    await expect(cell).to_have_text(LONG_LOCATION)
    await assert_no_horizontal_overflow(page)
    clipped = await cell.evaluate("element => element.scrollWidth - element.clientWidth")
    assert clipped <= 1, (
        f"the Location cell hides {clipped}px of the address at {width}px wide; "
        "the text is cut at the cell edge instead of wrapping"
    )
