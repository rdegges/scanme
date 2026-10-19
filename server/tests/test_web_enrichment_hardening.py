"""Hardening for the portal's email lookup (spec ENR-2): the card's mapping from every job state
and reason, the hostile-input and real-provider paths the stub cannot reach, and the event
form's switch through replays, validation failures, and archive. Fictional data only; no
provider leaves the test."""

import html
import uuid

import pytest

from app.config import settings
from app.core import enrichment_jobs
from app.core.enrichment import (
    REASON_CONFLICT,
    REASON_SINGLE,
    Candidate,
    EnrichmentResult,
    StubEnrichmentProvider,
)
from app.schemas import LeadEnrichmentOut
from app.web.app import _LOOKUP_REASONS, _lookup_card, _providers_phrase
from tests.helpers import auth, create_event, otp_login
from tests.test_web_auth import browser as browser  # noqa: PLC0414 — reused fixture
from tests.test_web_auth import web_login
from tests.test_web_enrichment import FORM, _card, _checked, _lead, _post, _setup

CHECK_IT = "Check it before you use it."


@pytest.fixture
def enrich_on(monkeypatch):
    monkeypatch.setattr(settings, "enrichment_provider", "stub")
    monkeypatch.setattr(settings, "enrichment_daily_cap", 100)


class _Fixed(StubEnrichmentProvider):
    """A real-named provider that returns one fixed answer: the shapes the stub never makes."""

    name = "waterfall"

    def __init__(self, result: EnrichmentResult):
        self.result = result

    def enrich(self, query, *, deadline_seconds=0):
        return self.result


async def _drain(provider=None):
    provider = provider or StubEnrichmentProvider()
    while (await enrichment_jobs.run_due(provider)).claimed:
        pass


def _view(state, **kw) -> LeadEnrichmentOut:
    return LeadEnrichmentOut(state=state, **kw)


# --- the pure mapping ---------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("providers", "phrase"),
    [
        ([], None),
        (["", "  "], None),
        (["sumble"], "Sumble"),
        (["claude", "sumble"], "Claude and Sumble"),  # order kept
        ([" Sumble ", "sumble", "CLAUDE", ""], "Sumble and Claude"),  # case and repeats folded
        (["sumble", "claude", "apollo"], "Sumble, Claude and Apollo"),  # an unknown source
    ],
)
def test_providers_phrase(providers, phrase):
    assert _providers_phrase(providers) == phrase


@pytest.mark.parametrize(
    ("confidence", "percent"),
    [
        (None, None),
        (0.0, 0),
        (0.004, 0),
        (0.005, 1),  # half rounds up, not to even
        (0.925, 93),
        (0.999, 100),
        (1.0, 100),
        (1.7, 100),  # a provider's out-of-range number is clamped, never "170%"
        (-0.2, 0),
    ],
)
def test_confidence_is_a_clamped_whole_percent(confidence, percent):
    card = _lookup_card(
        _view("done", email="a@b.example", confidence=confidence, reason="single_provider")
    )
    assert card["percent"] == percent


@pytest.mark.parametrize("view", [None, _view("skipped", reason="insufficient_input")])
def test_no_lookup_and_a_skipped_one_get_no_card(view):
    assert _lookup_card(view) is None


def test_a_state_the_portal_does_not_know_gets_no_card():
    assert _lookup_card(_view("exploded", reason="provider_error")) is None


@pytest.mark.parametrize("state", ["queued", "running"])
@pytest.mark.parametrize(
    ("reason", "text"),
    [
        (None, "This can take a minute."),
        ("provider_error", "This can take a minute."),  # a retry is not a failure yet
        ("daily_cap", _LOOKUP_REASONS["daily_cap"]),
    ],
)
def test_a_waiting_lookup(state, reason, text):
    card = _lookup_card(_view(state, reason=reason))
    assert (card["label"], card["tone"], card["reason"]) == ("Looking up…", "", text)
    assert card["email"] is None and card["percent"] is None and card["providers"] is None


@pytest.mark.parametrize(
    ("state", "reason", "label", "text"),
    [
        ("failed", None, "Couldn’t finish", _LOOKUP_REASONS["provider_error"]),
        ("failed", "some_future_code", "Couldn’t finish", _LOOKUP_REASONS["provider_error"]),
        ("failed", "provider_forbidden", "Couldn’t finish", _LOOKUP_REASONS["provider_forbidden"]),
        ("not_found", None, "Not found", _LOOKUP_REASONS["not_found"]),
        ("not_found", "not_found", "Not found", _LOOKUP_REASONS["not_found"]),
    ],
)
def test_terminal_states_without_an_address(state, reason, label, text):
    card = _lookup_card(_view(state, reason=reason, confidence=0.5, providers=["sumble"]))
    assert (card["label"], card["reason"]) == (label, text)
    assert card["email"] is None and card["percent"] is None and card["providers"] is None


