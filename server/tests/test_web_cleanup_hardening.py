"""Transport-level contracts of the portal Remove photos page: the CSRF/Origin boundary, the
explicit action flag, role and account rechecks at the moment of confirmation, opaque operation
ids, escaping of an admin-supplied event name, and the private-page cache rule.

Spec STORE-2 ("recheck actor/role ... at confirmation"), section 4, acceptance scenarios 16
and 20. The maker's `test_web_cleanup.py` covers the flow; this file covers the ways in.
"""

import uuid

import pytest
from sqlalchemy import func, select, update

from app.database import SessionLocal
from app.models import CaptureImage, ExtractionJob, Lead, PhotoCleanup, User
from tests.helpers import auth, create_event, otp_login
from tests.test_web_auth import ORIGIN, csrf, web_login
from tests.test_web_auth import browser as browser  # noqa: PLC0414 — reused fixture

HOSTILE_NAME = '"><script>alert(1)</script>'


async def _post(browser, path, page, **data):
    return await browser.post(
        path, headers={"Origin": ORIGIN}, data={"csrf_token": csrf(page), **data}
    )


async def _setup(browser, client, name="RSAC 2026"):
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    o = auth(tok)
    ev = (await create_event(client, tok, name=name))["id"]
    assert (
        await client.patch(f"/v1/events/{ev}", json={"status": "archived"}, headers=o)
    ).status_code == 200
    await web_login(browser, "owner@example.com")
    return o, ev


async def _photo_lead(client, o, ev):
    key = (
        await client.post("/v1/uploads", json={"content_type": "image/jpeg"}, headers=o)
    ).json()["object_key"]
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
        },
        headers={**o, "Idempotency-Key": client_uuid},
    )
    assert r.status_code == 201, r.text
    lead = r.json()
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


async def _attached() -> list[tuple]:
    """Every photo reference and fence in the deployment: the thing a refusal must not move."""
    async with SessionLocal() as db:
        leads = (
            (await db.execute(select(Lead.id, Lead.image_object_key).order_by(Lead.id))).all()
        )
        images = (
            await db.execute(
                select(CaptureImage.object_key, CaptureImage.cleanup_id, CaptureImage.detached_at)
                .order_by(CaptureImage.object_key)
            )
        ).all()
        ops = (
            await db.execute(select(PhotoCleanup.id, PhotoCleanup.state).order_by(PhotoCleanup.id))
        ).all()
    return [leads, images, ops]


# --- the CSRF / Origin boundary ------------------------------------------------------------- #


@pytest.mark.parametrize("origin", [None, "null", "https://evil.example.com", ORIGIN + ".evil.com"])
async def test_the_preview_and_the_confirmation_require_the_exact_origin(browser, client, origin):
    o, ev = await _setup(browser, client)
    key, lead = await _photo_lead(client, o, ev)
    page = await browser.get(f"/admin/events/{ev}/cleanup")
    preview = await _post(browser, f"/admin/events/{ev}/cleanup", page)
    op_id = _op_id(preview.text)
    before = await _attached()
    headers = {"Origin": origin} if origin else {}
    token = csrf(page)
    for path, data in (
        (f"/admin/events/{ev}/cleanup", {"csrf_token": token}),
        (
            f"/admin/events/{ev}/cleanup/{op_id}",
            {"csrf_token": token, "confirm": "1", "event_name": "RSAC 2026"},
        ),
    ):
        r = await browser.post(path, headers=headers, data=data)
        assert r.status_code == 403, (path, r.status_code, r.text[:200])
    assert await _attached() == before


async def test_a_second_origin_header_cannot_ride_along(browser, client):
    """A splitting intermediary must not let a matching first header carry a hostile second."""
    o, ev = await _setup(browser, client)
    key, lead = await _photo_lead(client, o, ev)
    page = await browser.get(f"/admin/events/{ev}/cleanup")
    preview = await _post(browser, f"/admin/events/{ev}/cleanup", page)
    op_id = _op_id(preview.text)
    before = await _attached()
    r = await browser.post(
        f"/admin/events/{ev}/cleanup/{op_id}",
        headers=[("Origin", ORIGIN), ("Origin", "https://evil.example.com")],
        data={"csrf_token": csrf(page), "confirm": "1", "event_name": "RSAC 2026"},
    )
    assert r.status_code == 403
    assert await _attached() == before


