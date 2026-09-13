"""Company settings under pressure (spec COMP-1/COMP-2, PR 3).

`test_company.py` covers the happy paths. This file covers what happens when a save is
rejected, when many admins save at once, when the input is hostile, when the reader is not
the writer's session, and what the schema itself guarantees after a downgrade/upgrade.
"""

import asyncio
import importlib
import os
import uuid

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app.config import settings
from app.core import company
from app.database import SessionLocal
from app.models import CompanySettings
from tests.helpers import auth, otp_login
from tests.test_web_auth import browser as browser  # noqa: PLC0414 — reused fixture
from tests.test_web_auth import start_email, web_login

ENV_NAME = "Environment Co"
ENV_PRIVACY = "https://env.example.com/privacy"


@pytest.fixture
def env(monkeypatch):
    """Pin the environment fallback so 'the environment still wins' is an assertion about
    values, not about whatever ORGANIZATION_NAME happens to be in the test image."""
    monkeypatch.setattr(settings, "organization_name", ENV_NAME)
    monkeypatch.setattr(settings, "privacy_policy_url", ENV_PRIVACY)
    return monkeypatch


async def _owner(client) -> dict:
    return auth((await otp_login(client, "owner@example.com"))["access_token"])


async def _save(client, headers, _expected: int, **fields):
    """`_expected` is positional-ish on purpose: a field named `revision` is one of the
    unknown-field cases below and must be able to ride in `fields`."""
    return await client.patch(
        "/v1/company", json={"expected_revision": _expected, **fields}, headers=headers
    )


async def _rows() -> list[CompanySettings]:
    async with SessionLocal() as db:
        return (await db.execute(select(CompanySettings))).scalars().all()


# --- rejected saves must not change anything ----------------------------------------- #


async def test_a_validation_failure_on_the_first_save_leaves_the_environment_in_charge(
    client, env
):
    """The control for the test below: a 422 writes no row, so a later environment change
    still reaches every reader and the revision stays 0."""
    o = await _owner(client)
    assert (await _save(client, o, 0, default_timezone="Mars/Olympus")).status_code == 422
    assert await _rows() == []

    env.setattr(settings, "organization_name", "Renamed After Reject")
    body = (await client.get("/v1/company", headers=o)).json()
    assert body["revision"] == 0 and body["updated_at"] is None
    assert body["display_name"] == "Renamed After Reject"
    assert (await client.get("/v1/auth/config")).json()["org_name"] == "Renamed After Reject"


async def test_a_stale_first_save_must_not_freeze_the_environment_fallback(client, env):
    """DEFECT: `update()` inserts the singleton row before it checks `expected_revision`, and
    the 409 is returned (not raised), so `get_db` commits that insert. A rejected request that
    reports `current_revision: 0` has silently pinned the deployment to the environment values
    it read at that moment.

    Two invariants the implementation states about itself are broken:
      * `fallback()` defines revision 0 as `updated_at = None`; after this 409 the API answers
        revision 0 with a real timestamp.
      * COMP-2: "Until a row exists, resolve the effective values from existing environment
        settings" — the row now exists, so later environment edits never reach anyone.
    """
    o = await _owner(client)
    r = await _save(client, o, 1, display_name="Never Saved")  # stale: nothing is saved yet
    assert r.status_code == 409
    assert r.json() == {"detail": "company_changed", "current_revision": 0}

    env.setattr(settings, "organization_name", "Renamed After Conflict")
    body = (await client.get("/v1/company", headers=o)).json()
    assert body["revision"] == 0
    assert body["updated_at"] is None, "revision 0 must mean 'nothing saved', per fallback()"
    assert body["display_name"] == "Renamed After Conflict", (
        "a request that changed nothing must leave the environment fallback in charge"
    )
    assert await _rows() == [], "a rejected save must not materialize the singleton row"


