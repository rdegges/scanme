"""What the Storage page must never do (spec STORE-1, PR 11).

`test_web_storage.py` covers the happy read, the empty state, and the signed-out redirect.
This file covers the boundaries an administrator's browser can reach around it: a role taken
away while the page is open, attendee-free but attacker-supplied event names, every storage
secret and object key the module has access to, the navigation contract the keyboard order
depends on, and the page's own claims about the worker's cadence.
"""

import html
import uuid
from datetime import UTC, datetime

from sqlalchemy import update

from app.config import settings
from app.core import security, storage_usage
from app.database import SessionLocal
from app.models import CaptureImage, Event, User
from app.web.views import ASSET_ROOT
from tests.helpers import auth, create_event, otp_login
from tests.test_web_auth import browser as browser  # noqa: PLC0414 — reused fixture
from tests.test_web_auth import web_login

# The tabs in document order, and the page each one marks as current. `/admin/` renders the
# events list in place (PR 13), so it is a visited page whose current tab is Events.
NAV = (
    "/admin/events",
    "/admin/company",
    "/admin/team",
    "/admin/storage",
    "/admin/activity",
)
CURRENT = {
    "/admin/": "/admin/events",
    "/admin/events": "/admin/events",
    "/admin/company": "/admin/company",
    "/admin/team": "/admin/team",
    "/admin/storage": "/admin/storage",
    "/admin/activity": "/admin/activity",
}


async def _photo_lead(client, headers, event, *, key=None, **fields) -> str:
    if key is None:
        r = await client.post("/v1/uploads", json={"content_type": "image/jpeg"}, headers=headers)
        assert r.status_code == 200, r.text
        key = r.json()["object_key"]
    client_uuid = str(uuid.uuid4())
    r = await client.post(
        f"/v1/events/{event}/leads",
        json={
            "client_uuid": client_uuid,
            "captured_at": "2026-05-04T10:00:00-07:00",
            "source_type": "photo",
            "image_object_key": key,
            **fields,
        },
        headers={**headers, "Idempotency-Key": client_uuid},
    )
    assert r.status_code in {200, 201}, r.text
    return key


async def _owner(client):
    token = (await otp_login(client, "owner@example.com"))["access_token"]
    return auth(token), token


# --- access -------------------------------------------------------------------------------- #


async def test_a_role_taken_away_closes_the_storage_page(browser, client):
    """The nav link stays in a loaded page; the next read must still be refused."""
    await otp_login(client, "owner@example.com")
    await web_login(browser, "owner@example.com")
    assert (await browser.get("/admin/storage")).status_code == 200
    async with SessionLocal.begin() as db:
        await db.execute(update(User).values(role="member"))
    denied = await browser.get("/admin/storage")
    assert denied.status_code == 403
    assert "Access denied" in denied.text
    assert "Attached photos" not in denied.text


async def test_a_disabled_account_cannot_read_storage(browser, client):
    await otp_login(client, "owner@example.com")
    await web_login(browser, "owner@example.com")
    async with SessionLocal.begin() as db:
        await db.execute(update(User).values(disabled_at=security.now()))
    assert (await browser.get("/admin/storage")).status_code == 403


async def test_the_storage_page_is_never_cached(browser, client):
    await otp_login(client, "owner@example.com")
    await web_login(browser, "owner@example.com")
    page = await browser.get("/admin/storage")
    assert page.status_code == 200
    assert "no-store" in page.headers["cache-control"]


async def test_storage_is_unreachable_while_the_portal_flag_is_off(client):
    """Every other deployment-flag check applies to the new route too."""
    native = await otp_login(client, "owner@example.com")
    response = await client.get("/admin/storage", headers=auth(native["access_token"]))
    assert response.status_code == 404
    assert response.headers["cache-control"] == "no-store"


# --- nothing that identifies an object, a bucket, or a credential -------------------------- #


