from pathlib import Path

import pytest
from playwright.async_api import async_playwright, expect

from app.config import settings
from app.core.email import get_email_provider
from tests.browser.harness import synthetic_portal

ARTIFACTS = Path(__file__).resolve().parents[3] / "output" / "playwright"


@pytest.fixture
def portal(monkeypatch):
    with synthetic_portal(monkeypatch) as url:
        yield url


@pytest.fixture
def javascript_enabled():
    return True


@pytest.fixture
async def browser_page(javascript_enabled):
    # Missing Playwright/browser installation must fail, never silently skip this suite.
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(
            viewport={"width": 1280, "height": 900}, java_script_enabled=javascript_enabled
        )
        yield page
        await browser.close()


async def assert_no_horizontal_overflow(page):
    assert await page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


async def otp_sign_in(page, portal, email):
    await page.goto(portal + "/admin/auth/sign-in")
    await page.get_by_label("Work email").fill(email)
    await page.get_by_role("button", name="Send sign-in code").click()
    await expect(page.get_by_role("heading", name="Check your email.")).to_be_visible()
    await page.get_by_label("Sign-in code", exact=True).fill(get_email_provider().sent[email])
    await page.get_by_role("button", name="Sign in", exact=True).click()


@pytest.mark.parametrize("javascript_enabled", [True, False])
async def test_real_oidc_navigation_and_logout(portal, browser_page, javascript_enabled):
    page = browser_page
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    await page.goto(portal + "/admin/")
    await page.get_by_role("button", name="Continue with SSO").click()
    if not javascript_enabled:
        await page.get_by_role("link", name="Continue with SSO").click()
    await expect(page.get_by_role("heading", name="Events", exact=True)).to_be_visible()
    assert page.url == portal + "/admin/"
    await page.get_by_role("button", name="Sign out").click()
    await expect(page.get_by_label("Work email")).to_be_visible()
    assert not errors


@pytest.mark.parametrize(
    "width,theme", [(1280, "light"), (375, "light"), (1280, "dark"), (375, "dark")]
)
async def test_otp_keyboard_errors_roles_and_layout(
    portal, browser_page, monkeypatch, width, theme
):
    page = browser_page
    await page.set_viewport_size({"width": width, "height": 900})
    await page.emulate_media(color_scheme=theme)
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    await page.goto(portal + "/admin/auth/sign-in")
    await page.keyboard.press("Tab")
    await expect(page.get_by_role("link", name="Skip to content")).to_be_focused()
    assert (
        await page.get_by_role("link", name="Skip to content").evaluate(
            "element => getComputedStyle(element).outlineStyle"
        )
        != "none"
    )
    await page.keyboard.press("Tab")
    await page.keyboard.press("Tab")
    await expect(page.get_by_role("button", name="Continue with SSO")).to_be_focused()
    await page.keyboard.press("Tab")
    await expect(page.get_by_label("Work email")).to_be_focused()
    await page.keyboard.type("owner@example.com")
    await page.screenshot(path=str(ARTIFACTS / f"sign-in-{width}-{theme}.png"), full_page=True)
    await assert_no_horizontal_overflow(page)
    await page.keyboard.press("Tab")
    await page.keyboard.press("Enter")
    await expect(page.get_by_role("heading", name="Check your email.")).to_be_visible()
    good_code = get_email_provider().sent["owner@example.com"]
    wrong_code = "111111" if good_code != "111111" else "222222"
    await page.get_by_label("Sign-in code", exact=True).fill(wrong_code)
    await page.get_by_role("button", name="Sign in", exact=True).click()
    await expect(page.get_by_role("alert")).to_have_text("That code was not accepted. Try again.")
    await page.screenshot(path=str(ARTIFACTS / f"code-error-{width}-{theme}.png"), full_page=True)
    await page.get_by_label("Sign-in code", exact=True).fill(good_code)
    await page.get_by_role("button", name="Sign in", exact=True).click()
    await expect(page.get_by_role("heading", name="Events", exact=True)).to_be_visible()
    await page.screenshot(path=str(ARTIFACTS / f"signed-in-{width}-{theme}.png"), full_page=True)
    assert not await page.evaluate(
        "Object.keys(localStorage).length || Object.keys(sessionStorage).length"
    )
    await page.get_by_role("button", name="Sign out").click()
    await otp_sign_in(page, portal, "member@example.com")
    await expect(page.get_by_role("heading", name="Access denied.")).to_be_visible()
    await page.screenshot(
        path=str(ARTIFACTS / f"access-denied-{width}-{theme}.png"), full_page=True
    )
    await assert_no_horizontal_overflow(page)
    monkeypatch.setattr(settings, "organization_name", "Very long company name " * 12)
    await page.goto(portal + "/admin/auth/sign-in")
    await page.evaluate("document.documentElement.style.fontSize = '200%'")
    await assert_no_horizontal_overflow(page)
    await expect(page.get_by_role("button", name="Send sign-in code")).to_be_visible()
    await page.screenshot(
        path=str(ARTIFACTS / f"zoom-long-name-{width}-{theme}.png"), full_page=True
    )


