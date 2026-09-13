"""The portal Remove photos page (spec STORE-2, PR 12): preview, typed-name confirmation,
changed-set refusals, status, and access."""

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update

from app.database import SessionLocal
from app.models import CaptureImage, ExtractionJob, Lead, PhotoCleanup
from tests.helpers import auth, create_event, otp_login
from tests.test_web_auth import ORIGIN, csrf, web_login
from tests.test_web_auth import browser as browser  # noqa: PLC0414 — reused fixture


async def _post(browser, path, page, **data):
    return await browser.post(
        path, headers={"Origin": ORIGIN}, data={"csrf_token": csrf(page), **data}
    )


async def _setup(browser, client, archived=True):
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    o = auth(tok)
    ev = (await create_event(client, tok))["id"]
    if archived:
        assert (
            await client.patch(f"/v1/events/{ev}", json={"status": "archived"}, headers=o)
        ).status_code == 200
    await web_login(browser, "owner@example.com")
    return o, ev


async def _photo_lead(client, o, ev, finished=True):
    r = await client.post("/v1/uploads", json={"content_type": "image/jpeg"}, headers=o)
    key = r.json()["object_key"]
    client_uuid = str(uuid.uuid4())
    r = await client.post(
        f"/v1/events/{ev}/leads",
        json={
            "client_uuid": client_uuid,
            "captured_at": "2026-05-04T10:00:00-07:00",
            "source_type": "photo",
            "image_object_key": key,
            "email": f"{uuid.uuid4().hex[:8]}@x.com",
            "last_name": "L",
            "company": "C",
        },
        headers={**o, "Idempotency-Key": client_uuid},
    )
    assert r.status_code == 201, r.text
    lead = r.json()
    if finished:
        async with SessionLocal() as db:
            await db.execute(
                update(Lead).where(Lead.id == uuid.UUID(lead["id"])).values(needs_review=False)
            )
            await db.execute(
                update(ExtractionJob)
                .where(ExtractionJob.lead_id == uuid.UUID(lead["id"]))
                .values(state="done")
            )
            await db.commit()
    return key, lead


def _op_id(text: str) -> str:
    return text.split("/cleanup/")[1].split('"')[0]


async def test_preview_confirm_and_status(browser, client):
    o, ev = await _setup(browser, client)
    key, lead = await _photo_lead(client, o, ev)
    await _photo_lead(client, o, ev, finished=False)  # extraction queued: skipped
    async with SessionLocal() as db:
        await db.execute(
            update(CaptureImage).where(CaptureImage.object_key == key).values(byte_size=2048)
        )
        await db.commit()
    page = await browser.get(f"/admin/events/{ev}/cleanup")
    assert page.status_code == 200 and "Preview removable photos" in page.text
    assert "No cleanup has been previewed" in page.text
    preview = await _post(browser, f"/admin/events/{ev}/cleanup", page)
    assert preview.status_code == 200, preview.text
    assert "<dt>Photos to remove</dt><dd>1</dd>" in preview.text
    assert "2.0 KB" in preview.text
    assert "Skipped: extraction not finished (may run again)</dt><dd>1" in preview.text
    assert "This permanently removes these server originals." in preview.text
    assert "Copies on phones and in backups may remain." in preview.text
    assert key not in preview.text  # no object keys on the page
    op_id = _op_id(preview.text)
    # Nothing removed by the preview itself.
    assert (await client.get(f"/v1/leads/{lead['id']}", headers=o)).json()["has_capture_image"]
    # The wrong name is refused; the right one confirms.
    r = await _post(
        browser, f"/admin/events/{ev}/cleanup/{op_id}", preview, confirm="1", event_name="nope"
    )
    assert r.status_code == 422 and "Type the event" in r.text
    assert (await client.get(f"/v1/leads/{lead['id']}", headers=o)).json()["has_capture_image"]
    r = await _post(
        browser,
        f"/admin/events/{ev}/cleanup/{op_id}",
        preview,
        confirm="1",
        event_name="RSAC 2026",
    )
    assert r.status_code == 303 and r.headers["location"].endswith(f"?confirmed={op_id}")
    status = await browser.get(r.headers["location"])
    assert "Removal is under way" in status.text and "Pending" in status.text
    assert "1 eligible, 1 detached" in status.text and "0 deleted, 1 pending" in status.text
    after = (await client.get(f"/v1/leads/{lead['id']}", headers=o)).json()
    assert after["has_capture_image"] is False and after["email"] == lead["email"]
    # Confirming again from a stale tab is a no-op that lands on the status page.
    r = await _post(
        browser,
        f"/admin/events/{ev}/cleanup/{op_id}",
        preview,
        confirm="1",
        event_name="RSAC 2026",
    )
    assert r.status_code == 303
    async with SessionLocal() as db:
        ops = (await db.execute(select(PhotoCleanup))).scalars().all()
    assert len(ops) == 1 and ops[0].state == "pending"


