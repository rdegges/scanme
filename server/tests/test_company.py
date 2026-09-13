"""Company settings (spec COMP-1/COMP-2, PR 3): environment fallback until the first save,
database values win afterwards, revision preconditions, and one resolver for every reader."""

import asyncio

from sqlalchemy import select

from app.config import settings
from app.core import company
from app.database import SessionLocal
from app.models import AdminActivity
from tests.helpers import auth, otp_login
from tests.test_web_auth import browser as browser  # noqa: PLC0414 — reused fixture


async def _owner(client):
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    return auth(tok)


async def test_fallback_is_the_environment_at_revision_zero(client, monkeypatch):
    monkeypatch.setattr(settings, "organization_name", "Env Co")
    monkeypatch.setattr(settings, "privacy_policy_url", "https://env.example.com/privacy")
    o = await _owner(client)
    r = await client.get("/v1/company", headers=o)
    assert r.status_code == 200, r.text
    assert r.json() == {
        "display_name": "Env Co",
        "privacy_policy_url": "https://env.example.com/privacy",
        "support_email": None,
        "default_timezone": "UTC",
        "default_leaderboard_enabled": True,
        "revision": 0,
        "updated_at": None,
    }
    # The public and authenticated projections read the same resolver.
    cfg = (await client.get("/v1/auth/config")).json()
    assert (cfg["org_name"], cfg["privacy_policy_url"]) == (
        "Env Co",
        "https://env.example.com/privacy",
    )
    assert (await client.get("/v1/me", headers=o)).json()["org_name"] == "Env Co"