@pytest.mark.parametrize("width", [1280, 375])
async def test_company_page_save_and_conflict(portal, browser_page, width):
    """An admin edits company details in a real browser; a colleague's save in between is
    shown as a conflict that keeps the admin's entries."""
    import httpx

    page = browser_page
    await page.set_viewport_size({"width": width, "height": 900})
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    await otp_sign_in(page, portal, "owner@example.com")
    await expect(page.get_by_role("heading", name="Events", exact=True)).to_be_visible()
    await page.get_by_role("link", name="Company").first.click()
    await expect(page.get_by_role("heading", name="Company")).to_be_visible()
    await page.get_by_label("Company name").fill("Acme Events")
    await page.get_by_label("Support email").fill("help@acme.example.com")
    await page.screenshot(path=str(ARTIFACTS / f"company-{width}.png"), full_page=True)
    await assert_no_horizontal_overflow(page)
    await page.get_by_role("button", name="Save").click()
    await expect(page.get_by_role("status")).to_have_text("Company details saved.")
    await expect(page.get_by_label("Company name")).to_have_value("Acme Events")

    # A colleague saves through the API while this form is open.
    async with httpx.AsyncClient(base_url=portal) as api:
        r = await api.post("/v1/auth/email/start", json={"email": "owner@example.com"})
        code = get_email_provider().sent["owner@example.com"]
        tokens = (
            await api.post(
                "/v1/auth/email/verify",
                json={"auth_request_id": r.json()["auth_request_id"], "code": code},
            )
        ).json()
        r = await api.patch(
            "/v1/company",
            json={"expected_revision": 1, "display_name": "Colleague Co"},
            headers={"Authorization": f"Bearer {tokens['access_token']}"},
        )
        assert r.status_code == 200, r.text
    await page.get_by_label("Company name").fill("My Entry Co")
    await page.get_by_role("button", name="Save").click()
    await expect(page.get_by_role("heading", name="Someone else saved first.")).to_be_visible()
    await expect(page.get_by_label("Company name")).to_have_value("My Entry Co")
    await page.screenshot(path=str(ARTIFACTS / f"company-conflict-{width}.png"), full_page=True)
    await assert_no_horizontal_overflow(page)
    await page.get_by_role("button", name="Save").click()
    await expect(page.get_by_role("status")).to_have_text("Company details saved.")


