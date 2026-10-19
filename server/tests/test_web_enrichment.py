"""The portal's email lookup (spec ENR-2): the event form's auto-enrich switch, and the
read-only Work email lookup card on lead detail in every state. The stub provider only; every
address is fictional and nothing leaves the test."""

import html
import re
import uuid

import pytest

from app.config import settings
from app.core import enrichment_jobs
from app.core.enrichment import StubEnrichmentProvider
from tests.helpers import auth, create_event, otp_login
from tests.test_web_auth import ORIGIN, csrf, web_login
from tests.test_web_auth import browser as browser  # noqa: PLC0414 — reused fixture

FORM = {
    "name": "RSAC 2027",
    "starts_at": "2027-05-03",
    "ends_at": "2027-05-05",
    "timezone": "America/Los_Angeles",
    "location": "Moscone",
    "description": "Booth 4",
    "campaign_name": "RSAC-27",
    "leaderboard_enabled": "on",
}
CHECKBOX = 'name="auto_enrich" type="checkbox"'
# The one help sentence for each ENRICHMENT_PROVIDER value: what leaves this server.
HELP = {
    "waterfall": (
        "For new leads without an email, the server sends the first name, last name, and "
        "company to Sumble and Claude (Anthropic), and the job title, city, state, country, "
        "and LinkedIn URL to Claude only, as hints. An email is saved only when both sources "
        "agree. Each lookup is a paid call."
    ),
    "sumble": (
        "For new leads without an email, the server sends the first name, last name, and "
        "company to Sumble."
    ),
    "stub": (
        "For new leads without an email, this server runs a simulated lookup, so nothing is sent."
    ),
    "disabled": "Lookups are off on this server, so nothing is sent.",
}
WRITE_RULE = "Auto-written only when Sumble and Claude independently return the same address."


@pytest.fixture
def enrich_on(monkeypatch):
    monkeypatch.setattr(settings, "enrichment_provider", "stub")
    monkeypatch.setattr(settings, "enrichment_daily_cap", 100)


async def _post(browser, path, page, **data):
    if path.endswith("/new") or path.endswith("/duplicate"):
        data.setdefault("form_token", str(uuid.uuid4()))
    return await browser.post(
        path, headers={"Origin": ORIGIN}, data={"csrf_token": csrf(page), **data}
    )


def _checked(page) -> bool:
    text = page.text
    assert text.count(CHECKBOX) == 1
    return f"{CHECKBOX} checked" in text


# --- the event form ------------------------------------------------------------------------ #


async def test_the_switch_round_trips_on_create_settings_and_duplicate(browser, client):
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    o = auth(tok)
    await web_login(browser, "owner@example.com")
    form = await browser.get("/admin/events/new")
    assert not _checked(form)  # off by default
    assert "Auto-look-up missing work emails" in form.text and 'id="enrich-help"' in form.text
    assert 'aria-describedby="enrich-help"' in form.text

    r = await _post(browser, "/admin/events/new", form, **FORM, auto_enrich="on")
    assert r.status_code == 303, r.text
    event_id = r.headers["location"].split("/admin/events/")[1].split("?")[0]
    assert (await client.get(f"/v1/events/{event_id}", headers=o)).json()["auto_enrich"] is True

    # On -> off -> on through the settings form, each save read back from the API and the page.
    settings_path = f"/admin/events/{event_id}/settings"
    for revision, box in ((1, ""), (2, "on"), (3, "")):
        page = await browser.get(settings_path)
        assert _checked(page) is (box == "")  # the page shows what the last save stored
        r = await _post(
            browser, settings_path, page, expected_revision=str(revision), action="save",
            **{**FORM, "auto_enrich": box},
        )
        assert r.status_code == 303, r.text
        api = (await client.get(f"/v1/events/{event_id}", headers=o)).json()
        assert api["auto_enrich"] is (box == "on")

    # The duplicate form copies the source's switch, and the admin's choice wins.
    source = await create_event(client, tok, name="Source")
    await client.patch(f"/v1/events/{source['id']}", json={"auto_enrich": True}, headers=o)
    dup_path = f"/admin/events/{source['id']}/duplicate"
    page = await browser.get(dup_path)
    assert _checked(page)
    r = await _post(
        browser, dup_path, page, expected_revision="2",
        **{**FORM, "name": "Copy off", "auto_enrich": ""},
    )
    assert r.status_code == 303, r.text
    copy = r.headers["location"].split("/admin/events/")[1].split("?")[0]
    assert (await client.get(f"/v1/events/{copy}", headers=o)).json()["auto_enrich"] is False
    page = await browser.get(dup_path)
    r = await _post(
        browser, dup_path, page, expected_revision="2",
        **{**FORM, "name": "Copy on", "auto_enrich": "on"},
    )
    copy = r.headers["location"].split("/admin/events/")[1].split("?")[0]
    assert (await client.get(f"/v1/events/{copy}", headers=o)).json()["auto_enrich"] is True