@pytest.mark.parametrize("token", ["", "not-the-token", "x" * 200])
async def test_a_wrong_csrf_token_never_previews_or_confirms(browser, client, token):
    o, ev = await _setup(browser, client)
    key, lead = await _photo_lead(client, o, ev)
    page = await browser.get(f"/admin/events/{ev}/cleanup")
    preview = await _post(browser, f"/admin/events/{ev}/cleanup", page)
    op_id = _op_id(preview.text)
    before = await _attached()
    for path, data in (
        (f"/admin/events/{ev}/cleanup", {"csrf_token": token}),
        (
            f"/admin/events/{ev}/cleanup/{op_id}",
            {"csrf_token": token, "confirm": "1", "event_name": "RSAC 2026"},
        ),
    ):
        r = await browser.post(path, headers={"Origin": ORIGIN}, data=data)
        assert r.status_code == 403, (path, r.status_code)
    assert await _attached() == before


async def test_a_cross_site_fetch_marker_is_refused(browser, client):
    o, ev = await _setup(browser, client)
    key, lead = await _photo_lead(client, o, ev)
    page = await browser.get(f"/admin/events/{ev}/cleanup")
    before = await _attached()
    r = await browser.post(
        f"/admin/events/{ev}/cleanup",
        headers={"Origin": ORIGIN, "Sec-Fetch-Site": "cross-site"},
        data={"csrf_token": csrf(page)},
    )
    assert r.status_code == 403
    assert await _attached() == before


# --- the explicit action ------------------------------------------------------------------- #


@pytest.mark.parametrize("extra", [{}, {"confirm": "0"}, {"confirm": "true"}, {"confirm": "1 "}])
async def test_only_the_explicit_flag_removes_photos(browser, client, extra):
    """The typed name alone is not the action; `confirm=1` is. A form replayed without it, or
    with a near-miss value, must change nothing."""
    o, ev = await _setup(browser, client)
    key, lead = await _photo_lead(client, o, ev)
    page = await browser.get(f"/admin/events/{ev}/cleanup")
    preview = await _post(browser, f"/admin/events/{ev}/cleanup", page)
    op_id = _op_id(preview.text)
    before = await _attached()
    r = await _post(
        browser, f"/admin/events/{ev}/cleanup/{op_id}", preview, event_name="RSAC 2026", **extra
    )
    assert r.status_code == 422, (extra, r.status_code)
    assert await _attached() == before


async def test_a_get_never_previews_or_confirms(browser, client):
    """Spec section 4/PR 5 decisions: no GET performs a destructive step. A prefetch, a pasted
    link, or a crawler following the confirmation URL must record and change nothing."""
    o, ev = await _setup(browser, client)
    key, lead = await _photo_lead(client, o, ev)
    page = await browser.get(f"/admin/events/{ev}/cleanup")
    preview = await _post(browser, f"/admin/events/{ev}/cleanup", page)
    op_id = _op_id(preview.text)
    before = await _attached()
    for url in (
        f"/admin/events/{ev}/cleanup",
        f"/admin/events/{ev}/cleanup?confirm=1&event_name=RSAC+2026",
        f"/admin/events/{ev}/cleanup/{op_id}",
        f"/admin/events/{ev}/cleanup/{op_id}?confirm=1&event_name=RSAC+2026",
    ):
        r = await browser.get(url)
        assert r.status_code in (200, 404, 405), (url, r.status_code)
        if r.status_code == 200:
            assert "Removal is under way" not in r.text
    assert await _attached() == before
    async with SessionLocal() as db:
        assert (
            await db.execute(select(func.count()).select_from(PhotoCleanup))
        ).scalar_one() == 1  # only the one the POST created


# --- who may act, checked at the moment of the action --------------------------------------- #