async def test_conflict_render_warns_before_leaving(portal, browser_page):
    """After a conflict the form holds the admin's unsaved entries; leaving must ask first.
    Headless browsers suppress the visible prompt, so assert the mechanism: the page's
    beforeunload handler cancels the event on a conflict render and not on a fresh form."""
    import httpx

    armed = "() => !window.dispatchEvent(new Event('beforeunload', {cancelable: true}))"
    page = browser_page
    await otp_sign_in(page, portal, "owner@example.com")
    await page.goto(portal + "/admin/company")
    await page.wait_for_load_state("networkidle")
    assert await page.evaluate(armed) is False  # nothing typed yet: leaving is free
    async with httpx.AsyncClient(base_url=portal) as api:
        r = await api.post("/v1/auth/email/start", json={"email": "owner@example.com"})
        code = get_email_provider().sent["owner@example.com"]
        tokens = (
            await api.post(
                "/v1/auth/email/verify",
                json={"auth_request_id": r.json()["auth_request_id"], "code": code},
            )
        ).json()
        r = await api.patch(
            "/v1/company",
            json={"expected_revision": 0, "display_name": "Colleague Co"},
            headers={"Authorization": f"Bearer {tokens['access_token']}"},
        )
        assert r.status_code == 200, r.text
    await page.get_by_label("Company name").fill("My Entry Co")
    assert await page.evaluate(armed) is True  # typing arms it
    await page.get_by_role("button", name="Save").click()
    await expect(page.get_by_role("heading", name="Someone else saved first.")).to_be_visible()
    await page.wait_for_load_state("networkidle")
    assert await page.evaluate(armed) is True  # the conflict render starts armed
    # Submitting the form (saving again) disarms it so the navigation is not blocked.
    await page.get_by_role("button", name="Save").click()
    await expect(page.get_by_role("status")).to_have_text("Company details saved.")


@pytest.mark.parametrize("width", [1280, 375])
async def test_team_page_add_and_remove_access(portal, browser_page, width):
    """An owner adds a teammate and removes their access in a real browser; the removal
    confirms first on a page that names the person."""
    page = browser_page
    await page.set_viewport_size({"width": width, "height": 900})
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    await otp_sign_in(page, portal, "owner@example.com")
    await page.get_by_role("link", name="Team").first.click()
    await expect(page.get_by_role("heading", name="Team", exact=True)).to_be_visible()
    await page.get_by_label("Work email").fill("grace@example.com")
    await page.get_by_label("Display name").fill("Grace Hopper")
    await page.get_by_label("Role").select_option("admin")
    await page.get_by_role("button", name="Add teammate").click()
    await expect(page.get_by_role("status")).to_have_text("Teammate added.")
    await expect(page.get_by_text("Grace Hopper")).to_be_visible()
    await page.screenshot(path=str(ARTIFACTS / f"team-{width}.png"), full_page=True)
    await assert_no_horizontal_overflow(page)
    await page.get_by_role("button", name="Remove access").click()
    await expect(page.get_by_role("heading", name="Remove access?")).to_be_visible()
    await expect(page.get_by_text("grace@example.com")).to_be_visible()
    await page.screenshot(path=str(ARTIFACTS / f"team-remove-{width}.png"), full_page=True)
    await page.get_by_role("button", name="Remove access").click()
    await expect(page.get_by_role("status")).to_have_text("Access removed.")
    await expect(page.get_by_text("Removed", exact=True)).to_be_visible()
    await expect(page.get_by_role("button", name="Restore access")).to_be_visible()


