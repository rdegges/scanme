"""The portal's Marketo surfaces (spec MKT-5, PR 10): the event Marketo page (settings, Check
with adoption, counts, the per-lead table, Retry, Retry all failed, the live preview), the
Company page connection section, the lead detail Marketo section, and the activity labels.

No test reaches Marketo. Check calls a `StubMarketoClient` that the test hands the portal;
every other surface makes no client call at all. Rows the worker would write are seeded with
SQL, as in test_marketo_sync.
"""

import re
import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import select, text

from app.config import settings
from app.core import events as configuration
from app.core import marketo, marketo_sync, web_sessions
from app.core.marketo import FieldInfo, MarketoError, StubMarketoClient, connection_fingerprint
from app.database import SessionLocal
from app.deps import CurrentUser
from app.models import AdminActivity, Event, MarketoSync, User
from app.web.app import _human_time
from app.worker import sweep_marketo_eligibility
from tests.helpers import otp_login
from tests.test_marketo_controls import _open_transactions
from tests.test_marketo_sync import PROGRAM, STATUS, _event, _lead, _person, _row, _sql, _state
from tests.test_web_auth import ORIGIN, csrf, web_login
from tests.test_web_auth import browser as browser  # noqa: PLC0414 — reused fixture

BANNER = "Simulated Marketo — nothing is sent to Marketo."
SECRET = "sentinel-client-secret-QZ"
CLIENT_ID = "sentinel-client-id-QZ"


class SharedStub(StubMarketoClient):
    """One stub for every portal request of a test, so its fault queue and call log persist.
    The portal closes each client it gets; this one counts the closes instead."""

    closes = 0

    def __init__(self):
        super().__init__()
        # The custom field names that `marketo_on` sets, so a Check finds them (P14).
        self.lead_fields |= {
            "conferenceNotes__c": FieldInfo("text", None, True),
            "listUploadOptIn__c": FieldInfo("string", 255, True),
        }

    async def aclose(self):
        self.closes += 1


@pytest.fixture
def marketo_on(monkeypatch):
    monkeypatch.setattr(settings, "marketo_provider", "stub")
    monkeypatch.setattr(settings, "marketo_base_url", "https://mkto.example")
    monkeypatch.setattr(settings, "marketo_client_id", CLIENT_ID)
    monkeypatch.setattr(settings, "marketo_client_secret", SECRET)
    monkeypatch.setattr(settings, "marketo_field_conference_notes", "conferenceNotes__c")
    monkeypatch.setattr(settings, "marketo_field_list_upload_opt_in", "listUploadOptIn__c")
    return connection_fingerprint(settings)


@pytest.fixture
def stub(monkeypatch):
    client = SharedStub()
    monkeypatch.setattr(marketo, "get_marketo_client", lambda: client)
    return client


async def _owner_id() -> uuid.UUID:
    async with SessionLocal() as db:
        return (
            await db.execute(select(User.id).where(User.email == "owner@example.com"))
        ).scalar_one()


async def _signed_in(browser, fp, **event):
    await web_login(browser, "owner@example.com")
    owner = await _owner_id()
    return owner, await _event(owner, fp, **event)


async def _get(event_id) -> Event:
    async with SessionLocal() as db:
        return await db.get(Event, event_id)


async def _activity(action) -> list[AdminActivity]:
    async with SessionLocal() as db:
        return list(
            (
                await db.execute(
                    select(AdminActivity)
                    .where(AdminActivity.action == action)
                    .order_by(AdminActivity.occurred_at)
                )
            ).scalars()
        )


def _revision(page) -> str:
    return re.search(r'name="expected_revision" value="(\d+)"', page.text).group(1)


async def _post(browser, path, page, **data):
    return await browser.post(
        path, headers={"Origin": ORIGIN}, data={"csrf_token": csrf(page), **data}
    )


async def _save(browser, event_id, page, **values):
    body = {"expected_revision": _revision(page), "program_id": "", "member_status": ""}
    return await _post(browser, f"/admin/events/{event_id}/marketo", page, **(body | values))


