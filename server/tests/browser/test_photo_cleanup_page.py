"""The Remove photos page with a real eligible set: the preview an admin reads before the
destructive action, the refusal when the typed name is wrong, and the operation history after
confirmation — at desktop and 375 px, in both appearances (spec STORE-2, scenario 20).

The maker's scenario in `test_sign_in.py` only reaches the empty "No eligible photos" state, so
the counts, the confirmation form, and the history table were never rendered in a browser.
"""

import uuid

import httpx
import pytest
from playwright.async_api import expect
from sqlalchemy import update

from app.core.email import get_email_provider
from app.database import SessionLocal
from app.models import CaptureImage, ExtractionJob, Lead
from tests.browser.test_sign_in import ARTIFACTS, assert_no_horizontal_overflow, otp_sign_in
from tests.browser.test_sign_in import browser_page as browser_page  # noqa: PLC0414
from tests.browser.test_sign_in import javascript_enabled as javascript_enabled  # noqa: PLC0414
from tests.browser.test_sign_in import portal as portal  # noqa: PLC0414

EVENT_NAME = "Past Expo 2026"


async def _seed(portal: str) -> None:
    """One archived event with two finished photo leads and one still in extraction."""
    async with httpx.AsyncClient(base_url=portal) as api:
        started = await api.post("/v1/auth/email/start", json={"email": "owner@example.com"})
        tokens = (
            await api.post(
                "/v1/auth/email/verify",
                json={
                    "auth_request_id": started.json()["auth_request_id"],
                    "code": get_email_provider().sent["owner@example.com"],
                },
            )
        ).json()
        headers = {"Authorization": f"Bearer {tokens['access_token']}"}
        event = (
            await api.post(
                "/v1/events",
                json={"name": EVENT_NAME, "timezone": "UTC", "starts_at": "2026-01-10"},
                headers=headers,
            )
        ).json()
        finished = []
        for index in range(3):
            key = (
                await api.post(
                    "/v1/uploads", json={"content_type": "image/jpeg"}, headers=headers
                )
            ).json()["object_key"]
            client_uuid = str(uuid.uuid4())
            lead = await api.post(
                f"/v1/events/{event['id']}/leads",
                json={
                    "client_uuid": client_uuid,
                    "captured_at": "2026-01-10T10:00:00Z",
                    "source_type": "photo",
                    "image_object_key": key,
                    "email": f"attendee{index}@example.com",
                    "last_name": "Attendee",
                    "company": "Example Industries",
                },
                headers={**headers, "Idempotency-Key": client_uuid},
            )
            assert lead.status_code == 201, lead.text
            if index < 2:  # the third keeps a queued extraction, so it is skipped
                finished.append((lead.json()["id"], key))
        archived = await api.patch(
            f"/v1/events/{event['id']}", json={"status": "archived"}, headers=headers
        )
        assert archived.status_code == 200, archived.text
    async with SessionLocal() as db:
        for lead_id, key in finished:
            await db.execute(
                update(Lead).where(Lead.id == uuid.UUID(lead_id)).values(needs_review=False)
            )
            await db.execute(
                update(ExtractionJob)
                .where(ExtractionJob.lead_id == uuid.UUID(lead_id))
                .values(state="done")
            )
            await db.execute(
                update(CaptureImage)
                .where(CaptureImage.object_key == key)
                .values(byte_size=3_500_000)
            )
        await db.commit()



@pytest.mark.parametrize(
    "width,theme", [(1280, "light"), (375, "light"), (1280, "dark"), (375, "dark")]
)
async def test_cleanup_preview_confirmation_and_history(portal, browser_page, width, theme):
    page = browser_page
    await page.set_viewport_size({"width": width, "height": 900})
    await page.emulate_media(color_scheme=theme)
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    await otp_sign_in(page, portal, "owner@example.com")
    await _seed(portal)

    # Reached the way an admin reaches it: from the Storage page.
    await page.goto(portal + "/admin/storage")
    await page.get_by_role("link", name="Remove photos…").click()
    await expect(page.get_by_role("heading", name="Remove photos", exact=True)).to_be_visible()
    await page.get_by_role("button", name="Preview removable photos").click()

    await expect(page.get_by_role("heading", name=f"Preview for {EVENT_NAME}")).to_be_visible()
    await expect(page.get_by_text("6.7 MB", exact=True)).to_be_visible()
    await expect(
        page.get_by_text("This permanently removes these server originals.")
    ).to_be_visible()
    await page.screenshot(
        path=str(ARTIFACTS / f"cleanup-preview-{width}-{theme}.png"), full_page=True
    )
    await assert_no_horizontal_overflow(page)

    # The typed name is reachable and usable from the keyboard, and a wrong one is refused.
    field = page.get_by_label("Type the event name to confirm")
    await field.focus()
    await expect(field).to_be_focused()
    await field.fill("past expo")
    await page.get_by_role("button", name="Remove photos").click()
    await expect(page.get_by_role("alert")).to_contain_text("Type the event's name exactly")
    await page.screenshot(
        path=str(ARTIFACTS / f"cleanup-refused-{width}-{theme}.png"), full_page=True
    )
    await assert_no_horizontal_overflow(page)

    # Preview again (the refusal page offers a fresh start) and confirm for real.
    await page.get_by_role("button", name="Preview removable photos").click()
    await page.get_by_label("Type the event name to confirm").fill(EVENT_NAME)
    await page.get_by_role("button", name="Remove photos").click()
    await expect(page.get_by_role("status")).to_contain_text("Removal is under way")
    await expect(page.get_by_role("table")).to_contain_text("2 eligible, 2 detached")
    await page.screenshot(
        path=str(ARTIFACTS / f"cleanup-status-{width}-{theme}.png"), full_page=True
    )
    await assert_no_horizontal_overflow(page)
    await assert_table_fits_its_card(page)
    assert not errors


async def assert_table_fits_its_card(page):
    """The operation history must stay inside the card that frames it. `.data-table` carries
    `min-width: 40rem` above 40 rem, and every other table page opens the 64 rem `wide` layout
    to hold it; this page uses the 38 rem default, so the rows run out past the card's edge.
    A document-level overflow check cannot see it because the surrounding column is centred."""
    table = await page.get_by_role("table").bounding_box()
    card = await page.locator("section[aria-labelledby='history-title']").bounding_box()
    assert table["x"] >= card["x"] - 1, (table, card)
    assert table["x"] + table["width"] <= card["x"] + card["width"] + 1, (table, card)