@pytest.mark.parametrize(
    "width,theme", [(1280, "light"), (375, "light"), (1280, "dark"), (375, "dark")]
)
async def test_team_table_layout_focus_order_and_long_content(
    portal, browser_page, width, theme
):
    """Spec section 4 and scenario 20 for the Team page: the table survives a 375 px viewport
    and long names/addresses, the page itself never scrolls sideways, the primary action stays
    reachable, focus is visible and ordered, and both appearances are legible."""
    from sqlalchemy import select

    from app.core.security import now
    from app.database import SessionLocal
    from app.models import User

    page = browser_page
    await page.set_viewport_size({"width": width, "height": 900})
    await page.emulate_media(color_scheme=theme)
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    await otp_sign_in(page, portal, "owner@example.com")

    # A realistic team: an ordinary teammate, someone with a very long name and address, and
    # someone whose access is already removed.
    long_name = "Bartholomew Featherstonehaugh-Wolfeschlegelsteinhausenbergerdorff III"
    long_email = "bartholomew.featherstonehaugh.wolfeschlegelstein@marketing.example.com"
    async with SessionLocal() as db:
        db.add_all(
            [
                User(email="rep@example.com", full_name="Rey Ortiz", role="member"),
                User(email=long_email, full_name=long_name, role="admin"),
                User(
                    email="left@example.com",
                    full_name="Sam Departed",
                    role="member",
                    disabled_at=now(),
                ),
            ]
        )
        await db.commit()
        assert (await db.execute(select(User.id))).scalars().all()

    await page.goto(portal + "/admin/team")
    await expect(page.get_by_role("heading", name="Team", exact=True)).to_be_visible()

    # Focus order: skip link, wordmark, the three navigation links, then the add form in
    # source order. Nothing in the policy card or the table steals a stop before them.
    expected_focus = [
        page.get_by_role("link", name="Skip to content"),
        page.get_by_role("link", name="scanme management home"),
        page.get_by_role("navigation").get_by_role("link", name="Events"),
        page.get_by_role("navigation").get_by_role("link", name="Company"),
        page.get_by_role("navigation").get_by_role("link", name="Team"),
        page.get_by_role("navigation", name="Management").get_by_role("link", name="Storage"),
        page.get_by_role("navigation", name="Management").get_by_role("link", name="Activity"),
        page.get_by_role("button", name="Sign out"),
        page.locator("#email"),
        page.locator("#full_name"),
        page.locator("#role"),
        page.get_by_role("button", name="Add teammate"),
    ]
    for target in expected_focus:
        await page.keyboard.press("Tab")
        await expect(target).to_be_focused()
    assert (
        await page.get_by_role("button", name="Add teammate").evaluate(
            "element => getComputedStyle(element).outlineStyle"
        )
        != "none"
    )

    await expect(page.get_by_text(long_name, exact=True)).to_be_visible()
    await expect(page.get_by_text(long_email, exact=True)).to_be_visible()
    await expect(page.get_by_text("Removed", exact=True)).to_be_visible()
    await page.screenshot(path=str(ARTIFACTS / f"team-people-{width}-{theme}.png"), full_page=True)

    # The page never scrolls sideways; a narrow table may scroll inside its own region only.
    await assert_no_horizontal_overflow(page)
    region = page.locator(".table-scroll")
    assert await region.evaluate(
        "element => element.scrollWidth <= element.parentElement.clientWidth + 1"
        " || element.clientWidth < element.scrollWidth"
    )
    # The primary action and every row's controls stay inside the viewport (spec section 4).
    for name in ("Add teammate", "Remove access", "Change role", "Rename"):
        box = await page.get_by_role("button", name=name).first.bounding_box()
        assert box is not None and box["x"] >= 0 and box["x"] + box["width"] <= width + 1, (
            name,
            box,
        )

    # The confirmation names the person, in both appearances and at both widths.
    await page.get_by_role("button", name="Remove access").first.click()
    await expect(page.get_by_role("heading", name="Remove access?")).to_be_visible()
    await page.screenshot(
        path=str(ARTIFACTS / f"team-confirm-{width}-{theme}.png"), full_page=True
    )
    await assert_no_horizontal_overflow(page)
    await page.get_by_role("link", name="Cancel").click()
    await expect(page.get_by_role("heading", name="Team", exact=True)).to_be_visible()


@pytest.mark.parametrize("width", [1280, 375])
async def test_team_table_columns_are_wide_enough_to_read(portal, browser_page, width):
    """Spec section 4 ( "A narrow table may scroll within its own region; the page
    and primary actions must remain usable at 375 px width", scenario 20 "long names").

    `.table-scroll` never scrolls, because `main { overflow-wrap: anywhere }` lets every cell
    wrap between characters. The table therefore always "fits" and instead shreds: the Role and
    Access columns render one or two characters per line, and a long address becomes a column of
    single letters. A column must be at least as wide as the longest word it has to show, or the
    region must scroll instead.
    """
    from app.database import SessionLocal
    from app.models import User

    page = browser_page
    await page.set_viewport_size({"width": width, "height": 900})
    await otp_sign_in(page, portal, "owner@example.com")
    async with SessionLocal() as db:
        db.add(User(email="rep@example.com", full_name="Rey Ortiz", role="member"))
        await db.commit()
    await page.goto(portal + "/admin/team")
    await expect(page.get_by_role("heading", name="Team", exact=True)).to_be_visible()

    if width < 640:
        # Phones get one card per person: no header row, each cell labelled, nothing shredded.
        assert not await page.locator(".data-table thead").is_visible()
        labels = await page.locator(".data-table td[data-label]").evaluate_all(
            "cells => cells.map(cell => getComputedStyle(cell, '::before').content)"
        )
        assert '"Name"' in labels and '"Role"' in labels and '"Access"' in labels
        await assert_no_horizontal_overflow(page)
        return
    widths = await page.locator(".data-table thead th").evaluate_all(
        "elements => elements.map(element => Math.round(element.getBoundingClientRect().width))"
    )
    region = page.locator(".table-scroll")
    scrolls = await region.evaluate("element => element.scrollWidth > element.clientWidth")
    # "Member" and "Active" are the widest words those two columns ever hold; 56 px is their
    # rendered width at this page's .95rem table font.
    assert scrolls or min(widths[1], widths[2]) >= 56, (widths, scrolls)
    assert scrolls or widths[0] >= 120, (widths, scrolls)