async def _check(browser, event_id, page, code: str):
    """Post Check, expect a refusal redirected back to the Check card (POST-redirect-GET, so a
    refresh does not send another Check), and return the page it lands on."""
    r = await _post(
        browser, f"/admin/events/{event_id}/marketo/check", page, expected_revision=_revision(page)
    )
    assert r.status_code == 303, r.text
    assert r.headers["location"] == (
        f"/admin/events/{event_id}/marketo?check_failed={code}#check"
    )
    landed = await browser.get(r.headers["location"])
    assert landed.status_code == 200
    assert 'data-warn-unsaved=""' in landed.text  # a refused Check keeps no entries to guard
    return landed


def _enable_box(page) -> str:
    return re.search(r'<input id="marketo_enabled"[^>]*>', page.text).group(0)


# --- access ---------------------------------------------------------------------------------- #


async def test_signed_out_marketo_pages_redirect_to_sign_in(browser):
    event_id, lead_id = uuid.uuid4(), uuid.uuid4()
    for path in (
        f"/admin/events/{event_id}/marketo",
        f"/admin/events/{event_id}/marketo/leads/{lead_id}",
    ):
        r = await browser.get(path)
        assert r.status_code == 303 and r.headers["location"] == "/admin/auth/sign-in", path


async def test_members_cannot_open_or_change_marketo(browser, client, marketo_on, stub):
    await otp_login(client, "owner@example.com")  # the first account is the owner
    await otp_login(client, "admin@example.com")
    event_id = await _event(await _owner_id(), marketo_on, enabled=False)
    # Members never get a browser session, so demote an admin who already has one: the role
    # is read again on every request.
    await _sql("UPDATE app_user SET role = 'admin' WHERE email = 'admin@example.com'")
    await web_login(browser, "admin@example.com")
    await _sql("UPDATE app_user SET role = 'member' WHERE email = 'admin@example.com'")
    assert (await browser.get(f"/admin/events/{event_id}/marketo")).status_code == 403
    token = web_sessions.csrf_token(browser.cookies.get(web_sessions.SESSION_COOKIE))
    for path, data in (
        ("/marketo/check", {"expected_revision": "1"}),
        ("/marketo", {"expected_revision": "1", "program_id": "1", "member_status": "x"}),
        ("/marketo/retry", {}),
    ):
        r = await browser.post(
            f"/admin/events/{event_id}{path}",
            headers={"Origin": ORIGIN},
            data={"csrf_token": token, **data},
        )
        assert r.status_code == 403, path
    assert stub.calls == [] and stub.closes == 0
    assert (await _get(event_id)).marketo_program_id is None


# --- settings, the enable gate, and Check ---------------------------------------------------- #


async def test_enable_waits_for_a_passing_check_and_every_step_is_recorded(
    browser, marketo_on, stub
):
    _, event_id = await _signed_in(browser, marketo_on, enabled=False)
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    assert page.status_code == 200
    assert BANNER in page.text
    assert "disabled" in _enable_box(page)  # nothing to enable until a Check passes
    assert "Not checked yet." in page.text

    r = await _save(
        browser, event_id, page, program_id=str(PROGRAM), member_status=STATUS
    )
    assert r.status_code == 303, r.text
    event = await _get(event_id)
    assert r.headers["location"] == f"/admin/events/{event_id}/marketo?saved=1"
    assert (event.marketo_program_id, event.marketo_member_status) == (PROGRAM, STATUS)
    page = await browser.get(r.headers["location"])
    assert "Marketo settings saved." in page.text and "disabled" in _enable_box(page)

    # A forged form that ticks "enabled" before any Check is refused, and nothing changes.
    r = await _save(
        browser, event_id, page, program_id=str(PROGRAM), member_status=STATUS, enabled="on"
    )
    assert r.status_code == 409
    assert "Run Check for this program and status before you turn on the push." in r.text
    assert (await _get(event_id)).marketo_enabled is False

    r = await _post(
        browser, f"/admin/events/{event_id}/marketo/check", page, expected_revision=_revision(page)
    )
    assert r.status_code == 303, r.text
    event = await _get(event_id)
    assert event.marketo_checked_at is not None
    assert event.marketo_check_digest == marketo_sync.check_digest(marketo_on, PROGRAM, STATUS)
    assert stub.calls == ["check", "describe_lead_fields"] and stub.closes == 1
    assert r.headers["location"].endswith("#check")  # lands on the Check card
    page = await browser.get(r.headers["location"])
    assert '<p class="status" role="status">Check passed at' in page.text
    assert "disabled" not in _enable_box(page)

    r = await _save(
        browser, event_id, page, program_id=str(PROGRAM), member_status=STATUS, enabled="on"
    )
    assert r.status_code == 303, r.text
    assert (await _get(event_id)).marketo_enabled is True

    settings_rows = await _activity("event.marketo_settings_changed")
    assert [sorted(row.changed_fields) for row in settings_rows] == [
        ["marketo_member_status", "marketo_program_id"],
        ["marketo_enabled"],
    ]
    [checked] = await _activity("event.marketo_checked")
    assert checked.counts == {"adopted": 0}
    history = await browser.get("/admin/activity")
    assert "Marketo settings changed" in history.text
    assert "Marketo connection checked" in history.text