async def test_first_save_stores_everything_and_database_values_win(client, monkeypatch):
    monkeypatch.setattr(settings, "organization_name", "Env Co")
    monkeypatch.setattr(settings, "privacy_policy_url", "https://env.example.com/privacy")
    o = await _owner(client)
    r = await client.patch(
        "/v1/company",
        json={
            "expected_revision": 0,
            "display_name": "  Acme Events  ",
            "support_email": "Help@Acme.com",
        },
        headers={**o, "X-Request-ID": "company-1"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["display_name"] == "Acme Events" and body["support_email"] == "help@acme.com"
    assert body["privacy_policy_url"] == "https://env.example.com/privacy"  # copied on first save
    assert body["revision"] == 1 and body["updated_at"] is not None
    # Now the environment changes underneath: the database keeps winning.
    monkeypatch.setattr(settings, "organization_name", "Renamed Env")
    monkeypatch.setattr(settings, "privacy_policy_url", "https://other.example.com")
    assert (await client.get("/v1/auth/config")).json()["org_name"] == "Acme Events"
    assert (await client.get("/v1/me", headers=o)).json()["org_name"] == "Acme Events"
    cfg = (await client.get("/v1/auth/config")).json()
    assert cfg["privacy_policy_url"] == "https://env.example.com/privacy"
    # Clearing an optional value stores null; it does not fall back to the environment.
    r = await client.patch(
        "/v1/company", json={"expected_revision": 1, "privacy_policy_url": None}, headers=o
    )
    assert r.status_code == 200, r.text
    assert r.json()["privacy_policy_url"] is None and r.json()["revision"] == 2
    assert (await client.get("/v1/auth/config")).json()["privacy_policy_url"] is None
    # Activity names the fields, never the values.
    async with SessionLocal() as db:
        rows = (
            (await db.execute(select(AdminActivity).order_by(AdminActivity.occurred_at)))
            .scalars()
            .all()
        )
    assert [r.action for r in rows] == ["company.updated", "company.updated"]
    assert rows[0].changed_fields == ["display_name", "support_email"]
    assert rows[0].target_type == "company" and rows[0].request_id == "company-1"
    assert rows[1].changed_fields == ["privacy_policy_url"]
    assert "acme" not in str(rows[0].__dict__).lower()


async def test_stale_revision_is_a_409_with_the_current_revision(client):
    o = await _owner(client)
    r = await client.patch(
        "/v1/company", json={"expected_revision": 0, "display_name": "A"}, headers=o
    )
    assert r.status_code == 200
    r = await client.patch(
        "/v1/company", json={"expected_revision": 0, "display_name": "B"}, headers=o
    )
    assert r.status_code == 409
    assert r.json() == {"detail": "company_changed", "current_revision": 1}
    assert (await client.get("/v1/company", headers=o)).json()["display_name"] == "A"
    # An unchanged resubmission with the right revision still bumps the revision (a save is a save).
    r = await client.patch(
        "/v1/company", json={"expected_revision": 1, "display_name": "A"}, headers=o
    )
    assert r.status_code == 200 and r.json()["revision"] == 2


async def test_two_first_saves_race_to_one_row(client):
    o = await _owner(client)
    a, b = await asyncio.gather(
        client.patch(
            "/v1/company", json={"expected_revision": 0, "display_name": "First"}, headers=o
        ),
        client.patch(
            "/v1/company", json={"expected_revision": 0, "display_name": "Second"}, headers=o
        ),
    )
    assert sorted([a.status_code, b.status_code]) == [200, 409]
    winner = a if a.status_code == 200 else b
    loser = b if winner is a else a
    assert loser.json()["current_revision"] == 1
    current = (await client.get("/v1/company", headers=o)).json()
    assert current["display_name"] == winner.json()["display_name"] and current["revision"] == 1


async def test_validation_and_permissions(client):
    o = await _owner(client)
    member = auth((await otp_login(client, "rep@example.com"))["access_token"])
    assert (await client.get("/v1/company", headers=member)).status_code == 200
    assert (
        await client.patch(
            "/v1/company", json={"expected_revision": 0, "display_name": "X"}, headers=member
        )
    ).status_code == 403
    assert (await client.get("/v1/company")).status_code == 401  # no bearer at all
    bad = [
        {"display_name": "   "},
        {"display_name": "x" * 201},
        {"display_name": None},
        {"privacy_policy_url": "http://insecure.example.com"},
        {"privacy_policy_url": "https://" + "a" * 2048},
        {"privacy_policy_url": "javascript:alert(1)"},
        {"support_email": "not-an-email"},
        {"default_timezone": "Mars/Olympus"},
        {"default_timezone": None},
        {"default_leaderboard_enabled": None},
        {},
    ]
    for body in bad:
        r = await client.patch("/v1/company", json={"expected_revision": 0, **body}, headers=o)
        assert r.status_code == 422, (body, r.text)
    # Nothing was saved by any rejected request.
    assert (await client.get("/v1/company", headers=o)).json()["revision"] == 0
    r = await client.patch(
        "/v1/company",
        json={
            "expected_revision": 0,
            "display_name": "Acme",
            "privacy_policy_url": "https://acme.example.com/privacy",
            "support_email": "help@acme.example.com",
            "default_timezone": "Europe/Berlin",
            "default_leaderboard_enabled": False,
        },
        headers=o,
    )
    assert r.status_code == 200, r.text
    assert r.json()["default_timezone"] == "Europe/Berlin"
    assert r.json()["default_leaderboard_enabled"] is False


async def test_portal_pages_show_the_saved_company_name(browser, client):
    o = await _owner(client)
    page = await browser.get("/admin/auth/sign-in")
    assert settings.organization_name in page.text
    r = await client.patch(
        "/v1/company", json={"expected_revision": 0, "display_name": "Saved Portal Co"}, headers=o
    )
    assert r.status_code == 200
    page = await browser.get("/admin/auth/sign-in")
    assert "Saved Portal Co" in page.text and settings.organization_name not in page.text


async def test_resolver_defaults_do_not_touch_events(client):
    """Company defaults feed the new-event form only; the API contract for events is unchanged."""
    o = await _owner(client)
    r = await client.patch(
        "/v1/company", json={"expected_revision": 0, "default_timezone": "Asia/Tokyo"}, headers=o
    )
    assert r.status_code == 200
    r = await client.post(
        "/v1/events",
        json={"name": "E", "timezone": "America/Denver", "starts_at": "2026-05-04T09:00:00-06:00"},
        headers=o,
    )
    assert r.status_code == 201 and r.json()["timezone"] == "America/Denver"
    async with SessionLocal() as db:
        assert (await company.effective(db)).default_timezone == "Asia/Tokyo"


async def test_stale_revision_on_an_unsaved_deployment_writes_nothing(client, monkeypatch):
    """A 409 must change nothing: in particular it must not create the singleton row, which
    would freeze the environment fallback while still reporting revision 0."""
    monkeypatch.setattr(settings, "organization_name", "Env Co")
    o = await _owner(client)
    r = await client.patch(
        "/v1/company", json={"expected_revision": 3, "display_name": "X"}, headers=o
    )
    assert r.status_code == 409 and r.json()["current_revision"] == 0
    async with SessionLocal() as db:
        from sqlalchemy import func

        from app.models import CompanySettings

        assert (
            await db.execute(select(func.count()).select_from(CompanySettings))
        ).scalar_one() == 0
    monkeypatch.setattr(settings, "organization_name", "Renamed Env")
    body = (await client.get("/v1/company", headers=o)).json()
    assert body == {**body, "display_name": "Renamed Env", "revision": 0, "updated_at": None}


async def test_control_characters_and_odd_addresses_are_refused(client):
    o = await _owner(client)
    bad = [
        {"display_name": "a\u0000b"},
        {"display_name": "\u200b"},
        {"display_name": "line one\nline two"},
        {"support_email": "a\u0000@example.com"},
        {"support_email": "<help@acme.com>"},
        {"support_email": "help@acme.com>"},
        {"privacy_policy_url": "https://a.example.com\nfoo"},
        {"privacy_policy_url": "https://a.example.com\tfoo"},
        {"privacy_policy_url": "https://exa mple.com"},
    ]
    for body in bad:
        r = await client.patch("/v1/company", json={"expected_revision": 0, **body}, headers=o)
        assert r.status_code == 422, (body, r.status_code, r.text)
    assert (await client.get("/v1/company", headers=o)).json()["revision"] == 0


async def test_route_less_portal_pages_show_the_saved_company(browser, client, monkeypatch):
    monkeypatch.setattr(settings, "organization_name", "Env Co")
    monkeypatch.setattr(settings, "privacy_policy_url", "https://env.example.com/privacy")
    o = await _owner(client)
    r = await client.patch(
        "/v1/company",
        json={"expected_revision": 0, "display_name": "Saved Co", "privacy_policy_url": None},
        headers=o,
    )
    assert r.status_code == 200
    for path, method in (("/admin/nope", "get"), ("/admin/auth/sign-in", "post")):
        page = await getattr(browser, method)(path)
        assert page.status_code in (404, 405, 403), (path, page.status_code)
        assert "Saved Co" in page.text and "Env Co" not in page.text
        assert "env.example.com" not in page.text  # the cleared link stays cleared