async def test_no_object_key_bucket_endpoint_or_credential_reaches_the_page(browser, client):
    headers, token = await _owner(client)
    event = (await create_event(client, token))["id"]
    keys = [
        await _photo_lead(client, headers, event, email="a@x.com"),
        await _photo_lead(client, headers, event, email="b@x.com"),
    ]
    async with SessionLocal.begin() as db:
        await db.execute(
            update(CaptureImage).values(
                byte_size=1024, size_checked_at=datetime(2026, 9, 12, 8, 0, tzinfo=UTC)
            )
        )
    await web_login(browser, "owner@example.com")
    body = (await browser.get("/admin/storage")).text
    for key in keys:
        assert key not in body
        assert key.split("/")[-1] not in body  # not even the bare object name
    secrets = [
        settings.s3_bucket,
        settings.s3_access_key_id,
        settings.s3_secret_access_key,
        settings.s3_region,
        settings.jwt_secret,
    ]
    for value in secrets:
        assert value and value not in body, value
    for endpoint in (settings.s3_endpoint_url, settings.s3_public_endpoint_url):
        if endpoint:
            assert endpoint not in body
    # And nothing that names the provider or the transport for it.
    for word in ("amazonaws", "minio", "Bucket=", "presigned", "X-Amz"):
        assert word not in body, word


async def test_a_sanitized_provider_failure_shows_the_reason_and_not_the_message(browser, client):
    headers, token = await _owner(client)
    event = (await create_event(client, token))["id"]
    key = await _photo_lead(client, headers, event, email="a@x.com")
    async with SessionLocal.begin() as db:
        await db.execute(
            update(CaptureImage)
            .where(CaptureImage.object_key == key)
            .values(
                last_error=storage_usage.sanitize_error(
                    _client_error("AccessDenied", "https://minio:9000 with key AKIAEXAMPLE")
                ),
                error_at=datetime(2026, 9, 12, 8, 0, tzinfo=UTC),
            )
        )
    await web_login(browser, "owner@example.com")
    body = (await browser.get("/admin/storage")).text
    assert "ClientError (AccessDenied)" in body
    assert "AKIAEXAMPLE" not in body and "minio" not in body
    assert "may be stale" in body


def _client_error(code, message):
    from botocore.exceptions import ClientError

    return ClientError({"Error": {"Code": code, "Message": message}}, "HeadObject")


# --- hostile text -------------------------------------------------------------------------- #


async def test_event_names_are_escaped_on_the_storage_page(browser, client):
    hostile = "<script>alert('x')</script> Tom & \"Jerry\""
    headers, token = await _owner(client)
    event = (await create_event(client, token, name=hostile))["id"]
    await _photo_lead(client, headers, event, email="a@x.com")
    await web_login(browser, "owner@example.com")
    page = await browser.get("/admin/storage")
    assert page.status_code == 200
    body = page.text
    assert "<script>alert" not in body
    assert html.escape(hostile, quote=False).replace("'", "&#39;") in body or (
        "&lt;script&gt;" in body and "Tom &amp; " in body
    )
    # The link target is the event id, never an interpolated name.
    assert f'href="/admin/events/{event}"' in body


async def test_a_unicode_event_name_and_status_render_without_mangling(browser, client):
    name = "Café Ωmega 会議 🎟"
    headers, token = await _owner(client)
    event = (await create_event(client, token, name=name))["id"]
    await _photo_lead(client, headers, event, email="a@x.com")
    await web_login(browser, "owner@example.com")
    page = await browser.get("/admin/storage")
    assert name in page.text
    assert "charset=utf-8" in page.headers["content-type"].lower()


# --- the numbers the page prints ----------------------------------------------------------- #