def test_a_hidden_personal_address_leaks_no_confidence_or_source():
    """lead_enrichments still ships the hidden candidate's confidence and providers; the card
    must not show them next to "Not found"."""
    card = _lookup_card(
        _view("done", reason="consumer_mail", confidence=0.93, providers=["sumble", "claude"])
    )
    assert card["label"] == "Not found"
    assert (card["email"], card["percent"], card["providers"]) == (None, None, None)


@pytest.mark.parametrize("state", ["done", "no_change"])
def test_a_written_address_only_reads_as_saved_while_it_is_there(state):
    saved = _lookup_card(
        _view(state, email="a@b.example", written=True, reason="providers_agree", confidence=0.9)
    )
    assert (saved["label"], saved["tone"]) == ("Found and saved", "ok")
    assert saved["reason"] is None  # the approved footnote says it; no near-repeat above it
    # written without an address to show (it was hidden) is not a "saved" claim
    hidden = _lookup_card(_view(state, written=True, reason="consumer_mail"))
    assert hidden["label"] != "Found and saved"


@pytest.mark.parametrize("reason", ["email_present", "rep_edited", "not_primary", "email_in_use"])
def test_a_found_address_that_was_not_written_goes_to_review(reason):
    card = _lookup_card(_view("no_change", email="a@b.example", confidence=0.95, reason=reason))
    assert (card["label"], card["tone"]) == ("Needs your review", "review")
    assert card["email"] == "a@b.example" and card["reason"] == _LOOKUP_REASONS[reason]


def test_every_reason_code_the_jobs_store_has_words():
    """A reason the backend can record must not render as a bare card with no sentence."""
    from app.core import enrichment

    codes = {v for k, v in vars(enrichment).items() if k.startswith("REASON_")}
    codes |= {"email_present", "rep_edited", "not_primary", "email_in_use", "input_changed"}
    codes |= {"daily_cap"}
    assert codes <= set(_LOOKUP_REASONS), codes - set(_LOOKUP_REASONS)


# --- the card through a real provider's answer --------------------------------------------- #


async def test_a_conflict_led_by_a_personal_address_never_asks_to_check_a_hidden_one(
    browser, client, enrich_on
):
    """DEFECT PROOF. The waterfall's decide() returns reason providers_disagree when a personal
    address outranks a work one; lead_enrichments then hides the best (personal) candidate.
    The card must not tell the rep to check an address it does not show."""
    o, ev = await _setup(browser, client)
    lead_id = await _lead(client, o, ev, "Ivy", "Chen", "Acme")
    personal = Candidate("ivy.chen@gmail.com", 0.9, ("sumble",), "vendor", "consumer_mail")
    work = Candidate("ivy.chen@acme.example", 0.5, ("claude",), "found", "known_domain")
    await _drain(
        _Fixed(
            EnrichmentResult(
                decision="conflict", email=personal.email, confidence=0.9,
                candidates=[personal, work], reason=REASON_CONFLICT, provider_version="t",
            )
        )
    )
    page = await browser.get(f"/admin/leads/{lead_id}")
    card = _card(page)
    assert "gmail" not in page.text  # the hiding itself works
    assert CHECK_IT not in card or "Best match" in card, card
    assert "Not found" in card and "Couldn’t finish" not in card, card
    assert "The strongest answer was a personal email, so nothing was added." in card, card


async def test_hostile_provider_text_is_escaped(browser, client, enrich_on):
    o, ev = await _setup(browser, client)
    lead_id = await _lead(client, o, ev, "Pat", "Lane", "Acme")
    hostile = Candidate(
        "pat.lane@acme.example", 0.7, ('<img src=x onerror="alert(1)">',), "found", "known_domain"
    )
    await _drain(
        _Fixed(
            EnrichmentResult(
                decision="single", email=hostile.email, confidence=0.7,
                candidates=[hostile], reason=REASON_SINGLE, provider_version="t",
            )
        )
    )
    page = await browser.get(f"/admin/leads/{lead_id}")
    assert page.status_code == 200
    assert "<img src=x" not in page.text and "&lt;img src=x" in page.text
    card = _card(page)
    assert "Needs your review" in card and "Simulated" not in card and "<dd>70%</dd>" in card


async def test_the_daily_cap_reads_as_waiting(browser, client, enrich_on, monkeypatch):
    """docs/operations.md: the card says "Looking up…" while the cap holds a lookup."""
    monkeypatch.setattr(settings, "enrichment_daily_cap", 0)
    o, ev = await _setup(browser, client)
    lead_id = await _lead(client, o, ev, "Pat", "Lane", "Fictional Co")
    assert (await enrichment_jobs.run_due(StubEnrichmentProvider())).claimed == 1
    card = _card(await browser.get(f"/admin/leads/{lead_id}"))
    assert '<span class="chip">Looking up…</span>' in card
    assert _LOOKUP_REASONS["daily_cap"] in card and "Best match" not in card


