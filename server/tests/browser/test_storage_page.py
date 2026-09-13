"""The Storage page with real numbers in it (spec STORE-1, scenario 15).

`test_sign_in.py` opens the page on a deployment with no events and no photos, so its run
never renders the per-event table, a byte figure, an Unknown, or a failure line — the parts
most likely to break. This file seeds two events, a shared photo, measured and unmeasured
sizes, and a recorded provider failure, then reads the page at both widths in both
appearances, with the keyboard, and at 200% text.
"""

import httpx
import pytest
from playwright.async_api import expect

from app.core.email import get_email_provider
from tests.browser.test_company_page import CONTRAST
from tests.browser.test_sign_in import ARTIFACTS, assert_no_horizontal_overflow, otp_sign_in
from tests.browser.test_sign_in import browser_page as browser_page  # noqa: PLC0414
from tests.browser.test_sign_in import javascript_enabled as javascript_enabled  # noqa: PLC0414
from tests.browser.test_sign_in import portal as portal  # noqa: PLC0414

APPEARANCES = [(1280, "light"), (375, "light"), (1280, "dark"), (375, "dark")]


async def seed(portal_url: str) -> None:
    """Two events; one keeps a measured photo, a never-measured photo, and a photo shared with
    a duplicate record. One capture_image row carries a sanitized provider failure."""
    from datetime import UTC, datetime

    from sqlalchemy import update

    from app.database import SessionLocal
    from app.models import CaptureImage

    async with httpx.AsyncClient(base_url=portal_url) as api:
        started = await api.post("/v1/auth/email/start", json={"email": "owner@example.com"})
        code = get_email_provider().sent["owner@example.com"]
        tokens = (
            await api.post(
                "/v1/auth/email/verify",
                json={"auth_request_id": started.json()["auth_request_id"], "code": code},
            )
        ).json()
        headers = {"Authorization": f"Bearer {tokens['access_token']}"}
        events = []
        for name in ("RSAC 2027", "A conference with a deliberately long name for layout"):
            created = await api.post(
                "/v1/events",
                json={
                    "name": name,
                    "timezone": "America/Los_Angeles",
                    "starts_at": "2027-05-03",
                },
                headers=headers,
            )
            assert created.status_code == 201, created.text
            events.append(created.json()["id"])

        keys = []
        for index, (event, email) in enumerate(
            [(events[0], "ada@x.com"), (events[0], "grace@x.com"), (events[1], "linus@x.com")]
        ):
            presigned = await api.post(
                "/v1/uploads", json={"content_type": "image/jpeg"}, headers=headers
            )
            key = presigned.json()["object_key"]
            client_uuid = f"00000000-0000-4000-8000-00000000010{index}"
            saved = await api.post(
                f"/v1/events/{event}/leads",
                json={
                    "client_uuid": client_uuid,
                    "captured_at": "2027-05-03T10:15:00-07:00",
                    "source_type": "photo",
                    "image_object_key": key,
                    "email": email,
                },
                headers={**headers, "Idempotency-Key": client_uuid},
            )
            assert saved.status_code == 201, saved.text
            keys.append(key)

        # A second capture of the same attendee reusing the same object: a shared key.
        shared_uuid = "00000000-0000-4000-8000-000000000199"
        shared = await api.post(
            f"/v1/events/{events[0]}/leads",
            json={
                "client_uuid": shared_uuid,
                "captured_at": "2027-05-03T11:15:00-07:00",
                "source_type": "photo",
                "image_object_key": keys[0],
                "email": "ada@x.com",
            },
            headers={**headers, "Idempotency-Key": shared_uuid},
        )
        assert shared.status_code == 201, shared.text

    stamp = datetime(2027, 5, 4, 8, 0, tzinfo=UTC)
    async with SessionLocal.begin() as db:
        await db.execute(
            update(CaptureImage)
            .where(CaptureImage.object_key == keys[0])
            .values(byte_size=3 * 1024 * 1024 + 512 * 1024, size_checked_at=stamp)
        )
        await db.execute(
            update(CaptureImage)
            .where(CaptureImage.object_key == keys[2])
            .values(last_error="ClientError (SlowDown)", error_at=stamp)
        )