@pytest.mark.parametrize("width", [1280, 375])
async def test_event_create_edit_and_archive(portal, browser_page, width):
    """An owner creates an event from the portal, edits it, and archives it in a real browser."""
    page = browser_page
    await page.set_viewport_size({"width": width, "height": 900})
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    await otp_sign_in(page, portal, "owner@example.com")
    await page.get_by_role("link", name="Events").first.click()
    await expect(page.get_by_role("heading", name="Events", exact=True)).to_be_visible()
    await page.get_by_role("link", name="New event").click()
    await page.get_by_label("Event name").fill("RSAC 2027")
    await page.get_by_label("Start date").fill("2027-05-03")
    await page.get_by_label("Location", exact=False).fill("Moscone")
    await page.screenshot(path=str(ARTIFACTS / f"event-new-{width}.png"), full_page=True)
    await assert_no_horizontal_overflow(page)
    await page.get_by_role("button", name="Create event").click()
    await expect(page.get_by_role("heading", name="RSAC 2027")).to_be_visible()
    await expect(page.get_by_role("status")).to_have_text("Event saved.")
    await page.screenshot(path=str(ARTIFACTS / f"event-overview-{width}.png"), full_page=True)
    await assert_no_horizontal_overflow(page)
    await page.get_by_role("link", name="Settings").click()
    await page.get_by_label("Event name").fill("RSAC 2027 (Booth 4)")
    await page.get_by_role("button", name="Save", exact=True).click()
    await expect(page.get_by_role("status")).to_have_text("Event settings saved.")
    await page.get_by_role("button", name="Archive event").click()
    await expect(page.get_by_role("heading", name="Events", exact=True)).to_be_visible()
    await expect(page.get_by_text("No active events")).to_be_visible()
    await expect(page.get_by_text("RSAC 2027 (Booth 4)")).to_be_visible()
    await page.screenshot(path=str(ARTIFACTS / f"events-archived-{width}.png"), full_page=True)


