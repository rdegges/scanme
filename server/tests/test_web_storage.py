"""The portal Storage page (spec STORE-1, PR 11): honest numbers, no keys or credentials, and
admin-only access."""

import uuid
from datetime import UTC, datetime

from sqlalchemy import update

from app.database import SessionLocal
from app.models import CaptureImage
from tests.helpers import auth, create_event, otp_login
from tests.test_web_auth import browser as browser  # noqa: PLC0414 — reused fixture
from tests.test_web_auth import web_login


async def _photo_lead(client, o, ev, **fields):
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
            **fields,
        },
        headers={**o, "Idempotency-Key": client_uuid},
    )
    assert r.status_code == 201, r.text
    return key


async def test_storage_page_reports_counts_bytes_unknowns_and_failures(browser, client):
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    o = auth(tok)
    ev = (await create_event(client, tok))["id"]
    measured = await _photo_lead(client, o, ev, email="a@x.com")
    await _photo_lead(client, o, ev, email="b@x.com")  # never measured
    failed = await _photo_lead(client, o, ev, email="c@x.com")
    stamp = datetime(2026, 9, 12, 8, 0, tzinfo=UTC)
    async with SessionLocal() as db:
        await db.execute(
            update(CaptureImage)
            .where(CaptureImage.object_key == measured)
            .values(byte_size=3 * 1024 * 1024, size_checked_at=stamp)
        )
        await db.execute(
            update(CaptureImage)
            .where(CaptureImage.object_key == failed)
            .values(last_error="ClientError (503)", error_at=stamp)
        )
        await db.commit()
    await web_login(browser, "owner@example.com")
    page = await browser.get("/admin/storage")
    assert page.status_code == 200, page.text
    body = page.text
    assert "<dt>Photos in use</dt><dd>3</dd>" in body
    assert "3.0 MB" in body and "+ 2 unmeasured" in body  # known bytes are never the total
    assert "Unmeasured</dt><dd>2" in body
    assert "ClientError (503)" in body and "may be stale" in body
    assert "Sep 12, 2026, 8:00 AM UTC" in body  # last measurement time
    assert "RSAC 2026" in body and 'aria-current="page"' in body.split("/admin/storage")[1][:40]
    # Nothing that identifies objects or the provider leaks onto the page.
    assert measured not in body and failed not in body
    assert "minioadmin" not in body and "amazonaws" not in body and "scanme-uploads" not in body


async def test_storage_page_with_nothing_measured_says_unknown_never_zero(browser, client):
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    o = auth(tok)
    ev = (await create_event(client, tok))["id"]
    await _photo_lead(client, o, ev, email="a@x.com")
    await web_login(browser, "owner@example.com")
    page = await browser.get("/admin/storage")
    assert "<dt>Measured size</dt><dd>Unknown</dd>" in page.text
    assert "<dt>Last successful measurement</dt><dd>Never</dd>" in page.text
    assert "0 B" not in page.text.split("Company")[1].split("By event")[0]


async def test_storage_page_needs_a_management_session(browser, client):
    r = await browser.get("/admin/storage")
    assert r.status_code == 303 and r.headers["location"] == "/admin/auth/sign-in"
    await otp_login(client, "owner@example.com")  # first user becomes owner
    await otp_login(client, "member@example.com")
    assert (await web_login(browser, "member@example.com")).status_code == 403
    assert (await browser.get("/admin/storage")).status_code == 303
    await web_login(browser, "owner@example.com")
    page = await browser.get("/admin/storage")
    assert page.status_code == 200 and "No events yet" in page.text
    assert "<dt>Photos in use</dt><dd>0</dd>" in page.text