@pytest.mark.parametrize("change", ["demoted", "deactivated"])
async def test_an_actor_who_lost_access_after_the_preview_cannot_confirm(browser, client, change):
    """Spec STORE-2: "At confirmation, recheck actor/role". A session opened as an owner must
    stop working the moment the account is demoted or deactivated, mid-operation included."""
    o, ev = await _setup(browser, client)
    key, lead = await _photo_lead(client, o, ev)
    page = await browser.get(f"/admin/events/{ev}/cleanup")
    preview = await _post(browser, f"/admin/events/{ev}/cleanup", page)
    op_id = _op_id(preview.text)
    before = await _attached()
    values = {"role": "member"} if change == "demoted" else {"disabled_at": func.now()}
    async with SessionLocal() as db:
        await db.execute(update(User).where(User.email == "owner@example.com").values(**values))
        await db.commit()
    r = await _post(
        browser,
        f"/admin/events/{ev}/cleanup/{op_id}",
        preview,
        confirm="1",
        event_name="RSAC 2026",
    )
    assert r.status_code in (401, 403), r.status_code
    assert await _attached() == before
    assert (await browser.get(f"/admin/events/{ev}/cleanup")).status_code in (401, 403)


# --- operation ids --------------------------------------------------------------------------- #


async def test_an_unknown_or_malformed_operation_id_is_refused_without_a_hint(browser, client):
    o, ev = await _setup(browser, client)
    key, lead = await _photo_lead(client, o, ev)
    page = await browser.get(f"/admin/events/{ev}/cleanup")
    before = await _attached()
    for op_id, expected in (
        (str(uuid.uuid4()), 404),
        ("not-a-uuid", 422),
        ("00000000-0000-0000-0000-000000000000", 404),
    ):
        r = await _post(
            browser,
            f"/admin/events/{ev}/cleanup/{op_id}",
            page,
            confirm="1",
            event_name="RSAC 2026",
        )
        assert r.status_code == expected, (op_id, r.status_code)
        assert "RSAC 2026" not in r.text or r.status_code == 404
    assert await _attached() == before


# --- escaping and the private-page rule ------------------------------------------------------ #


async def test_a_hostile_event_name_is_escaped_on_every_part_of_the_page(browser, client):
    """The event name is admin-supplied text shown in the breadcrumb, the heading, the preview
    title, and the confirmation hint — and it is the string the admin has to retype."""
    o, ev = await _setup(browser, client, name=HOSTILE_NAME)
    key, lead = await _photo_lead(client, o, ev)
    page = await browser.get(f"/admin/events/{ev}/cleanup")
    assert page.status_code == 200
    assert "<script>alert(1)</script>" not in page.text
    assert "&lt;script&gt;" in page.text
    preview = await _post(browser, f"/admin/events/{ev}/cleanup", page)
    assert preview.status_code == 200
    assert "<script>alert(1)</script>" not in preview.text
    assert "&#34;&gt;&lt;script&gt;" in preview.text  # safe inside the attribute context too
    op_id = _op_id(preview.text)
    # The typed name still has to match the real name exactly, escaping or not.
    r = await _post(
        browser,
        f"/admin/events/{ev}/cleanup/{op_id}",
        preview,
        confirm="1",
        event_name="&lt;script&gt;",
    )
    assert r.status_code == 422
    assert (await client.get(f"/v1/leads/{lead['id']}", headers=o)).json()["has_capture_image"]
    r = await _post(
        browser,
        f"/admin/events/{ev}/cleanup/{op_id}",
        preview,
        confirm="1",
        event_name=HOSTILE_NAME,
    )
    assert r.status_code == 303
    assert (
        await client.get(f"/v1/leads/{lead['id']}", headers=o)
    ).json()["has_capture_image"] is False


async def test_the_cleanup_page_is_never_stored_by_a_shared_browser(browser, client):
    """Private attendee-adjacent HTML: back/forward and proxies must not replay it."""
    o, ev = await _setup(browser, client)
    key, lead = await _photo_lead(client, o, ev)
    page = await browser.get(f"/admin/events/{ev}/cleanup")
    assert "no-store" in page.headers["cache-control"]
    preview = await _post(browser, f"/admin/events/{ev}/cleanup", page)
    assert "no-store" in preview.headers["cache-control"]
    assert preview.headers.get("referrer-policy") == page.headers.get("referrer-policy")


async def test_the_cleanup_page_of_an_unknown_event_is_a_plain_404(browser, client):
    o, ev = await _setup(browser, client)
    real = await browser.get(f"/admin/events/{ev}/cleanup")
    page = await browser.get(f"/admin/events/{uuid.uuid4()}/cleanup")
    assert page.status_code == 404
    r = await _post(browser, f"/admin/events/{uuid.uuid4()}/cleanup", real)
    assert r.status_code == 404
    async with SessionLocal() as db:
        assert (await db.execute(select(func.count()).select_from(PhotoCleanup))).scalar_one() == 0