async def test_a_retry_waits_and_the_last_attempt_fails(browser, client, enrich_on, monkeypatch):
    o, ev = await _setup(browser, client)
    retried = await _lead(client, o, ev, "Pat", "Lane", "Flaky Co")
    await _drain()  # one attempt; the retry is backed off, so the drain stops
    card = _card(await browser.get(f"/admin/leads/{retried}"))
    assert "Looking up…" in card and "This can take a minute." in card
    assert "did not answer" not in card

    monkeypatch.setattr(settings, "enrichment_max_tries", 1)
    failed = await _lead(client, o, ev, "Ada", "Moss", "Flaky Co")
    await _drain()
    card = _card(await browser.get(f"/admin/leads/{failed}"))
    assert '<span class="chip review">Couldn’t finish</span>' in card
    assert _LOOKUP_REASONS["provider_error"] in card


async def test_a_found_address_under_a_unicode_name_renders(browser, client, enrich_on):
    o, ev = await _setup(browser, client)
    lead_id = await _lead(client, o, ev, "Zoë", "Ñúñez-Łukasz", "Café Ünïcode")
    await _drain()
    page = await browser.get(f"/admin/leads/{lead_id}")
    assert page.status_code == 200 and "Ñúñez-Łukasz" in html.unescape(page.text)
    assert _card(page) is not None


# --- the switch on the event form ---------------------------------------------------------- #


def _event_id(response) -> str:
    return response.headers["location"].split("/admin/events/")[1].split("?")[0]


async def test_a_reused_create_token_with_the_switch_flipped_is_refused(browser, client):
    """The switch is part of the one-shot token's fingerprint: a replay that flips it must not
    land on the first event as if it had been saved with the new value."""
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    await web_login(browser, "owner@example.com")
    form = await browser.get("/admin/events/new")
    token = str(uuid.uuid4())
    first = await _post(
        browser, "/admin/events/new", form, **FORM, auto_enrich="", form_token=token
    )
    assert first.status_code == 303
    again = await _post(
        browser, "/admin/events/new", form, **FORM, auto_enrich="on", form_token=token
    )
    assert again.status_code == 422
    event = (await client.get(f"/v1/events/{_event_id(first)}", headers=auth(tok))).json()
    assert event["auto_enrich"] is False


async def test_a_reused_duplicate_token_with_the_switch_flipped_is_refused(browser, client):
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    source = await create_event(client, tok, name="Source")
    await web_login(browser, "owner@example.com")
    path = f"/admin/events/{source['id']}/duplicate"
    page = await browser.get(path)
    token = str(uuid.uuid4())
    body = {**FORM, "name": "Copy", "expected_revision": "1", "form_token": token}
    first = await _post(browser, path, page, **body, auto_enrich="")
    assert first.status_code == 303
    again = await _post(browser, path, page, **body, auto_enrich="on")
    assert again.status_code == 422
    copy = (await client.get(f"/v1/events/{_event_id(first)}", headers=auth(tok))).json()
    assert copy["auto_enrich"] is False


async def test_archive_and_restore_keep_the_switch(browser, client):
    """The archive and restore buttons post the form without the box; they must not read that
    as "off"."""
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    ev = await create_event(client, tok)
    await client.patch(f"/v1/events/{ev['id']}", json={"auto_enrich": True}, headers=auth(tok))
    await web_login(browser, "owner@example.com")
    path = f"/admin/events/{ev['id']}/settings"
    for revision, action, status in ((2, "archive", "archived"), (3, "restore", "active")):
        page = await browser.get(path)
        r = await _post(browser, path, page, expected_revision=str(revision), action=action)
        assert r.status_code == 303, r.text
        api = (await client.get(f"/v1/events/{ev['id']}", headers=auth(tok))).json()
        assert (api["status"], api["auto_enrich"]) == (status, True)


async def test_a_refused_save_keeps_the_admins_switch_and_stores_nothing(browser, client):
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    ev = await create_event(client, tok)
    await web_login(browser, "owner@example.com")
    path = f"/admin/events/{ev['id']}/settings"
    page = await browser.get(path)
    assert not _checked(page)
    r = await _post(
        browser, path, page, expected_revision="1", action="save",
        **{**FORM, "starts_at": "", "auto_enrich": "on"},
    )
    assert r.status_code == 422
    assert _checked(r)  # the admin's entry is kept for the retry
    api = (await client.get(f"/v1/events/{ev['id']}", headers=auth(tok))).json()
    assert api["auto_enrich"] is False

    form = await browser.get("/admin/events/new")
    r = await _post(
        browser, "/admin/events/new", form, **{**FORM, "starts_at": "", "auto_enrich": "on"}
    )
    assert r.status_code == 422 and _checked(r)