async def test_the_marketo_page_reads_in_working_order_and_plain_words(
    browser, marketo_on, stub
):
    """AI-4124: Settings came after the Check that needs them; the simulated banner spoke of
    environment variables and an in-memory stand-in; and the empty state promised leads
    "within a minute" on a page that never refreshes."""
    _, event_id = await _signed_in(browser, marketo_on, enabled=False)
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    assert BANNER in page.text
    assert "MARKETO_PROVIDER" not in page.text and "in-memory" not in page.text
    assert page.text.index('id="settings-title"') < page.text.index('id="check-title"')
    assert "within a minute" not in page.text
    assert "Reload this page to see them." in page.text


async def test_a_new_program_clears_the_check_and_turns_the_push_off(browser, marketo_on, stub):
    _, event_id = await _signed_in(browser, marketo_on)  # enabled and checked
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    assert "Check passed at" in page.text and "checked" in _enable_box(page)
    r = await _save(
        browser, event_id, page, program_id=str(PROGRAM + 1), member_status=STATUS, enabled="on"
    )
    assert r.status_code == 303, r.text
    event = await _get(event_id)
    assert (event.marketo_enabled, event.marketo_checked_at) == (False, None)
    page = await browser.get(r.headers["location"])
    assert "Not checked yet." in page.text and "disabled" in _enable_box(page)


async def test_a_connection_change_asks_for_check_then_an_explicit_enable(
    browser, marketo_on, stub, monkeypatch
):
    owner, event_id = await _signed_in(browser, marketo_on)  # enabled and checked
    lead_id = await _lead(event_id, owner)
    await sweep_marketo_eligibility({})  # registers the connection and makes the row
    old_connection = (await _row(lead_id)).connection_id
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    assert "Marketo connection changed" not in page.text

    # A new instance is configured. Nothing has registered it yet: the row is on the old one.
    monkeypatch.setattr(settings, "marketo_base_url", "https://other-mkto.example")
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    assert "Marketo connection changed — run Check, then turn the push on." in page.text

    # The Check itself registers the new connection, which turns the event off and moves its
    # revision. The form's revision is read before that, so the Check is not refused as stale.
    r = await _post(
        browser, f"/admin/events/{event_id}/marketo/check", page, expected_revision=_revision(page)
    )
    assert r.status_code == 303, r.text
    event = await _get(event_id)
    assert event.marketo_enabled is False  # Check never turns the push on
    assert event.marketo_check_digest == marketo_sync.check_digest(
        connection_fingerprint(settings), PROGRAM, STATUS
    )
    assert (await _row(lead_id)).connection_id != old_connection  # adopted
    [system] = [r for r in await _activity("event.marketo_settings_changed") if r.actor_id is None]
    assert "marketo_enabled" in system.changed_fields
    page = await browser.get(r.headers["location"])
    assert "Marketo connection changed" not in page.text
    box = _enable_box(page)
    assert "disabled" not in box and "checked" not in box  # offered, not switched on
    r = await _save(
        browser, event_id, page, program_id=str(PROGRAM), member_status=STATUS, enabled="on"
    )
    assert r.status_code == 303 and (await _get(event_id)).marketo_enabled is True