@pytest.mark.parametrize("width", [1280, 375])
async def test_questions_editor_keyboard_add_reorder_retire(portal, browser_page, width):
    """An admin adds two questions, then reorders and retires one with the keyboard."""
    import httpx

    page = browser_page
    await page.set_viewport_size({"width": width, "height": 900})
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    await otp_sign_in(page, portal, "owner@example.com")
    async with httpx.AsyncClient(base_url=portal) as api:
        r = await api.post("/v1/auth/email/start", json={"email": "owner@example.com"})
        code = get_email_provider().sent["owner@example.com"]
        tokens = (
            await api.post(
                "/v1/auth/email/verify",
                json={"auth_request_id": r.json()["auth_request_id"], "code": code},
            )
        ).json()
        headers = {"Authorization": f"Bearer {tokens['access_token']}"}
        ev = (
            await api.post(
                "/v1/events",
                json={"name": "RSAC 2027", "timezone": "UTC", "starts_at": "2027-05-03"},
                headers=headers,
            )
        ).json()
    await page.goto(portal + f"/admin/events/{ev['id']}/questions")
    await expect(page.get_by_role("heading", name="Questions", exact=True)).to_be_visible()
    await page.get_by_label("Question", exact=True).fill("Budget (USD)")
    await page.get_by_label("Answer type").select_option("number")
    await page.get_by_label("Question", exact=True).focus()
    await page.keyboard.press("Enter")  # submit the add form from the keyboard
    await expect(page.get_by_role("status")).to_have_text("Questions saved.")
    await page.get_by_label("Question", exact=True).fill("Interest")
    await page.get_by_label("Answer type").select_option("single_select")
    await page.get_by_label("Options", exact=False).last.fill("Platform\nPricing")
    await page.get_by_role("button", name="Add question").click()
    await expect(page.get_by_role("status")).to_have_text("Questions saved.")
    await page.screenshot(path=str(ARTIFACTS / f"questions-{width}.png"), full_page=True)
    # Move up follows the row's hidden inputs and Move down does not; both sit on one row.
    up_box = await page.get_by_role("button", name="Move Budget (USD) up").bounding_box()
    down_box = await page.get_by_role("button", name="Move Budget (USD) down").bounding_box()
    assert up_box and down_box and abs(up_box["y"] - down_box["y"]) <= 1, (up_box, down_box)
    await assert_no_horizontal_overflow(page)
    await page.get_by_role("button", name="Move Budget (USD) down").focus()
    await page.keyboard.press("Enter")
    await expect(page.get_by_role("status")).to_have_text("Questions saved.")
    labels = await page.locator(".preview-label").all_inner_texts()
    assert [t.split(" *")[0].strip() for t in labels] == ["Interest", "Budget (USD)"]
    await page.get_by_role("button", name="Retire Interest").click()
    await expect(page.get_by_role("status")).to_have_text("Questions saved.")
    await expect(page.get_by_role("heading", name="Retired")).to_be_visible()
    await page.screenshot(path=str(ARTIFACTS / f"questions-retired-{width}.png"), full_page=True)
    await assert_no_horizontal_overflow(page)