@pytest.mark.parametrize("width,theme", APPEARANCES)
async def test_the_storage_page_shows_real_numbers_at_both_widths_and_appearances(
    portal, browser_page, width, theme
):
    page = browser_page
    await page.set_viewport_size({"width": width, "height": 900})
    await page.emulate_media(color_scheme=theme)
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    await seed(portal)
    await otp_sign_in(page, portal, "owner@example.com")
    await page.get_by_role("navigation", name="Management").get_by_role(
        "link", name="Storage"
    ).click()
    await expect(page.get_by_role("heading", name="Storage", exact=True)).to_be_visible()
    await expect(
        page.get_by_role("navigation", name="Management").get_by_role("link", name="Storage")
    ).to_have_attribute("aria-current", "page")

    company = page.locator("section", has=page.get_by_role("heading", name="Company"))
    await expect(company).to_contain_text("3.5 MB + 2 unmeasured")
    failure = company.locator(".error-inline")
    await expect(failure).to_have_text("ClientError (SlowDown)")
    ratio = await failure.evaluate(CONTRAST)
    assert ratio >= 4.5, f"measurement-failure text contrast {ratio:.2f}:1 in {theme}"
    await expect(company.get_by_text("Unmeasured", exact=True)).to_be_visible()

    table = page.get_by_role("table")
    # The portal's tables stack at narrow widths and drop the header row, so count the body.
    await expect(table.locator("tbody tr")).to_have_count(2)
    await expect(table).to_contain_text("1 shared with another lead or event")
    await expect(table).to_contain_text("Unknown")  # the unmeasured event's bytes
    await expect(page.get_by_role("link", name="RSAC 2027")).to_be_visible()

    await page.screenshot(
        path=str(ARTIFACTS / f"storage-data-{width}-{theme}.png"), full_page=True
    )
    await assert_no_horizontal_overflow(page)


@pytest.mark.parametrize("width,theme", APPEARANCES)
async def test_the_storage_page_survives_200_percent_text(portal, browser_page, width, theme):
    page = browser_page
    await page.set_viewport_size({"width": width, "height": 900})
    await page.emulate_media(color_scheme=theme)
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    await seed(portal)
    await otp_sign_in(page, portal, "owner@example.com")
    await page.goto(portal + "/admin/storage")
    await page.evaluate("document.documentElement.style.fontSize = '200%'")
    await expect(page.get_by_role("heading", name="Storage", exact=True)).to_be_visible()
    await expect(page.get_by_role("table")).to_be_visible()
    await page.screenshot(
        path=str(ARTIFACTS / f"storage-zoom-{width}-{theme}.png"), full_page=True
    )
    await assert_no_horizontal_overflow(page)


async def test_storage_follows_team_in_the_focus_order_and_is_reachable_by_keyboard(
    portal, browser_page
):
    """The link must sit after Team in the focus order and open with the keyboard alone. PR 13
    removed Home and put Activity after Storage, so Storage is no longer the last stop."""
    page = browser_page
    await seed(portal)
    await otp_sign_in(page, portal, "owner@example.com")
    await page.goto(portal + "/admin/team")
    nav = page.get_by_role("navigation", name="Management")
    await page.keyboard.press("Tab")  # skip link
    await page.keyboard.press("Tab")  # brand
    for name in ("Events", "Company", "Team", "Storage"):
        await page.keyboard.press("Tab")
        await expect(nav.get_by_role("link", name=name)).to_be_focused()
    outline = await nav.get_by_role("link", name="Storage").evaluate(
        "element => { const s = getComputedStyle(element);"
        " return [s.outlineStyle, parseFloat(s.outlineWidth)]; }"
    )
    assert outline[0] != "none" and outline[1] >= 2, outline
    await page.keyboard.press("Enter")
    await expect(page.get_by_role("heading", name="Storage", exact=True)).to_be_visible()

    # The two stops PR 13 added after it, still in the masthead of the page Storage opened.
    for _ in range(7):
        await page.keyboard.press("Tab")
    await expect(nav.get_by_role("link", name="Activity")).to_be_focused()
    await page.keyboard.press("Tab")
    await expect(page.get_by_role("button", name="Sign out")).to_be_focused()