async def test_an_event_turned_off_by_a_connection_change_says_so_without_rows(
    browser, marketo_on, stub, monkeypatch
):
    _, event_id = await _signed_in(browser, marketo_on)  # enabled and checked, no leads
    async with SessionLocal() as db, db.begin():
        await marketo_sync.register_connection(db)
    monkeypatch.setattr(settings, "marketo_base_url", "https://other-mkto.example")
    async with SessionLocal() as db, db.begin():
        await marketo_sync.register_connection(db)  # the worker's registry update
    event = await _get(event_id)
    assert (event.marketo_enabled, event.marketo_checked_at) == (False, None)
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    assert "Marketo connection changed — run Check, then turn the push on." in page.text
    assert "disabled" in _enable_box(page)
    # The registry's change has no actor: the history names the system, not a teammate.
    history = await browser.get("/admin/activity")
    row = re.search(r"<tr>(?:(?!</tr>).)*Marketo settings changed(?:(?!</tr>).)*</tr>",
                    history.text, re.S)
    assert row is not None and "System" in row.group(0)
    r = await _post(
        browser, f"/admin/events/{event_id}/marketo/check", page, expected_revision=_revision(page)
    )
    assert r.status_code == 303, r.text
    page = await browser.get(r.headers["location"])
    assert "Marketo connection changed" not in page.text
    assert "disabled" not in _enable_box(page)


async def test_settings_refusals_keep_the_entries_and_staleness_comes_first(
    browser, marketo_on, stub
):
    owner, event_id = await _signed_in(browser, marketo_on, enabled=False)
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    r = await _save(browser, event_id, page, program_id="12abc", member_status="Kept Status")
    assert r.status_code == 422
    assert "Enter the Marketo program id as a positive whole number." in r.text
    assert 'value="12abc"' in r.text and 'value="Kept Status"' in r.text
    assert 'data-warn-unsaved="dirty"' in r.text
    r = await _save(browser, event_id, page, program_id="7", member_status="x" * 81)
    assert r.status_code == 422
    assert "Enter a member status of 80 characters or fewer." in r.text
    assert (await _get(event_id)).marketo_program_id is None

    # A colleague saves first. The stale form is a conflict, before its own typo is judged.
    async with SessionLocal() as db, db.begin():
        await marketo_sync.set_marketo_settings(
            db, actor=CurrentUser(id=owner, role="owner"), request_id="t", event_id=event_id,
            program_id=PROGRAM, member_status=STATUS, hot_member_status=None, dry_run=True,
            enabled=False,
        )
    r = await _save(browser, event_id, page, program_id="12abc", member_status="Kept Status")
    assert r.status_code == 409
    assert "Someone else changed this event first." in r.text
    assert 'value="12abc"' in r.text  # the entries survive the conflict too
    event = await _get(event_id)
    assert _revision(r) == str(event.configuration_revision)
    assert (event.marketo_program_id, event.marketo_dry_run) == (PROGRAM, True)


async def test_check_failure_from_the_stub_fault_queue_stores_nothing(browser, marketo_on, stub):
    _, event_id = await _signed_in(browser, marketo_on, enabled=False)
    await _sql(
        "UPDATE event SET marketo_program_id = :p, marketo_member_status = :s WHERE id = :id",
        p=PROGRAM, s=STATUS, id=event_id,
    )
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    stub.fail_next("check", MarketoError("program_not_found"))
    r = await _check(browser, event_id, page, "marketo-program_not_found")
    assert (
        f"Check failed: Marketo has no program {PROGRAM}, or these credentials cannot read it. "
        "Check the program id."
    ) in r.text
    assert BANNER in r.text and "disabled" in _enable_box(r)
    event = await _get(event_id)
    assert (event.marketo_checked_at, event.marketo_check_digest) == (None, None)
    assert await _activity("event.marketo_checked") == []
    assert stub.calls == ["check"] and stub.closes == 1

    stub.fail_next("check", MarketoError("606"))
    r = await _check(browser, event_id, page, "marketo-606")
    assert "Marketo 606: rate limit reached (100 calls per 20 seconds)." in r.text
    assert stub.closes == 2