@pytest.mark.parametrize("width", [1280, 375])
async def test_lead_list_detail_and_export_page(portal, browser_page, width):
    """An admin finds a lead by search, corrects it with the keyboard, and reads the export
    counts; the list and the detail form stay usable at phone width."""
    import httpx

    page = browser_page
    await page.set_viewport_size({"width": width, "height": 900})
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    await otp_sign_in(page, portal, "owner@example.com")
    async with httpx.AsyncClient(base_url=portal) as api:
        r = await api.post("/v1/auth/email/start", json={"email": "owner@example.com"})
        code = get_email_provider().sent["owner@example.com"]
        tokens = (
            await api.post(
                "/v1/auth/email/verify",
                json={"auth_request_id": r.json()["auth_request_id"], "code": code},
            )
        ).json()
        headers = {"Authorization": f"Bearer {tokens['access_token']}"}
        ev = (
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
        for i, (first, company) in enumerate(
            [("Ada", "Analytical Engines"), ("Grace", "Navy"), ("Linus", "Kernel")]
        ):
            key = f"00000000-0000-4000-8000-00000000000{i}"
            saved = await api.post(
                f"/v1/events/{ev['id']}/leads",
                json={
                    "client_uuid": key,
                    "captured_at": "2027-05-03T10:15:00-07:00",
                    "source_type": "manual",
                    "first_name": first,
                    "last_name": "Lead",
                    "email": f"{first.lower()}@example.com",
                    "company": company,
                    "hot_flag": i == 0,
                },
                headers={**headers, "Idempotency-Key": key},
            )
            assert saved.status_code == 201, saved.text
    await page.goto(portal + f"/admin/events/{ev['id']}/leads")
    await expect(page.get_by_role("heading", name="Leads", exact=True)).to_be_visible()
    await expect(page.get_by_role("status")).to_contain_text("3 of 3 matching leads")
    await page.screenshot(path=str(ARTIFACTS / f"leads-{width}.png"), full_page=True)
    await assert_no_horizontal_overflow(page)
    await page.get_by_label("Search name, email, or company").fill("Analytical")
    await page.keyboard.press("Enter")
    await expect(page.get_by_role("status")).to_contain_text("1 of 1 matching lead")
    assert "Analytical" not in page.url
    await page.get_by_role("link", name="Ada Lead").click()
    await expect(page.get_by_role("heading", name="Ada Lead")).to_be_visible()
    await page.get_by_label("Company").fill("Analytical Engines Ltd")
    await page.get_by_label("Notes").fill("Wants a demo")
    await page.get_by_label("Notes").press("Tab")
    await page.get_by_role("button", name="Save", exact=True).click()
    await expect(page.get_by_role("status")).to_have_text("Lead saved.")
    await expect(page.get_by_label("Company")).to_have_value("Analytical Engines Ltd")
    await page.screenshot(path=str(ARTIFACTS / f"lead-detail-{width}.png"), full_page=True)
    await assert_no_horizontal_overflow(page)
    await page.goto(portal + f"/admin/events/{ev['id']}/export")
    await expect(page.get_by_role("heading", name="Export entire event")).to_be_visible()
    await expect(page.locator("dd").first).to_have_text("3")
    await page.screenshot(path=str(ARTIFACTS / f"export-{width}.png"), full_page=True)
    await assert_no_horizontal_overflow(page)


@pytest.mark.parametrize("width", [1280, 375])
async def test_storage_page_reports_measured_usage(portal, browser_page, width):
    """The Storage page renders company totals and a populated per-event table at both widths."""
    import httpx

    page = browser_page
    await page.set_viewport_size({"width": width, "height": 900})
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    await otp_sign_in(page, portal, "owner@example.com")
    async with httpx.AsyncClient(base_url=portal) as api:
        r = await api.post("/v1/auth/email/start", json={"email": "owner@example.com"})
        code = get_email_provider().sent["owner@example.com"]
        tokens = (
            await api.post(
                "/v1/auth/email/verify",
                json={"auth_request_id": r.json()["auth_request_id"], "code": code},
            )
        ).json()
        headers = {"Authorization": f"Bearer {tokens['access_token']}"}
        ev = (
            await api.post(
                "/v1/events",
                json={
                    "name": "Internationale Fachmesse für Veranstaltungstechnik 2027",
                    "timezone": "UTC",
                    "starts_at": "2027-05-03",
                },
                headers=headers,
            )
        ).json()
        upload = (
            await api.post("/v1/uploads", json={"content_type": "image/jpeg"}, headers=headers)
        ).json()
        saved = await api.post(
            f"/v1/events/{ev['id']}/leads",
            json={
                "client_uuid": "00000000-0000-4000-8000-0000000000aa",
                "captured_at": "2027-05-03T10:15:00+00:00",
                "source_type": "photo",
                "image_object_key": upload["object_key"],
                "email": "ada@example.com",
            },
            headers={**headers, "Idempotency-Key": "00000000-0000-4000-8000-0000000000aa"},
        )
        assert saved.status_code == 201, saved.text
    await page.get_by_role("link", name="Storage").click()
    await expect(page.get_by_role("cell", name="1 Unknown")).to_be_visible()
    await expect(page.get_by_role("heading", name="Storage", exact=True)).to_be_visible()
    await expect(page.get_by_text("Last successful measurement", exact=True)).to_be_visible()
    await page.screenshot(path=str(ARTIFACTS / f"storage-{width}.png"), full_page=True)
    await assert_no_horizontal_overflow(page)


@pytest.mark.parametrize("width", [1280, 375])
async def test_photo_cleanup_preview_page(portal, browser_page, width):
    """An admin reaches Remove photos from Storage for an archived event and previews it."""
    import httpx

    page = browser_page
    await page.set_viewport_size({"width": width, "height": 900})
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    await otp_sign_in(page, portal, "owner@example.com")
    async with httpx.AsyncClient(base_url=portal) as api:
        r = await api.post("/v1/auth/email/start", json={"email": "owner@example.com"})
        code = get_email_provider().sent["owner@example.com"]
        tokens = (
            await api.post(
                "/v1/auth/email/verify",
                json={"auth_request_id": r.json()["auth_request_id"], "code": code},
            )
        ).json()
        headers = {"Authorization": f"Bearer {tokens['access_token']}"}
        ev = (
            await api.post(
                "/v1/events",
                json={"name": "Past Expo", "timezone": "UTC", "starts_at": "2026-01-10"},
                headers=headers,
            )
        ).json()
        archived = await api.patch(
            f"/v1/events/{ev['id']}", json={"status": "archived"}, headers=headers
        )
        assert archived.status_code == 200, archived.text
    await page.goto(portal + "/admin/storage")
    await page.get_by_role("link", name="Remove photos…").click()
    await expect(page.get_by_role("heading", name="Remove photos", exact=True)).to_be_visible()
    await page.get_by_role("button", name="Preview removable photos").click()
    await expect(page.get_by_role("heading", name="No eligible photos")).to_be_visible()
    await page.screenshot(path=str(ARTIFACTS / f"cleanup-{width}.png"), full_page=True)
    await assert_no_horizontal_overflow(page)


@pytest.mark.parametrize("width", [1280, 375])
async def test_activity_page_lists_administration_actions(portal, browser_page, width):
    """After an admin renames the company, Activity shows who did what, without the values."""
    page = browser_page
    await page.set_viewport_size({"width": width, "height": 900})
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    await otp_sign_in(page, portal, "owner@example.com")
    await page.get_by_role("link", name="Company").click()
    await page.get_by_label("Company name").fill("Acme Events Secret Name")
    await page.get_by_role("button", name="Save").click()
    await expect(page.get_by_role("status")).to_contain_text("Company details saved.")
    await page.get_by_role("link", name="Activity").click()
    await expect(page.get_by_role("heading", name="Activity", exact=True)).to_be_visible()
    await expect(page.get_by_text("Company details saved")).to_be_visible()
    await expect(page.get_by_text("display_name")).to_be_visible()
    table = (await page.content()).split("<table")[1]
    assert "Secret Name" not in table  # field names and counts only, never the values
    await page.screenshot(path=str(ARTIFACTS / f"activity-{width}.png"), full_page=True)
    await assert_no_horizontal_overflow(page)


@pytest.mark.parametrize("width,theme", [(1280, "light"), (375, "dark")])
async def test_resumed_code_notice_and_throttle_copy(portal, browser_page, width, theme):
    """Both halves of the resend change are copy a person reads: the notice on the code page for
    the browser that already has a code, and the wait message for any other browser."""
    page = browser_page
    await page.set_viewport_size({"width": width, "height": 900})
    await page.emulate_media(color_scheme=theme)
    ARTIFACTS.mkdir(parents=True, exist_ok=True)

    await page.goto(portal + "/admin/auth/sign-in")
    await page.get_by_label("Work email").fill("owner@example.com")
    await page.get_by_role("button", name="Send sign-in code").click()
    await expect(page.get_by_role("heading", name="Check your email.")).to_be_visible()
    code = get_email_provider().sent["owner@example.com"]

    await page.get_by_role("link", name="Start again with another email").click()
    await expect(page.get_by_label("Work email")).to_be_visible()
    await page.get_by_label("Work email").fill("owner@example.com")
    await page.get_by_role("button", name="Send sign-in code").click()
    await expect(page.get_by_role("heading", name="Check your email.")).to_be_visible()
    await expect(page.get_by_role("status")).to_have_text(
        "We already sent a code to this address. Enter that code."
    )
    assert get_email_provider().sent["owner@example.com"] == code  # nothing was re-sent
    await page.screenshot(path=str(ARTIFACTS / f"code-resumed-{width}-{theme}.png"), full_page=True)
    await assert_no_horizontal_overflow(page)

    # Another browser typing the same address is told to wait, and is given no way to the code.
    context = await page.context.browser.new_context(
        viewport={"width": width, "height": 900}, color_scheme=theme
    )
    other = await context.new_page()
    await other.goto(portal + "/admin/auth/sign-in")
    await other.get_by_label("Work email").fill("owner@example.com")
    await other.get_by_role("button", name="Send sign-in code").click()
    await expect(other.get_by_role("alert")).to_have_text(
        "A code was sent to this address less than a minute ago. Wait a minute, then request "
        "another."
    )
    await other.screenshot(
        path=str(ARTIFACTS / f"sign-in-throttled-{width}-{theme}.png"), full_page=True
    )
    await assert_no_horizontal_overflow(other)
    await context.close()

    # The code the first browser was sent back to still signs it in.
    await page.get_by_label("Sign-in code", exact=True).fill(code)
    await page.get_by_role("button", name="Sign in", exact=True).click()
    await expect(page.get_by_role("heading", name="Events", exact=True)).to_be_visible()