async def test_a_stale_later_save_changes_nothing(client, env):
    """The same conflict once a row exists: the second writer must not move any value."""
    o = await _owner(client)
    first = await _save(client, o, 0, display_name="First", support_email="a@b.co")
    assert first.status_code == 200, first.text
    r = await _save(client, o, 0, display_name="Second", support_email="c@d.co")
    assert r.status_code == 409 and r.json()["current_revision"] == 1
    body = (await client.get("/v1/company", headers=o)).json()
    assert (body["display_name"], body["support_email"], body["revision"]) == (
        "First",
        "a@b.co",
        1,
    )


async def test_client_input_never_becomes_a_server_error(client):
    """DEFECT: a NUL byte in `display_name` passes `validate()` (it is a 1-200 character
    string) and blows up in Postgres, so the request ends as an unhandled 500 instead of a
    rejection. Whatever status the maker chooses, user input must not reach a 5xx."""
    o = await _owner(client)
    r = await _save(client, o, 0, display_name="Acme\x00Corp")
    assert r.status_code < 500, r.text
    assert await _rows() == []


# --- concurrency ---------------------------------------------------------------------- #


async def test_eight_saves_at_one_revision_leave_exactly_one_winner(client):
    """The row lock is the whole concurrency story: at any revision exactly one save applies,
    every other save is told the revision it actually needs, and nothing deadlocks."""
    o = await _owner(client)
    assert (await _save(client, o, 0, display_name="Base")).status_code == 200

    responses = await asyncio.wait_for(
        asyncio.gather(*[_save(client, o, 1, display_name=f"Writer {i}") for i in range(8)]),
        timeout=30,
    )
    codes = sorted(r.status_code for r in responses)
    assert codes == [200] + [409] * 7, [r.text for r in responses]

    winner = next(r for r in responses if r.status_code == 200)
    assert winner.json()["revision"] == 2
    # Every loser is told the revision that now exists, so a retry can succeed on the first go.
    assert {r.json()["current_revision"] for r in responses if r.status_code == 409} == {2}

    current = (await client.get("/v1/company", headers=o)).json()
    assert current["display_name"] == winner.json()["display_name"]
    assert current["revision"] == 2  # one revision per applied save, never one per request
    assert len(await _rows()) == 1


async def test_a_deactivated_admin_cannot_save(client):
    """Authority comes from the database on every request, not from the token."""
    o = await _owner(client)
    admin = auth((await otp_login(client, "admin@example.com"))["access_token"])
    admin_id = (await client.get("/v1/me", headers=admin)).json()["id"]
    assert (
        await client.patch(f"/v1/users/{admin_id}", json={"role": "admin"}, headers=o)
    ).status_code == 200
    assert (await _save(client, admin, 0, display_name="By Admin")).status_code == 200

    assert (
        await client.patch(f"/v1/users/{admin_id}", json={"disabled": True}, headers=o)
    ).status_code == 200
    r = await _save(client, admin, 1, display_name="After Offboarding")
    assert r.status_code == 401 and r.json()["detail"] == "account_disabled"
    assert (await client.get("/v1/company", headers=o)).json()["display_name"] == "By Admin"


# --- input handling ------------------------------------------------------------------- #


async def test_unknown_fields_are_rejected_not_dropped(client):
    """`CompanyPatch` forbids extra keys: a misspelled field, or a whole `CompanyOut` PATCHed
    back with its read-only `revision`/`updated_at`, is a 422 rather than a silent partial save."""
    o = await _owner(client)
    r = await _save(
        client,
        o,
        0,
        display_name="Acme",
        displa_name="typo",  # misspelled
        revision=99,  # read-only
        updated_at="1999-01-01T00:00:00Z",
    )
    assert r.status_code == 422, r.text
    assert (await client.get("/v1/company", headers=o)).json()["revision"] == 0
    r = await _save(client, o, 0, displa_name="typo")
    assert r.status_code == 422
    assert (await client.get("/v1/company", headers=o)).json()["revision"] == 0