async def test_check_holds_no_transaction_or_row_lock_while_marketo_answers(
    browser, marketo_on, monkeypatch
):
    owner, event_id = await _signed_in(browser, marketo_on, enabled=False)
    await _sql(
        "UPDATE event SET marketo_program_id = :p, marketo_member_status = :s WHERE id = :id",
        p=PROGRAM, s=STATUS, id=event_id,
    )

    class Probe(SharedStub):
        seen: int | None = None
        locked: list[str] = []

        async def check(self, program_id, status_name):
            checked = await super().check(program_id, status_name)
            self.seen = await _open_transactions()
            # The request's session lookup locks the user and the browser session rows. If
            # they were still held, NOWAIT would raise here instead of waiting.
            async with SessionLocal() as db, db.begin():
                for table in ("app_user", "web_session", "event"):
                    await db.execute(text(f"SELECT 1 FROM {table} FOR UPDATE NOWAIT"))
                    self.locked.append(table)
            return checked

    probe = Probe()
    monkeypatch.setattr(marketo, "get_marketo_client", lambda: probe)
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    r = await _post(
        browser, f"/admin/events/{event_id}/marketo/check", page, expected_revision=_revision(page)
    )
    assert r.status_code == 303, r.text
    assert probe.seen == 0
    assert probe.locked == ["app_user", "web_session", "event"]
    assert (await _get(event_id)).marketo_checked_at is not None


async def test_a_stale_check_form_is_refused_before_marketo_is_called(browser, marketo_on, stub):
    owner, event_id = await _signed_in(browser, marketo_on, enabled=False)
    await _sql(
        "UPDATE event SET marketo_program_id = :p, marketo_member_status = :s WHERE id = :id",
        p=PROGRAM, s=STATUS, id=event_id,
    )
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    async with SessionLocal() as db, db.begin():
        await marketo_sync.set_marketo_settings(
            db, actor=CurrentUser(id=owner, role="owner"), request_id="t", event_id=event_id,
            program_id=PROGRAM, member_status="Attended", hot_member_status=None,
            dry_run=False, enabled=False,
        )
    r = await _check(browser, event_id, page, "stale")
    assert "Someone else changed this event first. Nothing was checked." in r.text
    assert stub.calls == [] and stub.closes == 1  # built, closed, never called
    assert (await _get(event_id)).marketo_checked_at is None


async def test_check_reads_the_revision_with_the_settings_it_checks(marketo_on, stub):
    """The revision is compared in check_event's own read of the program and the status, so
    a save that lands after the portal's session check is still refused before any call."""
    async with SessionLocal() as db, db.begin():
        owner = User(email="owner@example.com", role="owner")
        db.add(owner)
        await db.flush()
        actor = CurrentUser(id=owner.id, role="owner")
    event_id = await _event(actor.id, marketo_on, enabled=False)
    await _sql(
        "UPDATE event SET marketo_program_id = :p, marketo_member_status = :s WHERE id = :id",
        p=PROGRAM, s=STATUS, id=event_id,
    )
    revision = (await _get(event_id)).configuration_revision
    with pytest.raises(configuration.EventChanged):
        await marketo_sync.check_event(
            stub, actor=actor, request_id="t", event_id=event_id,
            expected_revision=revision - 1,
        )
    assert stub.calls == [] and (await _get(event_id)).marketo_checked_at is None
    await marketo_sync.check_event(
        stub, actor=actor, request_id="t", event_id=event_id, expected_revision=revision
    )
    assert stub.calls == ["check", "describe_lead_fields"]
    assert (await _get(event_id)).marketo_checked_at is not None


async def test_a_settings_change_during_check_stores_nothing(browser, marketo_on, monkeypatch):
    owner, event_id = await _signed_in(browser, marketo_on, enabled=False)
    await _sql(
        "UPDATE event SET marketo_program_id = :p, marketo_member_status = :s WHERE id = :id",
        p=PROGRAM, s=STATUS, id=event_id,
    )

    class Racing(SharedStub):
        async def check(self, program_id, status_name):
            checked = await super().check(program_id, status_name)
            async with SessionLocal() as db, db.begin():
                await marketo_sync.set_marketo_settings(
                    db, actor=CurrentUser(id=owner, role="owner"), request_id="t",
                    event_id=event_id, program_id=PROGRAM, member_status="Attended",
                    hot_member_status=None, dry_run=False, enabled=False,
                )
            return checked

    racing = Racing()
    monkeypatch.setattr(marketo, "get_marketo_client", lambda: racing)
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    r = await _check(browser, event_id, page, "changed")
    assert "The settings changed while Marketo answered, so nothing was stored." in r.text
    assert (await _get(event_id)).marketo_checked_at is None and racing.closes == 1


