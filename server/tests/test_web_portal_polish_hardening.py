"""Edges of the AI-4124 portal polish that the happy-path pins in test_web_portal_polish.py do
not reach: the signed-out redirect's scope and wording, the short time format's boundaries,
every Marketo outcome combination, and the short Check flag against a changed connection.
No test reaches Marketo, Sumble, or Anthropic."""

import itertools
import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import update

from app.config import settings
from app.core import security
from app.core import web_sessions as sessions
from app.database import SessionLocal
from app.models import MARKETO_SYNC_STATES, WebSession
from app.web.app import _LOOKUP_REASONS, _attempts, _local, _lookup_card, _outcome, _zone_place
from tests.helpers import auth
from tests.test_marketo_sync import PROGRAM, STATUS, _sql
from tests.test_web_activity_hardening import _portal, all_pages
from tests.test_web_auth import browser as browser  # noqa: PLC0414 — reused fixture
from tests.test_web_enrichment_hardening import _view
from tests.test_web_marketo import _post, _revision, _signed_in
from tests.test_web_marketo import marketo_on as marketo_on  # noqa: PLC0414 — reused fixture
from tests.test_web_marketo import stub as stub  # noqa: PLC0414 — reused fixture

ENDED = "/admin/auth/sign-in?ended=1"
DOMAIN = "portal.example.com"

# --- 1. the signed-out redirect ---------------------------------------------------------- #


async def test_the_native_api_keeps_its_401_json_for_a_signed_out_get(client):
    """The redirect lives on the mounted portal app only. The iOS app reads a 401 on /v1 to
    refresh its token; a 303 to an HTML sign-in page there would strand it."""
    for path in ("/v1/events", "/v1/me"):
        response = await client.get(path)
        assert response.status_code == 401, (path, response.status_code)
        assert "location" not in response.headers, path
        assert response.headers["content-type"].startswith("application/json"), path
    response = await client.get("/v1/events", headers=auth("not-a-token"))
    assert response.status_code == 401 and "location" not in response.headers


async def test_only_ended_1_shows_the_session_ended_note(browser):
    """The note is a fixed sentence switched by one exact flag; nothing from the URL is
    echoed onto the sign-in page."""
    for value in ("0", "true", "yes", "11", "<script>x</script>", ""):
        page = await browser.get("/admin/auth/sign-in", params={"ended": value})
        assert page.status_code == 200, value
        assert "Your session ended" not in page.text, value
        assert "<script>x</script>" not in page.text, value
    page = await browser.get("/admin/auth/sign-in", params={"ended": "1"})
    assert page.text.count("Your session ended. Sign in again.") == 1


async def test_an_expired_session_redirect_carries_no_page_data(browser, client):
    """The 303 is the whole answer: no portal navigation, no form token, no lead data."""
    _, event, lead = await _portal(browser, client)
    async with SessionLocal.begin() as db:
        await db.execute(
            update(WebSession).values(idle_expires_at=security.now() - timedelta(seconds=1))
        )
    secret = browser.cookies[sessions.SESSION_COOKIE]
    for path in all_pages(event, lead):
        browser.cookies.set(sessions.SESSION_COOKIE, secret, domain=DOMAIN, path="/admin")
        response = await browser.get(path)
        assert response.status_code == 303, path
        assert "portal-nav" not in response.text, path
        assert "csrf_token" not in response.text, path
        assert "Grace" not in response.text and "Hopper" not in response.text, path


async def test_a_stranger_is_never_told_their_session_ended(browser, client):
    """Invariant: a browser that never signed in has no session that could have ended, so no
    portal page may send it to the "Your session ended" note. Pages with no cookie at all
    should land on plain sign-in, as /admin/events does."""
    _, event, lead = await _portal(browser, client)
    browser.cookies.clear()
    told_ended = []
    for path in all_pages(event, lead) + [
        f"/admin/events/{event}/marketo",
        f"/admin/events/{event}/marketo/leads/{lead}",
        f"/admin/leads/{lead}/photo",
    ]:
        response = await browser.get(path)
        assert response.status_code == 303, (path, response.status_code)
        if response.headers["location"] == ENDED:
            told_ended.append(path)
    assert told_ended == [], told_ended


# --- 5. the short time format and the zone in a column header ---------------------------- #


def test_the_short_time_drops_the_year_only_for_the_current_local_year():
    zone = "America/Los_Angeles"
    year = datetime.now(ZoneInfo(zone)).year
    assert _local(None, zone) == ""
    assert _local(datetime(year, 7, 4, 19, 5, tzinfo=UTC), zone) == "Jul 4, 12:05 PM"
    assert _local(datetime(year - 1, 7, 4, 19, 5, tzinfo=UTC), zone) == (
        f"Jul 4, {year - 1}, 12:05 PM"
    )
    # 03:00 UTC on Jan 1 is still Dec 31 of the year before in Los Angeles: the local year
    # decides, never the UTC one.
    assert _local(datetime(year, 1, 1, 3, tzinfo=UTC), zone) == f"Dec 31, {year - 1}, 7:00 PM"