async def test_a_conflict_points_at_a_changed_switch(browser, client):
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    ev = await create_event(client, tok)
    await web_login(browser, "owner@example.com")
    path = f"/admin/events/{ev['id']}/settings"
    page = await browser.get(path)
    # A colleague turns it on first; this admin's form still says off.
    await client.patch(f"/v1/events/{ev['id']}", json={"auto_enrich": True}, headers=auth(tok))
    r = await _post(
        browser, path, page, expected_revision="1", action="save",
        **{**FORM, "name": ev["name"], "auto_enrich": ""},
    )
    assert r.status_code == 409
    assert '<div class="differs"><dt>Email lookup</dt><dd>On</dd></div>' in r.text
    assert not _checked(r)  # the admin's entry is kept


@pytest.mark.parametrize("provider", ["disabled", "stub", "waterfall", "sumble"])
async def test_the_help_says_when_nothing_is_sent(browser, client, monkeypatch, provider):
    monkeypatch.setattr(settings, "enrichment_provider", provider)
    await otp_login(client, "owner@example.com")
    await web_login(browser, "owner@example.com")
    text = html.unescape((await browser.get("/admin/events/new")).text)
    shown = re.search(r'<p id="enrich-help" class="field-help">(.*?)</p>', text, re.S)
    assert shown is not None and shown.group(1) == HELP[provider]  # exactly one sentence
    if provider != "waterfall":
        assert "Anthropic" not in shown.group(1)  # only the waterfall sends anything to it
        assert "Claude" not in shown.group(1) and "paid call" not in shown.group(1)
    assert "verif" not in text.lower()


# --- the lead card ------------------------------------------------------------------------- #


class _Live(StubEnrichmentProvider):
    """The stub's answers under a real provider's name: the card must not say Simulated."""

    name = "waterfall"


async def _drain(provider=None):
    provider = provider or StubEnrichmentProvider()
    while (await enrichment_jobs.run_due(provider)).claimed:
        pass


async def _setup(browser, client):
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    o = auth(tok)
    ev = (await create_event(client, tok))["id"]
    r = await client.patch(f"/v1/events/{ev}", json={"auto_enrich": True}, headers=o)
    assert r.status_code == 200 and r.json()["auto_enrich"] is True
    await web_login(browser, "owner@example.com")
    return o, ev


async def _lead(client, o, ev, first, last, company, **fields) -> str:
    key = str(uuid.uuid4())
    body = {
        "client_uuid": key, "captured_at": "2026-05-04T10:00:00-07:00", "source_type": "manual",
        "first_name": first, "last_name": last, "company": company, **fields,
    }
    r = await client.post(
        f"/v1/events/{ev}/leads", json=body, headers={**o, "Idempotency-Key": key}
    )
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _card(page) -> str | None:
    text = html.unescape(page.text)
    if "Work email lookup" not in text:
        return None
    start = text.index('<section class="card" aria-labelledby="lookup-title">')
    return text[start : text.index("</section>", start)]