async def test_the_per_event_row_shows_counts_bytes_shared_and_missing(browser, client):
    headers, token = await _owner(client)
    event = (await create_event(client, token))["id"]
    measured = await _photo_lead(client, headers, event, email="a@x.com")
    await _photo_lead(client, headers, event, email="b@x.com")  # unmeasured
    shared = await _photo_lead(client, headers, event, email="dup@x.com")
    await _photo_lead(client, headers, event, key=shared, email="dup@x.com")
    async with SessionLocal.begin() as db:
        await db.execute(
            update(CaptureImage)
            .where(CaptureImage.object_key.in_([measured, shared]))
            .values(byte_size=2 * 1024 * 1024, size_checked_at=datetime(2026, 9, 12, tzinfo=UTC))
        )
        await db.execute(
            update(CaptureImage)
            .where(CaptureImage.object_key == measured)
            .values(last_error=storage_usage.NOT_FOUND, byte_size=0)
        )
    await web_login(browser, "owner@example.com")
    body = (await browser.get("/admin/storage")).text
    row = body.split('data-label="Event"')[1].split("</tr>")[0]
    assert ">3<" in row.split('data-label="On primary leads"')[1][:40], row
    assert "2.0 MB + 1 unmeasured" in row
    assert "1 shared with another lead or event" in row
    assert "1 missing from storage" in row
    assert "Unknown" not in row.split('data-label="On primary leads"')[1].split("</td>")[0]


async def test_an_event_with_no_photos_shows_dashes_not_zero_bytes(browser, client):
    headers, token = await _owner(client)
    await create_event(client, token, name="Empty Expo")
    await web_login(browser, "owner@example.com")
    body = (await browser.get("/admin/storage")).text
    row = body.split("Empty Expo")[1].split("</tr>")[0]
    assert "0 B" not in row and "Unknown" not in row
    assert row.count("—") >= 4  # three byte columns and the notes cell


async def test_every_event_appears_in_the_table_newest_first(browser, client):
    headers, token = await _owner(client)
    names = ["Alpha Expo", "Beta Expo", "Gamma Expo"]
    ids = [(await create_event(client, token, name=n))["id"] for n in names]
    async with SessionLocal.begin() as db:
        for offset, event_id in enumerate(ids):
            await db.execute(
                update(Event)
                .where(Event.id == uuid.UUID(event_id))
                .values(starts_at=datetime(2026, 1, 1 + offset, tzinfo=UTC))
            )
    await web_login(browser, "owner@example.com")
    body = (await browser.get("/admin/storage")).text
    positions = [body.index(name) for name in names]
    assert positions == sorted(positions, reverse=True), "newest event first"


# --- the page's claims about the worker ---------------------------------------------------- #


def test_the_page_copy_matches_the_configured_batch_size():
    """The template hard-codes the cadence sentence; if the constant moves, the page lies."""
    template = (ASSET_ROOT / "templates" / "admin" / "storage.html").read_text()
    assert "measures {{ batch }} every 10 minutes" in template  # rendered from the setting


# --- navigation ---------------------------------------------------------------------------- #


async def test_storage_joins_the_navigation_last_and_marks_only_its_own_page(browser, client):
    await otp_login(client, "owner@example.com")
    await web_login(browser, "owner@example.com")
    for path, expected in CURRENT.items():
        page = await browser.get(path)
        assert page.status_code == 200, path
        nav = page.text.split('<nav class="portal-nav"')[1].split("</nav>")[0]
        order = [nav.index(f'href="{href}"') for href in NAV]
        assert order == sorted(order), f"navigation order changed on {path}"
        current = nav.split('aria-current="page"')[0].rsplit('href="', 1)[1].split('"')[0]
        assert current == expected, f"{path} marked {current} as current"
        assert nav.count('aria-current="page"') == 1


async def test_the_signed_out_pages_carry_no_storage_link(browser):
    for path in ("/admin/auth/sign-in", "/admin/"):
        page = await browser.get(path, follow_redirects=True)
        assert "/admin/storage" not in page.text, path
        assert "portal-nav" not in page.text, path