@pytest.mark.parametrize(
    ("hour", "minute", "clock"),
    [(0, 0, "12:00 AM"), (0, 5, "12:05 AM"), (9, 7, "9:07 AM"), (12, 0, "12:00 PM"),
     (13, 30, "1:30 PM"), (23, 59, "11:59 PM")],
)
def test_the_short_time_reads_the_twelve_hour_clock(hour, minute, clock):
    year = datetime.now(UTC).year
    assert _local(datetime(year, 3, 9, hour, minute, tzinfo=UTC), "UTC") == f"Mar 9, {clock}"


@pytest.mark.parametrize(
    ("zone", "place"),
    [
        ("America/Los_Angeles", "Los Angeles time"),
        ("America/Argentina/Buenos_Aires", "Buenos Aires time"),
        ("Asia/Tokyo", "Tokyo time"),
        ("UTC", "UTC"),
        ("Etc/UTC", "UTC"),
        ("Etc/GMT+5", "UTC-05"),  # names no place, and its sign reads backwards
    ],
)
def test_the_column_header_names_the_place_without_a_daylight_abbreviation(zone, place):
    assert _zone_place(zone) == place


def test_every_selectable_zone_gets_a_header_with_no_raw_iana_name():
    from app.web.app import _TIMEZONES

    for zone in _TIMEZONES:
        place = _zone_place(zone)
        assert place and "/" not in place and "_" not in place, (zone, place)


# --- 2./3. Marketo row wording over every recorded combination --------------------------- #

PHASES = (None, "upserted", "complete")
UPSERTS = (None, "created", "updated", "failed")
MEMBERSHIPS = (None, "applied", "already_at_or_past", "failed", "kept")
ENGINEER_WORDS = ("upsert", "membership", "complete", "already_at_or_past", "_", " · ")


def _row(**values):
    base = dict(
        state="synced", attempts=0, phase=None, upsert_outcome=None, upsert_code=None,
        membership_outcome=None, membership_code=None, sent_mode="live",
        kept_member_status=None, sent_member_status=None,
    )
    return SimpleNamespace(**{**base, **values})


def test_every_outcome_reads_in_plain_words_and_shows_a_code_only_on_failure():
    """All the phase, outcome, code, and mode values the table's CHECK constraints allow."""
    for phase, upsert, member, mode, sent in itertools.product(
        PHASES, UPSERTS, MEMBERSHIPS, ("live", "dry_run", None), (None, "Visited Booth")
    ):
        row = _row(
            phase=phase, upsert_outcome=upsert, upsert_code=1006 if upsert else None,
            membership_outcome=member, membership_code=1013 if member else None,
            sent_mode=mode, kept_member_status="Visited Booth - Hot Lead" if member else None,
            sent_member_status=sent,
        )
        text = _outcome(row)
        case = (phase, upsert, member, mode, sent)
        assert text and text[0].isupper(), case
        for word in ENGINEER_WORDS:
            assert word not in text.lower(), (case, text)
        assert ("(Marketo 1006)" in text) == (upsert == "failed"), (case, text)
        assert ("(Marketo 1013)" in text) == (member == "failed"), (case, text)
        assert text.startswith("Dry run, nothing sent") == (mode == "dry_run"), (case, text)