async def test_every_card_state(browser, client, enrich_on):
    o, ev = await _setup(browser, client)
    leads = {
        "found": await _lead(client, o, ev, "Pat", "Lane", "Fictional Co"),
        "review": await _lead(client, o, ev, "Ada", "Moss", "Review Co"),
        "sumble": await _lead(client, o, ev, "Lee", "Park", "Sumble Co"),
        "conflict": await _lead(client, o, ev, "Kim", "Ruiz", "Conflict Co"),
        "personal": await _lead(client, o, ev, "Joe", "Hart", "Personal Co"),
        "nobody": await _lead(client, o, ev, "Ivy", "Chen", "Nobody Co"),
        "forbidden": await _lead(client, o, ev, "Max", "Ford", "Forbidden Co"),
    }
    # Another lead in the event already holds the address the lookup agrees on.
    await _lead(client, o, ev, "Sam", "Reed", "Clash Co", email="sam.reed@clashco.example")
    leads["in_use"] = await _lead(client, o, ev, "Sam", "Reed", "Clash Co")
    # Queued, the way the ingest left it: the page reads the job without waiting for the worker.
    page = await browser.get(f"/admin/leads/{leads['found']}")
    card = _card(page)
    assert '<span class="chip">Looking up…</span>' in card and "This can take a minute." in card
    assert "Best match" not in card and "Simulated" not in card  # no provider has answered
    await _drain()

    async def card_of(name):
        page = await browser.get(f"/admin/leads/{leads[name]}")
        assert page.status_code == 200
        return _card(page)

    card = await card_of("found")
    assert '<span class="chip ok">Found and saved</span>' in card
    assert "<dt>Best match</dt><dd>pat.lane@fictionalco.example</dd>" in card
    assert "<dt>Confidence</dt><dd>93%</dd>" in card
    assert "<dt>Found by</dt><dd>Sumble and Claude</dd>" in card
    # The footnote says why it was saved; the same reason is not repeated above it (AI-4124).
    assert "Sumble and Claude independently returned the same address." not in card
    assert "<strong>Simulated</strong>" in card and WRITE_RULE in card
    # One name per service on the card: Claude, never Anthropic (AI-4124).
    assert "Nothing was sent to Sumble or Claude." in card and "Anthropic" not in card

    card = await card_of("review")
    assert '<span class="chip review">Needs your review</span>' in card
    assert "<dd>ada.moss@reviewco.example</dd>" in card and "<dd>86%</dd>" in card
    assert "<dt>Found by</dt><dd>Claude</dd>" in card
    assert "The email domain does not match the company. Check it before you use it." in card

    card = await card_of("sumble")
    assert "Needs your review" in card and "<dd>80%</dd>" in card
    assert "<dt>Found by</dt><dd>Sumble</dd>" in card and "Only Sumble found it." in card

    card = await card_of("conflict")
    assert "Needs your review" in card and "<dd>kim.ruiz@conflictco.example</dd>" in card
    assert "kimruiz@conflictco.example" not in card  # only the best candidate is shown
    assert "The sources found different emails." in card

    card = await card_of("in_use")
    assert "Needs your review" in card and "<dd>sam.reed@clashco.example</dd>" in card
    assert "Another lead at this event already has this email." in card

    # A personal address is never shown, nor its confidence or providers.
    page = await browser.get(f"/admin/leads/{leads['personal']}")
    card = _card(page)
    assert '<span class="chip">Not found</span>' in card
    assert "Only a personal email turned up, so it was not added." in card
    assert "gmail" not in page.text and "Best match" not in card and "%" not in card

    card = await card_of("nobody")
    assert '<span class="chip">Not found</span>' in card
    assert "No source found a work email." in card and "Best match" not in card

    card = await card_of("forbidden")
    assert '<span class="chip review">Couldn’t finish</span>' in card
    assert "The lookup service did not answer." in card and "Best match" not in card

    for name in leads:
        assert "verif" not in (await card_of(name)).lower()


async def test_no_card_without_a_lookup_or_for_a_skipped_one(browser, client, enrich_on):
    o, ev = await _setup(browser, client)
    with_email = await _lead(client, o, ev, "Pat", "Lane", "Fictional Co", email="p@x.example")
    no_company = await _lead(client, o, ev, "Ada", "Moss", "")  # skipped: insufficient_input
    await _drain()
    for lead_id in (with_email, no_company):
        page = await browser.get(f"/admin/leads/{lead_id}")
        assert page.status_code == 200 and _card(page) is None


async def test_a_real_provider_is_not_labeled_simulated(browser, client, enrich_on):
    o, ev = await _setup(browser, client)
    lead_id = await _lead(client, o, ev, "Pat", "Lane", "Fictional Co")
    await _drain(_Live())
    card = _card(await browser.get(f"/admin/leads/{lead_id}"))
    assert "Found and saved" in card and "Simulated" not in card


async def test_a_saved_email_changed_later_goes_back_to_review(browser, client, enrich_on):
    o, ev = await _setup(browser, client)
    lead_id = await _lead(client, o, ev, "Pat", "Lane", "Fictional Co")
    await _drain()
    lead = (await client.get(f"/v1/leads/{lead_id}", headers=o)).json()
    assert lead["email"] == "pat.lane@fictionalco.example"
    assert "Found and saved" in _card(await browser.get(f"/admin/leads/{lead_id}"))
    # A rep types another address: the found one is no longer the lead's.
    r = await client.patch(
        f"/v1/leads/{lead_id}",
        json={"expected_updated_at": lead["updated_at"], "email": "pat@elsewhere.example"},
        headers=o,
    )
    assert r.status_code == 200, r.text
    card = _card(await browser.get(f"/admin/leads/{lead_id}"))
    assert "Needs your review" in card and "<dd>pat.lane@fictionalco.example</dd>" in card
    assert "The email was changed later." in card
    # And back: the lead holds the found address again, so it reads as saved.
    lead = r.json()
    r = await client.patch(
        f"/v1/leads/{lead_id}",
        json={"expected_updated_at": lead["updated_at"], "email": "pat.lane@fictionalco.example"},
        headers=o,
    )
    assert r.status_code == 200, r.text
    assert "Found and saved" in _card(await browser.get(f"/admin/leads/{lead_id}"))