async def test_check_without_a_program_says_what_to_set(browser, marketo_on, stub):
    _, event_id = await _signed_in(browser, marketo_on, enabled=False)
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    r = await _check(browser, event_id, page, "unset")
    assert "Set the program and the member status first." in r.text
    assert stub.calls == [] and stub.closes == 1  # the client was built and closed unused


async def test_marketo_off_for_the_deployment(browser, monkeypatch):
    assert settings.marketo_provider == "disabled"

    def no_client():
        raise AssertionError("no client may be built with Marketo disabled")

    monkeypatch.setattr(marketo, "get_marketo_client", no_client)
    await web_login(browser, "owner@example.com")
    event_id = await _event(await _owner_id(), "unused", enabled=False)
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    assert page.status_code == 200
    assert "Marketo is off in this deployment" in page.text
    assert BANNER not in page.text
    r = await _check(browser, event_id, page, "off")
    assert "Marketo is off in this deployment" in r.text


async def test_the_live_provider_shows_no_simulated_banner(browser, marketo_on, monkeypatch):
    monkeypatch.setattr(settings, "marketo_provider", "live")

    def no_client():
        raise AssertionError("opening the page must not build a client")

    monkeypatch.setattr(marketo, "get_marketo_client", no_client)
    _, event_id = await _signed_in(browser, connection_fingerprint(settings), enabled=False)
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    assert page.status_code == 200 and BANNER not in page.text
    company = await browser.get("/admin/company")
    assert BANNER not in company.text and "<dt>Configured</dt><dd>Yes</dd>" in company.text


# --- counts, the table, Retry ---------------------------------------------------------------- #


async def _three_leads(owner, event_id):
    ids = {
        name: await _lead(event_id, owner, email=f"{name}@example.com", first_name=name.title())
        for name in ("failing", "collision", "conflict")
    }
    ids["review"] = await _lead(event_id, owner, email="review@example.com", needs_review=True)
    await sweep_marketo_eligibility({})
    await _sql(
        "UPDATE marketo_sync SET state = 'failed', attempts = 5, phase = 'upserted', "
        "upsert_outcome = 'created', membership_outcome = 'failed', membership_code = 1013, "
        "last_error = 'Marketo 1013: unrecognized Marketo error', last_attempt_at = now() "
        "WHERE lead_id = :id",
        id=ids["failing"],
    )
    for name, reason in (
        ("collision", "marketo_person_collision"), ("conflict", "marketo_email_conflict")
    ):
        await _sql(
            "UPDATE marketo_sync SET state = 'held', hold_reason = :r WHERE lead_id = :id",
            r=reason, id=ids[name],
        )
    return ids


async def test_counts_holds_and_the_per_lead_table(browser, marketo_on, stub):
    owner, event_id = await _signed_in(browser, marketo_on)
    ids = await _three_leads(owner, event_id)
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    assert page.status_code == 200
    assert '<div><dt>Failed</dt><dd>1</dd></div>' in page.text
    assert '<div><dt>Waiting</dt><dd>3</dd></div>' in page.text
    assert "Needs review</dt><dd>1" in page.text
    assert "Email belongs to another Marketo person</dt><dd>1" in page.text
    # The collision and the conflict are shown, with what resolves them. PR 9 ships
    # use_existing_person(); the portal action and its activity record are
    # https://snyksec.atlassian.net/browse/AI-4108.
    assert "Correct this lead’s email" in page.text
    assert "Use existing person" not in page.text
    assert "Added to Marketo, program status not set (Marketo 1013)" in page.text
    assert "Marketo 1013: unrecognized Marketo error" in page.text
    assert f'/admin/events/{event_id}/marketo/leads/{ids["failing"]}' in page.text
    assert stub.calls == []

    failed = await browser.get(f"/admin/events/{event_id}/marketo?state=failed")
    assert "Failing" in failed.text and "Collision" not in failed.text
    assert (await browser.get(f"/admin/events/{event_id}/marketo?state=bogus")).status_code == 422