async def test_changed_set_expired_preview_and_restored_event_are_refused(browser, client):
    o, ev = await _setup(browser, client)
    key, lead = await _photo_lead(client, o, ev)
    page = await browser.get(f"/admin/events/{ev}/cleanup")
    preview = await _post(browser, f"/admin/events/{ev}/cleanup", page)
    op_id = _op_id(preview.text)
    # The lead gets flagged again before confirmation.
    async with SessionLocal() as db:
        await db.execute(
            update(Lead).where(Lead.id == uuid.UUID(lead["id"])).values(needs_review=True)
        )
        await db.commit()
    r = await _post(
        browser, f"/admin/events/{ev}/cleanup/{op_id}", preview, confirm="1", event_name="RSAC 2026"
    )
    assert r.status_code == 409 and "changed since the preview" in r.text
    assert (await client.get(f"/v1/leads/{lead['id']}", headers=o)).json()["has_capture_image"]
    async with SessionLocal() as db:
        await db.execute(
            update(Lead).where(Lead.id == uuid.UUID(lead["id"])).values(needs_review=False)
        )
        await db.commit()
    # Expired.
    preview = await _post(browser, f"/admin/events/{ev}/cleanup", page)
    op_id = _op_id(preview.text)
    async with SessionLocal() as db:
        await db.execute(
            update(PhotoCleanup)
            .where(PhotoCleanup.id == uuid.UUID(op_id))
            .values(expires_at=datetime.now(UTC) - timedelta(seconds=1))
        )
        await db.commit()
    r = await _post(
        browser, f"/admin/events/{ev}/cleanup/{op_id}", preview, confirm="1", event_name="RSAC 2026"
    )
    assert r.status_code == 409 and "expired" in r.text and "Expired" in r.text
    # Restored since the preview.
    preview = await _post(browser, f"/admin/events/{ev}/cleanup", page)
    op_id = _op_id(preview.text)
    assert (
        await client.patch(f"/v1/events/{ev}", json={"status": "active"}, headers=o)
    ).status_code == 200
    r = await _post(
        browser, f"/admin/events/{ev}/cleanup/{op_id}", preview, confirm="1", event_name="RSAC 2026"
    )
    assert r.status_code == 409
    assert (await client.get(f"/v1/leads/{lead['id']}", headers=o)).json()["has_capture_image"]
    # A preview on an active event is refused; the page says how to archive.
    r = await _post(browser, f"/admin/events/{ev}/cleanup", page)
    assert r.status_code == 422 and "Only an archived event" in r.text
    listed = await browser.get(f"/admin/events/{ev}/cleanup")
    assert "Archive the event from its" in listed.text
    # A GET can never confirm or preview.
    assert (await browser.get(f"/admin/events/{ev}/cleanup/{op_id}")).status_code in (404, 405)


async def test_no_eligible_photos_performs_nothing(browser, client):
    o, ev = await _setup(browser, client)
    await _photo_lead(client, o, ev, finished=False)
    page = await browser.get(f"/admin/events/{ev}/cleanup")
    preview = await _post(browser, f"/admin/events/{ev}/cleanup", page)
    assert preview.status_code == 200 and "No eligible photos" in preview.text
    assert "Remove photos</button>" not in preview.text
    async with SessionLocal() as db:
        assert (await db.execute(select(PhotoCleanup))).first() is None


async def test_cleanup_pages_need_a_management_session_and_an_owned_operation(browser, client):
    o, ev = await _setup(browser, client)
    key, lead = await _photo_lead(client, o, ev)
    page = await browser.get(f"/admin/events/{ev}/cleanup")
    preview = await _post(browser, f"/admin/events/{ev}/cleanup", page)
    op_id = _op_id(preview.text)
    # The operation belongs to its event: another event's URL cannot confirm it.
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    other = (await create_event(client, tok, name="Other"))["id"]
    r = await _post(
        browser, f"/admin/events/{other}/cleanup/{op_id}", preview, confirm="1", event_name="Other"
    )
    assert r.status_code == 404
    token = csrf(page)
    await browser.post("/admin/auth/logout", headers={"Origin": ORIGIN}, data={"csrf_token": token})
    r = await browser.get(f"/admin/events/{ev}/cleanup")
    assert r.status_code == 303 and r.headers["location"] == "/admin/auth/sign-in"
    r = await browser.post(
        f"/admin/events/{ev}/cleanup/{op_id}",
        headers={"Origin": ORIGIN},
        data={"csrf_token": token, "confirm": "1", "event_name": "RSAC 2026"},
    )
    assert r.status_code in (401, 403)
    assert (await client.get(f"/v1/leads/{lead['id']}", headers=o)).json()["has_capture_image"]
    await otp_login(client, "member@example.com")
    assert (await web_login(browser, "member@example.com")).status_code == 403
    # The Storage page links archived events to the cleanup page.
    await web_login(browser, "owner@example.com")
    storage = await browser.get("/admin/storage")
    assert f'href="/admin/events/{ev}/cleanup"' in storage.text