@pytest.mark.parametrize(
    ("values", "text"),
    [
        ({}, "Not sent yet"),
        ({"phase": "upserted", "upsert_outcome": "created"},
         "Added to Marketo; program status not set yet"),
        ({"phase": "complete", "upsert_outcome": "updated",
          "membership_outcome": "already_at_or_past"},
         "Updated in Marketo, already at this program status or further"),
        ({"upsert_outcome": "failed", "upsert_code": 1006},
         "Marketo did not accept the person (Marketo 1006)"),
        ({"upsert_outcome": "failed"}, "Marketo did not accept the person"),
        ({"phase": "upserted", "upsert_outcome": "failed", "upsert_code": 1006},
         "Marketo did not accept the person (Marketo 1006)"),
        ({"phase": "complete", "upsert_outcome": "created", "upsert_code": 1006,
          "membership_outcome": "applied", "membership_code": 1013},
         "Added to Marketo and to the program"),  # a code on a success is not shown
        ({"phase": "complete", "sent_mode": "dry_run"}, "Dry run, nothing sent"),
        ({"phase": "complete", "sent_mode": "dry_run", "upsert_outcome": "created",
          "membership_outcome": "applied"},
         "Dry run, nothing sent. Before that: Added to Marketo and to the program"),
        ({"phase": "complete", "upsert_outcome": "updated", "membership_outcome": "kept",
          "kept_member_status": "Visited Booth - Hot Lead"},
         "Kept at Visited Booth - Hot Lead in Marketo"),
        ({"phase": "complete", "membership_outcome": "kept"},
         "Kept at its program status in Marketo"),
        # A failed update after a kept status is said first: never the kept sentence alone.
        ({"phase": "complete", "upsert_outcome": "failed", "upsert_code": 1003,
          "membership_outcome": "kept", "kept_member_status": "Visited Booth - Hot Lead"},
         "Marketo did not accept the person (Marketo 1003), kept at Visited Booth - Hot Lead "
         "in Marketo"),
        ({"phase": "complete", "sent_mode": "dry_run", "membership_outcome": "kept",
          "kept_member_status": "Visited Booth - Hot Lead"},
         "Dry run, nothing sent. Before that: Kept at Visited Booth - Hot Lead in Marketo"),
        # The row names the status its last membership call sent (P13).
        ({"phase": "complete", "upsert_outcome": "created", "membership_outcome": "applied",
          "sent_member_status": "Visited Booth - Hot Lead"},
         "Added to Marketo and to the program as Visited Booth - Hot Lead"),
        ({"phase": "complete", "upsert_outcome": "updated", "membership_outcome": "applied",
          "sent_member_status": "Visited Booth"},
         "Updated in Marketo, added to the program as Visited Booth"),
        ({"phase": "complete", "membership_outcome": "applied",
          "sent_member_status": "Visited Booth - Hot Lead"},
         "Added to the program as Visited Booth - Hot Lead"),
        ({"phase": "complete", "membership_outcome": "already_at_or_past",
          "sent_member_status": "Visited Booth - Hot Lead"},
         "Marketo skipped Visited Booth - Hot Lead: it says this person is already at that "
         "step or later"),
        ({"phase": "complete", "upsert_outcome": "updated",
          "membership_outcome": "already_at_or_past", "sent_member_status": "Visited Booth"},
         "Updated in Marketo, Marketo skipped Visited Booth: it says this person is already at "
         "that step or later"),
        ({"phase": "complete", "upsert_outcome": "updated", "membership_outcome": "kept",
          "kept_member_status": "Visited Booth - Hot Lead", "sent_member_status": "Visited Booth"},
         "Kept at Visited Booth - Hot Lead in Marketo"),
        ({"phase": "complete", "sent_mode": "dry_run", "upsert_outcome": "created",
          "membership_outcome": "applied", "sent_member_status": "Visited Booth"},
         "Dry run, nothing sent. Before that: Added to Marketo and to the program as Visited "
         "Booth"),
    ],
)
def test_outcome_sentences(values, text):
    assert _outcome(_row(**values)) == text


def test_attempts_show_only_while_a_send_is_being_tried():
    for state, attempts in itertools.product(MARKETO_SYNC_STATES, (0, 1, 5)):
        shown = _attempts(_row(state=state, attempts=attempts))
        trying = state in ("queued", "running", "failed") and attempts > 0
        assert shown == (attempts if trying else None), (state, attempts, shown)


# --- 9. the short Check flag against a changed connection ------------------------------- #


async def test_checked_1_claims_nothing_once_the_marketo_connection_changes(
    browser, marketo_on, stub, monkeypatch
):
    """A passed Check binds to the connection. After the operator points the server at
    another Marketo instance, the same `?checked=1` link must not say the Check passed."""
    _, event_id = await _signed_in(browser, marketo_on, enabled=False)
    path = f"/admin/events/{event_id}/marketo"
    await _sql(
        "UPDATE event SET marketo_program_id = :p, marketo_member_status = :s WHERE id = :id",
        p=PROGRAM, s=STATUS, id=event_id,
    )
    form = await browser.get(path)
    checked = await _post(browser, f"{path}/check", form, expected_revision=_revision(form))
    assert checked.headers["location"] == f"{path}?checked=1#check"
    assert '<p class="status" role="status">Check passed at ' in (
        await browser.get(f"{path}?checked=1")
    ).text

    monkeypatch.setattr(settings, "marketo_base_url", "https://another-mkto.example")
    page = (await browser.get(f"{path}?checked=1")).text
    assert "Check passed" not in page
    assert "does not match the current Marketo connection" in page
    assert not re.search(r'class="status" role="status">[^<]*Check', page)
    assert "Save the program id and the member status above first." not in page



# --- 7. the dropped lookup reason is only the one the footnote repeats ------------------- #


@pytest.mark.parametrize("state", ["done", "no_change"])
@pytest.mark.parametrize("reason", sorted(set(_LOOKUP_REASONS) - {"providers_agree"}))
def test_a_saved_address_keeps_every_reason_but_the_agreement_one(state, reason):
    """Only "the sources agreed" repeats the footnote; any other reason a saved address
    carries is news to the marketer and stays on the card."""
    card = _lookup_card(_view(state, email="a@b.example", written=True, reason=reason))
    assert card["label"] == "Found and saved"
    assert card["reason"] == _LOOKUP_REASONS[reason]