async def test_expected_revision_is_required_and_non_negative(client):
    o = await _owner(client)
    assert (
        await client.patch("/v1/company", json={"display_name": "X"}, headers=o)
    ).status_code == 422
    assert (await _save(client, o, -1, display_name="X")).status_code == 422
    ahead = await _save(client, o, 7, display_name="X")
    assert ahead.status_code == 409 and ahead.json()["current_revision"] == 0
    assert (await client.get("/v1/company", headers=o)).json()["display_name"] != "X"


async def test_blank_optional_values_clear_and_email_is_normalized(client, env):
    """Whitespace is not a value: a space-only URL or email clears the field exactly like an
    explicit null. Emails are stored folded to lower case so the stored form is stable."""
    o = await _owner(client)
    r = await _save(client, o, 0, privacy_policy_url="   ", support_email="  Help@ACME.Com ")
    assert r.status_code == 200, r.text
    assert r.json()["privacy_policy_url"] is None  # cleared, not restored from the environment
    assert r.json()["support_email"] == "help@acme.com"
    assert (await client.get("/v1/auth/config")).json()["privacy_policy_url"] is None

    r = await _save(client, o, 1, support_email="\t\n ", privacy_policy_url=None)
    assert r.status_code == 200, r.text
    assert r.json()["support_email"] is None and r.json()["privacy_policy_url"] is None

    # Required fields have no blank form: whitespace and null are both rejected.
    for blank in ("   ", None):
        assert (await _save(client, o, 2, display_name=blank)).status_code == 422
        assert (await _save(client, o, 2, default_timezone=blank)).status_code == 422
    assert (await _save(client, o, 2, default_leaderboard_enabled=None)).status_code == 422
    assert (await client.get("/v1/company", headers=o)).json()["revision"] == 2


async def test_a_unicode_company_name_round_trips_at_the_length_boundary(client):
    """The limit is 200 characters, not 200 bytes, and the column must hold them all."""
    o = await _owner(client)
    assert (await _save(client, o, 0, display_name="é" * 201)).status_code == 422
    r = await _save(client, o, 0, display_name="é" * 200)
    assert r.status_code == 200 and len(r.json()["display_name"]) == 200

    r = await _save(client, o, 1, display_name="  🇯🇵 株式会社 Ünïcödé  ")
    assert r.status_code == 200, r.text
    assert r.json()["display_name"] == "🇯🇵 株式会社 Ünïcödé"
    assert (await client.get("/v1/me", headers=o)).json()["org_name"] == "🇯🇵 株式会社 Ünïcödé"


async def test_a_saved_name_is_escaped_everywhere_the_portal_renders_it(browser, client):
    """The company name is attacker-influenced text that PR 3 started injecting into every
    portal page; it must never reach the browser as markup."""
    o = await _owner(client)
    assert (
        await _save(client, o, 0, display_name="<script>alert('xss')</script>")
    ).status_code == 200
    page = await browser.get("/admin/auth/sign-in")
    assert page.status_code == 200
    assert "<script>alert('xss')</script>" not in page.text
    assert "&lt;script&gt;" in page.text


# --- the resolver is the only reader --------------------------------------------------- #


async def test_the_resolver_sees_a_committed_save_from_another_session(client):
    """No process-level cache: a session opened before the save sees the new values on its
    next read, and a session opened after it sees them too."""
    o = await _owner(client)
    async with SessionLocal() as early:
        assert (await company.effective(early)).revision == 0
        assert (await _save(client, o, 0, display_name="Committed Co")).status_code == 200
        refreshed = await company.effective(early)
        assert (refreshed.revision, refreshed.display_name) == (1, "Committed Co")
        async with SessionLocal() as late:
            assert (await company.effective(late)).display_name == "Committed Co"