async def test_a_binding_the_lookup_could_not_confirm_shows_both_causes(browser, marketo_on):
    """The worker's step-4 hold reuses `marketo_ambiguous`: its copy names both causes."""
    from tests.test_marketo_worker import _run

    owner, event_id = await _signed_in(browser, marketo_on)
    lead_id = await _lead(event_id, owner, email="moved.in.marketo@example.com")
    await sweep_marketo_eligibility({})
    client = StubMarketoClient()
    await _run(client)
    client.people[1]["email"] = "changed.there@example.com"  # edited in Marketo
    await _sql(
        "UPDATE lead SET company = 'Edited Co', updated_at = updated_at + interval '1 second' "
        "WHERE id = :id", id=lead_id,
    )
    await sweep_marketo_eligibility({})
    await _run(client)
    assert await _state(lead_id) == ("held", "marketo_ambiguous")
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    assert page.status_code == 200
    assert "Marketo could not confirm one person for this email" in page.text
    assert (
        "Either more than one Marketo person has this email, or the bound person’s email "
        "changed in Marketo. Fix it in Marketo; scanme looks again when the lead changes."
    ) in page.text


async def test_retry_resets_attempts_one_lead_or_every_failed_lead(browser, marketo_on, stub):
    owner, event_id = await _signed_in(browser, marketo_on)
    ids = await _three_leads(owner, event_id)
    other = await _lead(event_id, owner, email="other-failure@example.com")
    await sweep_marketo_eligibility({})
    await _sql(
        "UPDATE marketo_sync SET state = 'failed', attempts = 5 WHERE lead_id = :id", id=other
    )
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    r = await _post(
        browser, f"/admin/events/{event_id}/marketo/retry", page, lead_id=str(ids["failing"])
    )
    assert r.status_code == 303, r.text
    assert r.headers["location"] == f"/admin/events/{event_id}/marketo?retried=1#leads"
    row = await _row(ids["failing"])
    assert (row.state, row.attempts, row.phase) == ("queued", 0, "upserted")
    assert await _state(other) == ("failed", None)
    assert "Queued 1 lead again." in (await browser.get(r.headers["location"])).text

    r = await _post(browser, f"/admin/events/{event_id}/marketo/retry", page)
    assert r.status_code == 303 and r.headers["location"].endswith("?retried=1#leads")
    assert (await _row(other)).attempts == 0
    r = await _post(browser, f"/admin/events/{event_id}/marketo/retry", page)
    assert "Nothing to retry: no lead has failed." in (
        await browser.get(r.headers["location"])
    ).text
    rows = await _activity("marketo.retry_requested")
    assert [row.counts for row in rows] == [{"rows": 1}, {"rows": 1}]
    assert "Marketo retry requested" in (await browser.get("/admin/activity")).text
    r = await _post(browser, f"/admin/events/{event_id}/marketo/retry", page, lead_id="nope")
    assert r.status_code == 422
    assert stub.calls == []


# --- the preview ----------------------------------------------------------------------------- #


async def _sync_columns(lead_id) -> dict:
    async with SessionLocal() as db:
        row = await db.get(MarketoSync, lead_id)
        return {c.name: getattr(row, c.key) for c in MarketoSync.__table__.columns}


