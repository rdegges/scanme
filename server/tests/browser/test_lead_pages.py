"""The lead pages in a real browser (spec LEAD-1/EXP-1, section 4, scenarios 12-14).

`test_sign_in.py::test_lead_list_detail_and_export_page` walks the happy path at two widths in
the light theme. The house convention for a page group (see test_company_page.py and
test_event_pages.py) is all four appearances, and three of this slice's states are never seen
by a browser today: the delete confirmation page, the conflict panel a colleague's save
produces, and a lead carrying every question type plus a retired answer. Those are exactly the
states where a phone-width layout breaks, so they are the ones worth a picture.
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

LONG_COMPANY = "Internationale Gesellschaft für Veranstaltungstechnik und Messebau mbH & Co. KG"
LONG_NOTES = (
    "Met at the booth just before the keynote; wants the platform demo for a team of forty, "
    "asked about air-gapped installs, and needs pricing before the fiscal year closes."
)


async def _api(portal_url: str):
    started = None
    async with httpx.AsyncClient(base_url=portal_url) as api:
        started = await api.post("/v1/auth/email/start", json={"email": "owner@example.com"})
        code = get_email_provider().sent["owner@example.com"]
        tokens = await api.post(
            "/v1/auth/email/verify",
            json={"auth_request_id": started.json()["auth_request_id"], "code": code},
        )
        assert tokens.status_code == 200, tokens.text
        return tokens.json()["access_token"]


async def _seed(portal_url: str) -> tuple[str, str]:
    """One event, four questions (one of them retired), and three leads — one of which carries
    long attendee text, a hot flag, and an answer to every question type."""
    token = await _api(portal_url)
    headers = {"Authorization": f"Bearer {token}"}
    async with httpx.AsyncClient(base_url=portal_url, timeout=30) as api:
        event = (
            await api.post(
                "/v1/events",
                json={
                    "name": "RSAC 2027",
                    "timezone": "America/Los_Angeles",
                    "starts_at": "2027-05-03",
                },
                headers=headers,
            )
        ).json()
        questions = {}
        for key, body in (
            ("interest", {"field_type": "single_select", "options": ["Platform", "Pricing"]}),
            ("stack", {"field_type": "multi_select", "options": ["Go", "Rust", "Python"]}),
            ("seats", {"field_type": "number", "required": True}),
            ("partner", {"field_type": "boolean"}),
            ("legacy_note", {"field_type": "text"}),
        ):
            created = await api.post(
                f"/v1/events/{event['id']}/custom-fields",
                json={"key": key, "label": key.replace("_", " ").title(), **body},
                headers=headers,
            )
            assert created.status_code == 201, created.text
            questions[key] = created.json()
        answers = [
            {"field_id": questions["interest"]["id"], "key": "interest", "value": "Platform"},
            {"field_id": questions["stack"]["id"], "key": "stack", "value": ["Go", "Python"]},
            {"field_id": questions["seats"]["id"], "key": "seats", "value": 40},
            {"field_id": questions["partner"]["id"], "key": "partner", "value": True},
            {
                "field_id": questions["legacy_note"]["id"],
                "key": "legacy_note",
                "value": "Asked at the 2026 booth too",
            },
        ]
        for index, (first, company, extra) in enumerate(
            [
                ("Ada", LONG_COMPANY, answers),
                ("Grace", "United States Navy", []),
                ("Linus", "Kernel", []),
            ]
        ):
            key = f"00000000-0000-4000-8000-00000000010{index}"
            saved = await api.post(
                f"/v1/events/{event['id']}/leads",
                json={
                    "client_uuid": key,
                    "captured_at": "2027-05-03T10:15:00-07:00",
                    "source_type": "manual",
                    "first_name": first,
                    "last_name": "Lead",
                    "email": f"{first.lower()}@example.com",
                    "company": company,
                    "job_title": "Director of Platform Engineering",
                    "notes": LONG_NOTES if index == 0 else "",
                    "hot_flag": index == 0,
                    "custom_values": extra,
                },
                headers={**headers, "Idempotency-Key": key},
            )
            assert saved.status_code == 201, saved.text
        retired = await api.delete(
            f"/v1/events/{event['id']}/custom-fields/{questions['legacy_note']['id']}",
            headers=headers,
        )
        assert retired.status_code == 204, retired.text
    return event["id"], token


async def _colleague_saves(portal_url: str, token: str, lead_id: str, company: str) -> None:
    async with httpx.AsyncClient(base_url=portal_url) as api:
        saved = await api.patch(
            f"/v1/leads/{lead_id}",
            json={"company": company},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert saved.status_code == 200, saved.text


@pytest.mark.parametrize("width,theme", APPEARANCES)
async def test_review_clear_explains_missing_answers_and_preserves_edits(
    portal, browser_page, width, theme
):
    page = browser_page
    await page.set_viewport_size({"width": width, "height": 900})
    await page.emulate_media(color_scheme=theme)
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    await otp_sign_in(page, portal, "owner@example.com")
    event_id, _ = await _seed(portal)
    await page.goto(portal + f"/admin/events/{event_id}/leads")
    await page.get_by_role("link", name="Grace Lead").click()
    await page.get_by_label("Notes", exact=True).fill("Follow up next week")
    await page.get_by_label("Needs review", exact=True).uncheck()
    await page.get_by_role("button", name="Save", exact=True).click()
    status = page.get_by_role("status")
    await expect(status).to_contain_text("Lead saved. Still needs review.")
    await expect(status.get_by_role("link", name="Seats")).to_be_visible()
    await expect(page.get_by_label("Notes", exact=True)).to_have_value("Follow up next week")
    await expect(page.get_by_label("Needs review", exact=True)).to_be_checked()
    await status.get_by_role("link", name="Seats").click()
    await expect(page.get_by_label("Seats")).to_be_in_viewport()
    await page.screenshot(
        path=str(ARTIFACTS / f"lead-review-retained-{width}-{theme}.png"), full_page=True
    )
    await assert_no_horizontal_overflow(page)
    await page.get_by_label("Seats").fill("0")
    await page.get_by_label("Needs review", exact=True).uncheck()
    await page.get_by_role("button", name="Save", exact=True).click()
    await expect(page.get_by_role("status")).to_have_text("Lead saved.")
    await expect(page.get_by_label("Needs review", exact=True)).not_to_be_checked()
    await expect(page.get_by_label("Seats")).to_have_value("0")
    await expect(page.get_by_label("Notes", exact=True)).to_have_value("Follow up next week")


@pytest.mark.parametrize("width,theme", APPEARANCES)
async def test_the_lead_detail_holds_every_question_type_and_a_retired_answer(
    portal, browser_page, width, theme
):
    page = browser_page
    await page.set_viewport_size({"width": width, "height": 900})
    await page.emulate_media(color_scheme=theme)
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    await otp_sign_in(page, portal, "owner@example.com")
    event_id, _ = await _seed(portal)
    await page.goto(portal + f"/admin/events/{event_id}/leads")
    await page.get_by_role("link", name="Ada Lead").click()
    await expect(page.get_by_role("heading", name="Ada Lead")).to_be_visible()
    await expect(page.get_by_label("Interest")).to_have_value("Platform")
    await expect(page.get_by_role("checkbox", name="Go")).to_be_checked()
    await expect(page.get_by_role("checkbox", name="Rust")).not_to_be_checked()
    await expect(page.get_by_label("Seats")).to_have_value("40")
    await expect(page.get_by_label("Partner")).to_have_value("yes")
    await expect(page.get_by_role("heading", name="Answers to retired questions")).to_be_visible()
    await expect(page.get_by_text("Asked at the 2026 booth too")).to_be_visible()
    await page.screenshot(
        path=str(ARTIFACTS / f"lead-detail-answers-{width}-{theme}.png"), full_page=True
    )
    await assert_no_horizontal_overflow(page)
    # The destructive action is in the sidebar; it must still be reachable and visibly focused.
    delete_button = page.get_by_role("button", name="Delete lead…")
    await delete_button.focus()
    await assert_focus_is_visible(delete_button)


@pytest.mark.parametrize("width,theme", APPEARANCES)
async def test_the_delete_confirmation_names_the_lead_and_fits_the_screen(
    portal, browser_page, width, theme
):
    """The confirmation page is the last thing an admin sees before an irreversible delete, so
    the name, the warning, and both actions have to be on screen at phone width."""
    page = browser_page
    await page.set_viewport_size({"width": width, "height": 900})
    await page.emulate_media(color_scheme=theme)
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    await otp_sign_in(page, portal, "owner@example.com")
    event_id, _ = await _seed(portal)
    await page.goto(portal + f"/admin/events/{event_id}/leads")
    await page.get_by_role("link", name="Ada Lead").click()
    await page.get_by_role("button", name="Delete lead…").click()
    await expect(page.get_by_role("heading", name="Delete this lead?")).to_be_visible()
    await expect(page.get_by_role("heading", name="Ada Lead")).to_be_visible()
    await expect(page.get_by_text("This cannot be undone.")).to_be_visible()
    confirm = page.get_by_role("button", name="Delete lead", exact=True)
    await expect(confirm).to_be_visible()
    await expect(page.get_by_role("link", name="Cancel")).to_be_visible()
    await page.screenshot(
        path=str(ARTIFACTS / f"lead-confirm-{width}-{theme}.png"), full_page=True
    )
    await assert_no_horizontal_overflow(page)
    await confirm.focus()
    await assert_focus_is_visible(confirm)
    await confirm.click()
    await expect(page.get_by_text("The lead was deleted.")).to_be_visible()
    await expect(page.get_by_role("link", name="Ada Lead")).to_have_count(0)
    await page.screenshot(
        path=str(ARTIFACTS / f"leads-after-delete-{width}-{theme}.png"), full_page=True
    )
    await assert_no_horizontal_overflow(page)


@pytest.mark.parametrize("width,theme", APPEARANCES)
async def test_a_colleagues_save_shows_a_readable_conflict_panel(
    portal, browser_page, width, theme
):
    """Scenario 12 in a browser: the admin's entries stay, the current values are shown beside
    them, and the differing rows are marked. This is the densest layout in the slice."""
    page = browser_page
    await page.set_viewport_size({"width": width, "height": 900})
    await page.emulate_media(color_scheme=theme)
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    await otp_sign_in(page, portal, "owner@example.com")
    event_id, token = await _seed(portal)
    await page.goto(portal + f"/admin/events/{event_id}/leads")
    await page.get_by_role("link", name="Ada Lead").click()
    lead_id = page.url.split("/admin/leads/")[1].split("?")[0]
    await page.get_by_label("Company").fill("Analytical Engines Ltd")
    await page.get_by_label("Notes").fill("Typed while the phone was syncing")
    await _colleague_saves(portal, token, lead_id, "Difference Engines GmbH")
    await page.get_by_role("button", name="Save", exact=True).click()
    await expect(
        page.get_by_role("heading", name="Someone else saved this lead first.")
    ).to_be_visible()
    await expect(page.get_by_label("Company")).to_have_value("Analytical Engines Ltd")
    await expect(page.get_by_label("Notes")).to_have_value("Typed while the phone was syncing")
    await expect(page.get_by_text("Difference Engines GmbH")).to_be_visible()
    await page.screenshot(
        path=str(ARTIFACTS / f"lead-conflict-{width}-{theme}.png"), full_page=True
    )
    await assert_no_horizontal_overflow(page)
    # Saving again from the re-rendered form succeeds: it carries the current updated_at.
    await page.get_by_role("button", name="Save", exact=True).click()
    await expect(page.get_by_text("Lead saved.")).to_be_visible()
    await expect(page.get_by_label("Company")).to_have_value("Analytical Engines Ltd")


@pytest.mark.parametrize("width,theme", APPEARANCES)
async def test_the_lead_list_filters_and_its_empty_state_read_at_every_size(
    portal, browser_page, width, theme
):
    page = browser_page
    await page.set_viewport_size({"width": width, "height": 900})
    await page.emulate_media(color_scheme=theme)
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    await otp_sign_in(page, portal, "owner@example.com")
    event_id, _ = await _seed(portal)
    await page.goto(portal + f"/admin/events/{event_id}/leads")
    await expect(page.get_by_role("status")).to_contain_text("3 of 3 matching leads")
    await page.get_by_label("Hot leads only").check()
    await page.get_by_role("button", name="Apply filters").click()
    await expect(page.get_by_role("status")).to_contain_text("1 of 1 matching lead")
    await page.screenshot(path=str(ARTIFACTS / f"leads-filtered-{width}-{theme}.png"))
    await assert_no_horizontal_overflow(page)
    # A filter combination nothing matches must say so rather than look broken.
    await page.get_by_label("Review").select_option("open")
    await page.get_by_role("button", name="Apply filters").click()
    await expect(page.get_by_text("No leads match these filters.")).to_be_visible()
    await page.screenshot(path=str(ARTIFACTS / f"leads-empty-{width}-{theme}.png"), full_page=True)
    await assert_no_horizontal_overflow(page)
    await page.get_by_role("link", name="Reset").click()
    await expect(page.get_by_role("status")).to_contain_text("3 of 3 matching leads")
    await page.get_by_role("link", name="Export entire event").click()
    await expect(page.get_by_role("heading", name="Export entire event")).to_be_visible()
    # The form's hidden CSRF input must not push the first download button down through the
    # `input + button` spacing rule: both buttons carry the same top margin, and on a desktop
    # width they share a row (the action row wraps by design at phone width).
    csv_button = page.get_by_role("button", name="Marketo CSV")
    json_button = page.get_by_role("button", name="Full JSON")
    margins = [
        await b.evaluate("el => getComputedStyle(el).marginTop") for b in (csv_button, json_button)
    ]
    assert margins[0] == margins[1] == "0px", margins
    if width >= 1280:
        csv_box, json_box = await csv_button.bounding_box(), await json_button.bounding_box()
        assert csv_box and json_box and abs(csv_box["y"] - json_box["y"]) <= 1, (csv_box, json_box)
    await page.screenshot(
        path=str(ARTIFACTS / f"export-counts-{width}-{theme}.png"), full_page=True
    )
    await assert_no_horizontal_overflow(page)


@pytest.mark.parametrize("width,theme", APPEARANCES)
async def test_a_multiple_choice_option_label_is_not_broken_into_a_column(
    portal, browser_page, width, theme
):
    """Every multiple-choice question renders a checkbox group. Its option labels must read as
    words, not as one letter per line, and the boxes must be the size the rest of the form's
    checkboxes are."""
    page = browser_page
    await page.set_viewport_size({"width": width, "height": 900})
    await page.emulate_media(color_scheme=theme)
    await otp_sign_in(page, portal, "owner@example.com")
    event_id, _ = await _seed(portal)
    await page.goto(portal + f"/admin/events/{event_id}/leads")
    await page.get_by_role("link", name="Ada Lead").click()
    await expect(page.get_by_role("group", name="Stack")).to_be_visible()
    reference = await page.get_by_text("Hot lead", exact=True).bounding_box()
    for option in ("Go", "Rust", "Python"):
        box = await page.get_by_role("group", name="Stack").get_by_text(
            option, exact=True
        ).bounding_box()
        assert box["height"] <= reference["height"] * 1.5, (
            f"the {option!r} option is {box['height']:.0f}px tall against a "
            f"{reference['height']:.0f}px single-line label: its text is wrapping per character"
        )
    boxes = page.get_by_role("group", name="Stack").get_by_role("checkbox")
    for index in range(await boxes.count()):
        box = await boxes.nth(index).bounding_box()
        assert box["width"] <= 32 and box["height"] <= 32, (
            f"checkbox {index} renders {box['width']:.0f}x{box['height']:.0f}px; the form's "
            "other checkboxes are 20x20"
        )