async def test_the_public_sign_in_surfaces_never_expose_the_private_settings(browser, client):
    """COMP-1: name and privacy URL are public; support email and event defaults require
    authentication. `/v1/auth/config` and the pre-sign-in portal page are unauthenticated."""
    o = await _owner(client)
    assert (
        await _save(
            client,
            o,
            0,
            display_name="Public Co",
            support_email="private-support@example.com",
            default_timezone="Asia/Tokyo",
        )
    ).status_code == 200

    cfg = (await client.get("/v1/auth/config")).json()
    assert cfg["org_name"] == "Public Co"
    private = {"support_email", "default_timezone", "default_leaderboard_enabled", "revision"}
    assert not private & set(cfg)

    page = await browser.get("/admin/auth/sign-in")
    assert "Public Co" in page.text
    assert "private-support@example.com" not in page.text
    assert "Asia/Tokyo" not in page.text


async def test_every_signed_in_portal_page_shows_the_saved_name(browser, client):
    """`test_company.py` checks the sign-in page; the pages behind it use the same dependency,
    and a page that still said the old environment name would look like a stale deployment."""
    o = await _owner(client)
    alice = (await otp_login(client, "alice@example.com"))["access_token"]
    alice_id = (await client.get("/v1/me", headers=auth(alice))).json()["id"]
    assert (
        await client.patch(f"/v1/users/{alice_id}", json={"role": "admin"}, headers=o)
    ).status_code == 200
    assert (await _save(client, o, 0, display_name="Portal Wide Co")).status_code == 200

    assert (await web_login(browser, "alice@example.com")).status_code == 303
    home = await browser.get("/admin/")
    assert home.status_code == 200
    assert "Portal Wide Co" in home.text and settings.organization_name not in home.text

    await start_email(browser, "alice@example.com")
    code_page = await browser.get("/admin/auth/email/code")
    assert code_page.status_code == 200
    assert "Portal Wide Co" in code_page.text and settings.organization_name not in code_page.text


async def test_the_disabled_portal_404_shows_the_saved_name(client):
    """The boundary middleware resolves the company before it answers, so even the page a
    disabled portal serves shows the saved name rather than the environment fallback."""
    o = await _owner(client)
    assert (await _save(client, o, 0, display_name="Saved Co")).status_code == 200
    disabled = await client.get("/admin/auth/sign-in")
    assert disabled.status_code == 404
    assert "Saved Co" in disabled.text and settings.organization_name not in disabled.text


async def test_an_unmatched_portal_path_shows_the_same_saved_name(browser, client):
    """A mistyped URL renders through the same company resolution as every other portal page:
    the middleware attaches the effective company before any route (or no route) runs."""
    o = await _owner(client)
    assert (await _save(client, o, 0, display_name="Saved Co")).status_code == 200
    assert "Saved Co" in (await browser.get("/admin/auth/sign-in")).text

    unknown = await browser.get("/admin/does-not-exist")
    assert unknown.status_code == 404
    assert "Saved Co" in unknown.text and settings.organization_name not in unknown.text


async def test_updated_by_names_the_actor_and_survives_an_operator_purge(client):
    """`updated_by` is the audit link back to a person. The app never deletes user rows, so
    the ON DELETE SET NULL clause is only reachable by an operator purging `app_user`
    directly; the settings themselves must survive that with their revision intact."""
    o = await _owner(client)
    owner_id = uuid.UUID((await client.get("/v1/me", headers=o)).json()["id"])
    assert (await _save(client, o, 0, display_name="Audited Co")).status_code == 200
    row = (await _rows())[0]
    assert row.updated_by == owner_id and row.id == 1

    engine = create_async_engine(
        os.environ["ADMIN_DATABASE_URL"],
        poolclass=NullPool,
        connect_args={"statement_cache_size": 0},
    )
    try:
        async with engine.begin() as conn:
            await conn.execute(text("DELETE FROM app_user"))
            kept = (
                await conn.execute(
                    text("SELECT display_name, revision, updated_by FROM company_settings")
                )
            ).all()
        assert kept == [("Audited Co", 1, None)]
    finally:
        await engine.dispose()


# --- migration 0013 -------------------------------------------------------------------- #