async def test_the_preview_is_rendered_live_and_never_stored(browser, marketo_on, monkeypatch):
    owner, event_id = await _signed_in(browser, marketo_on)

    def no_client():
        raise AssertionError("the preview makes no Marketo call")

    monkeypatch.setattr(marketo, "get_marketo_client", no_client)
    lead_id = await _lead(
        event_id, owner, email="preview.person@example.com", first_name="Preview",
        company="Fictional Preview Co", consent_basis="consent", consent_method="legacy_toggle",
        consent_decision="granted",
    )
    await sweep_marketo_eligibility({})
    before = await _sync_columns(lead_id)
    page = await browser.get(f"/admin/events/{event_id}/marketo/leads/{lead_id}")
    assert page.status_code == 200
    assert page.headers["cache-control"] == "no-store"
    assert BANNER in page.text
    assert "createOrUpdate" in page.text
    assert "firstName" in page.text and "Preview" in page.text
    assert "company" in page.text and "Fictional Preview Co" in page.text
    assert "listUploadOptIn__c" in page.text
    # Plain words first; Marketo's API names, the request type, and sizes only in the
    # technical disclosure (AI-4124).
    plain, technical = page.text.split("<summary>Technical details</summary>")
    assert "builds this preview from the lead when you open the page and does not store" in (
        technical
    )
    assert "<dt>First name</dt><dd>Preview</dd>" in plain
    assert "<dt>Company</dt><dd>Fictional Preview Co</dd>" in plain
    assert "<dt>List upload opt-in</dt><dd>Yes</dd>" in plain
    assert "A push adds this person to Marketo" in plain
    for jargon in ("createOrUpdate", "bytes", "firstName", "listUploadOptIn__c"):
        assert jargon not in plain and jargon in technical, jargon
    assert await _sync_columns(lead_id) == before
    async with SessionLocal() as db:
        assert (await db.execute(select(AdminActivity))).scalars().all() == []

    # A bound person is updated by its Marketo id.
    person = await _person("preview.person@example.com", marketo_lead_id=4321)
    await _sql("UPDATE marketo_sync SET person_id = :p WHERE lead_id = :id", p=person, id=lead_id)
    page = await browser.get(f"/admin/events/{event_id}/marketo/leads/{lead_id}")
    assert "updateOnly" in page.text and "4321" in page.text
    plain = page.text.split("<summary>Technical details</summary>")[0]
    assert "This person is already in Marketo. A push updates their record." in plain
    assert "updateOnly" not in plain and "4321" not in plain

    # A lead of another event is not this event's to preview.
    other_event = await _event(owner, marketo_on)
    assert (
        await browser.get(f"/admin/events/{other_event}/marketo/leads/{lead_id}")
    ).status_code == 404


# --- the Company page and the lead detail ---------------------------------------------------- #


async def test_company_page_reports_the_connection_and_never_its_credentials(
    browser, marketo_on
):
    await web_login(browser, "owner@example.com")
    page = await browser.get("/admin/company")
    assert page.status_code == 200
    assert "Marketo connection" in page.text and BANNER in page.text
    assert "conferenceNotes__c" in page.text and "listUploadOptIn__c" in page.text
    assert "Not used yet" in page.text
    for secret in (SECRET, CLIENT_ID, "mkto.example"):
        assert secret not in page.text
    async with SessionLocal() as db, db.begin():
        await marketo_sync.register_connection(db)
        seen = (
            await db.execute(text("SELECT first_seen_at FROM marketo_connection"))
        ).scalar_one()
    page = await browser.get("/admin/company")
    assert "Not used yet" not in page.text
    assert _human_time(seen, "UTC") in page.text


async def test_company_page_with_marketo_off(browser):
    await web_login(browser, "owner@example.com")
    page = await browser.get("/admin/company")
    assert "Marketo connection" in page.text
    assert "<dt>Configured</dt><dd>No</dd>" in page.text and BANNER not in page.text


async def test_lead_detail_shows_the_state_and_the_suppression_as_of(browser, marketo_on):
    owner, event_id = await _signed_in(browser, marketo_on)
    lead_id = await _lead(event_id, owner, email="suppressed@example.com")
    await sweep_marketo_eligibility({})
    attempt = datetime(2026, 5, 4, 18, 30, tzinfo=UTC)
    await _sql(
        "UPDATE marketo_sync SET state = 'held', hold_reason = 'marketo_suppressed', "
        "last_attempt_at = :t WHERE lead_id = :id",
        t=attempt, id=lead_id,
    )
    page = await browser.get(f"/admin/leads/{lead_id}")
    assert page.status_code == 200
    assert "Marketo" in page.text and BANNER in page.text
    assert "Unsubscribed or suspended in Marketo" in page.text
    assert "as of May 4, 2026, 6:30 PM UTC." in page.text
    assert f"/admin/events/{event_id}/marketo/leads/{lead_id}" in page.text


async def test_lead_detail_without_marketo_shows_no_marketo_section(browser, client):
    await web_login(browser, "owner@example.com")
    owner = await _owner_id()
    event_id = await _event(owner, "unused", enabled=False)
    lead_id = await _lead(event_id, owner)
    page = await browser.get(f"/admin/leads/{lead_id}")
    assert page.status_code == 200 and 'id="marketo-title"' not in page.text