async def test_migration_0013_round_trip_recreates_the_singleton_with_its_guards(client):
    """A saved row is real data: the downgrade drops it, and the upgrade must bring back the
    singleton CHECK, the audit FK, and the least-privilege grants, not just a table."""
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    from tests.conftest import _TEST_DB

    o = await _owner(client)
    assert (await _save(client, o, 0, display_name="Before Downgrade")).status_code == 200

    url = os.environ["ADMIN_DATABASE_URL"]
    assert url.endswith("/" + _TEST_DB)  # DDL only against the suite's disposable database
    engine = create_async_engine(url, poolclass=NullPool, connect_args={"statement_cache_size": 0})
    module = importlib.import_module("migrations.versions.0013_company_settings")

    def migrate(connection, action):
        with Operations.context(MigrationContext.configure(connection)):
            action()

    async def regclass(conn):
        return (await conn.execute(text("SELECT to_regclass('company_settings')"))).scalar_one()

    try:
        async with engine.connect() as conn:
            transaction = await conn.begin()
            try:
                await conn.run_sync(lambda c: migrate(c, module.downgrade))
                assert await regclass(conn) is None
                await conn.run_sync(lambda c: migrate(c, module.upgrade))
                assert await regclass(conn) is not None
                # Settings do not survive a downgrade; the deployment is back on its fallback.
                assert (
                    await conn.execute(text("SELECT count(*) FROM company_settings"))
                ).scalar_one() == 0

                columns = dict(
                    (
                        await conn.execute(
                            text(
                                "SELECT column_name, is_nullable FROM information_schema.columns "
                                "WHERE table_name = 'company_settings'"
                            )
                        )
                    ).all()
                )
                assert columns == {
                    "id": "NO",
                    "display_name": "NO",
                    "privacy_policy_url": "YES",
                    "support_email": "YES",
                    "default_timezone": "NO",
                    "default_leaderboard_enabled": "NO",
                    "revision": "NO",
                    "updated_at": "NO",
                    "updated_by": "YES",
                }
                # One company per deployment is a database rule, not only an application one.
                await conn.execute(
                    text(
                        "INSERT INTO company_settings (id, display_name, default_timezone, "
                        "default_leaderboard_enabled) VALUES (1, 'Only', 'UTC', true)"
                    )
                )
                with pytest.raises(Exception, match="check constraint|violates"):
                    await conn.execute(
                        text(
                            "INSERT INTO company_settings (id, display_name, default_timezone, "
                            "default_leaderboard_enabled) VALUES (2, 'Second', 'UTC', true)"
                        )
                    )
            finally:
                await transaction.rollback()

        # Outside the rolled-back transaction: the live schema is untouched and the app role
        # can still read and write the table it depends on.
        async with engine.connect() as conn:
            for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                assert (
                    await conn.execute(
                        text("SELECT has_table_privilege('scanme_app', 'company_settings', :p)"),
                        {"p": privilege},
                    )
                ).scalar_one(), privilege
            ondelete = (
                (
                    await conn.execute(
                        text(
                            "SELECT confdeltype::text FROM pg_constraint "
                            "WHERE conrelid = 'company_settings'::regclass AND contype = 'f'"
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert ondelete == ["n"]  # SET NULL: losing a user never loses the settings
    finally:
        await engine.dispose()

    assert (await client.get("/v1/company", headers=o)).json()["display_name"] == "Before Downgrade"


async def test_the_portal_and_the_api_agree_after_a_save(browser, client):
    """End-to-end smoke: one save, and every surface a person can look at reports it."""
    o = await _owner(client)
    assert (
        await _save(
            client, o, 0, display_name="One Truth Co", privacy_policy_url="https://one.example/p"
        )
    ).status_code == 200

    assert (await client.get("/v1/me", headers=o)).json()["org_name"] == "One Truth Co"
    cfg = (await client.get("/v1/auth/config")).json()
    assert (cfg["org_name"], cfg["privacy_policy_url"]) == (
        "One Truth Co",
        "https://one.example/p",
    )
    page = await browser.get("/admin/auth/sign-in")
    assert "One Truth Co" in page.text and 'href="https://one.example/p"' in page.text
