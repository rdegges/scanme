"""List Upload Opt-In in the Marketo push (spec MKT-2 amendment, 2026-10-27).

Only a grant on a consent basis carries the field, as Yes. Every other eligible lead is still
pushed, without it: never No, never blank, because writing the field runs Marketo's opt-in
logic. The CSV keeps its own rule (`export._opt_in`; tests/test_export_golden.py). No test here
reaches Marketo: the pushes go to StubMarketoClient.
"""

import pytest
from sqlalchemy import select

from app.config import settings
from app.core import consent, marketo, marketo_sync
from app.core.marketo import StubMarketoClient, connection_fingerprint
from app.database import SessionLocal
from app.models import Lead, MarketoSync
from app.worker import sweep_marketo_backstop, sweep_marketo_eligibility
from tests.test_marketo_sync import _digest, _event, _lead, _owner, _row, _sql, _state, _synced
from tests.test_web_auth import browser as browser  # noqa: PLC0414 — reused fixture
from tests.test_web_marketo import _signed_in

FIELD = "listUploadOptIn"
# Each row of the consent matrix: the lead's consent columns, its processing hold, and whether
# the push carries the opt-in.
GRANTED_CONSENT = {
    "consent_basis": "consent", "consent_method": "attendee_screen", "consent_decision": "granted",
}
GRANTED_LI = {
    "consent_basis": "legitimate_interest", "consent_method": "attendee_screen",
    "consent_decision": "granted",
}
LEGACY_TOGGLE = {
    "consent_basis": "consent", "consent_method": "legacy_toggle", "consent_decision": "granted",
}
NOT_ASKED_CONSENT = {
    "consent_basis": "consent", "consent_method": "event_default", "consent_decision": "not_asked",
}
NOT_ASKED_LI = {
    "consent_basis": "legitimate_interest", "consent_method": "event_default",
    "consent_decision": "not_asked",
}
DECLINED = {
    "consent_basis": "none", "consent_method": "admin_declined", "consent_decision": "declined",
}


@pytest.fixture
def marketo_on(monkeypatch):
    monkeypatch.setattr(settings, "marketo_provider", "stub")
    monkeypatch.setattr(settings, "marketo_base_url", "https://mkto.example")
    monkeypatch.setattr(settings, "marketo_client_id", "scanme-tests")
    monkeypatch.setattr(settings, "marketo_field_list_upload_opt_in", FIELD)
    return connection_fingerprint(settings)


async def _decided(fp, columns, owner=None, email="pat.lane@example.com"):
    """The lead's processing hold and the payload a push would send."""
    owner = owner or await _owner()
    lead_id = await _lead(await _event(owner, fp), owner, email=email, **columns)
    async with SessionLocal() as db:
        lead = await db.get(Lead, lead_id)
        hold = await consent.processing_hold(db, lead)
    assert consent.marketing_opt_in(lead) is (FIELD in marketo_sync.marketo_payload(lead, {}))
    return hold, marketo_sync.marketo_payload(lead, {})


def _sent(client) -> list[dict]:
    """Every record the worker hands the stub (by email or, once bound, by id), as sent."""
    records: list[dict] = []

    def capture(operation):
        real = getattr(client, operation)

        async def wrapped(batch):
            records.extend(dict(r) for r in batch)
            return await real(batch)

        setattr(client, operation, wrapped)

    capture("upsert_by_email")
    capture("update_by_id")
    return records


async def _push(client):
    async with SessionLocal() as db, db.begin():
        connection = await marketo_sync.register_connection(db)
    return await marketo_sync.sync_marketo_leads(client, connection)


# --- the consent matrix ---------------------------------------------------------------------- #


async def test_granted_on_a_consent_basis_sends_yes(marketo_on):
    hold, payload = await _decided(marketo_on, GRANTED_CONSENT)
    assert hold is None and payload[FIELD] == "Yes"


async def test_granted_on_legitimate_interest_is_pushed_without_the_opt_in(marketo_on):
    hold, payload = await _decided(marketo_on, GRANTED_LI)
    assert hold is None and FIELD not in payload and payload["email"] == "pat.lane@example.com"


async def test_the_legacy_toggle_is_a_grant_on_a_consent_basis_and_sends_yes(marketo_on):
    owner = await _owner()
    hold, payload = await _decided(marketo_on, LEGACY_TOGGLE, owner)
    assert hold is None and payload[FIELD] == "Yes"
    # A row from before migration 0019 reads as the same grant.
    hold, payload = await _decided(
        marketo_on,
        {"consent_basis": "consent", "consent_method": "explicit_toggle",
         "consent_decision": "not_asked"},
        owner,
    )
    assert hold is None and payload[FIELD] == "Yes"


async def test_not_asked_on_a_consent_basis_is_pushed_without_the_opt_in(marketo_on):
    hold, payload = await _decided(marketo_on, NOT_ASKED_CONSENT)
    assert hold is None and FIELD not in payload and payload["email"] == "pat.lane@example.com"


async def test_not_asked_on_legitimate_interest_is_pushed_without_the_opt_in(marketo_on):
    hold, payload = await _decided(marketo_on, NOT_ASKED_LI)
    assert hold is None and FIELD not in payload and payload["email"] == "pat.lane@example.com"


async def test_declined_is_held_and_never_carries_the_opt_in(marketo_on):
    hold, payload = await _decided(marketo_on, DECLINED)
    assert hold == "consent_declined" and FIELD not in payload


async def test_a_pending_lead_never_carries_the_opt_in(marketo_on):
    hold, payload = await _decided(
        marketo_on,
        {"consent_basis": "none", "consent_method": "attendee_screen",
         "consent_decision": "pending"},
    )
    assert hold == "consent_pending" and FIELD not in payload


async def test_with_no_opt_in_field_configured_nobody_carries_it(marketo_on, monkeypatch):
    monkeypatch.setattr(settings, "marketo_field_list_upload_opt_in", " ")
    owner = await _owner()
    lead_id = await _lead(await _event(owner, marketo_on), owner, **GRANTED_CONSENT)
    async with SessionLocal() as db:
        lead = await db.get(Lead, lead_id)
    assert consent.marketing_opt_in(lead)
    assert set(marketo_sync.marketo_payload(lead, {})) == {
        "firstName", "lastName", "email", "company",
    }


# --- what reaches Marketo ------------------------------------------------------------------- #


async def test_only_rows_the_rule_allows_carry_the_opt_in_to_marketo(marketo_on):
    owner = await _owner()
    event_id = await _event(owner, marketo_on)
    matrix = {
        "granted.consent@example.com": (GRANTED_CONSENT, "Yes"),
        "granted.li@example.com": (GRANTED_LI, None),
        "legacy.toggle@example.com": (LEGACY_TOGGLE, "Yes"),
        "not.asked.consent@example.com": (NOT_ASKED_CONSENT, None),
        "not.asked.li@example.com": (NOT_ASKED_LI, None),
        "declined@example.com": (DECLINED, None),
    }
    ids = {
        email: await _lead(event_id, owner, email=email, **columns)
        for email, (columns, _) in matrix.items()
    }
    await sweep_marketo_eligibility({})
    assert await _state(ids["declined@example.com"]) == ("held", "consent_declined")

    client = StubMarketoClient()
    sent = _sent(client)
    run = await _push(client)
    assert (run.claimed, run.synced) == (5, 5)
    by_email = {record["email"]: record for record in sent}
    assert set(by_email) == set(matrix) - {"declined@example.com"}
    for email, record in by_email.items():
        assert record.get(FIELD) == matrix[email][1], email
    # The field is Yes or absent: no record ever carries No or a blank.
    assert {record[FIELD] for record in sent if FIELD in record} == {"Yes"}


async def test_a_lead_synced_with_the_old_yes_is_pushed_once_without_it(marketo_on):
    """Before this rule every eligible lead was sent Yes. Such a row's payload digest no longer
    matches, so it is pushed once more, without the field, and then rests. Marketo keeps the
    Yes it already holds: omitting the field does not undo it. Nothing about the lead changed,
    so the hourly backstop is what finds the row."""
    owner = await _owner()
    lead_id = await _lead(await _event(owner, marketo_on), owner, **NOT_ASKED_LI)
    await sweep_marketo_eligibility({})
    await _synced(lead_id, person=False)
    async with SessionLocal() as db:
        lead = await db.get(Lead, lead_id)
    old = marketo_sync.marketo_payload(lead, {}) | {FIELD: "Yes"}
    await _sql(
        "UPDATE marketo_sync SET sent_payload_digest = :d WHERE lead_id = :id",
        d=marketo_sync.payload_digest(old), id=lead_id,
    )
    await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("synced", None)
    await sweep_marketo_backstop({})
    assert await _state(lead_id) == ("queued", None)

    client = StubMarketoClient()
    sent = _sent(client)
    assert (await _push(client)).synced == 1
    assert len(sent) == 1 and FIELD not in sent[0]
    assert (await _row(lead_id)).sent_payload_digest == await _digest(lead_id)
    await sweep_marketo_backstop({})
    assert await _state(lead_id) == ("synced", None)
    assert (await _push(client)).claimed == 0 and len(sent) == 1


async def test_a_grant_after_the_push_sends_the_opt_in_and_a_decline_sends_nothing(marketo_on):
    owner = await _owner()
    lead_id = await _lead(await _event(owner, marketo_on), owner, **NOT_ASKED_LI)
    await sweep_marketo_eligibility({})
    client = StubMarketoClient()
    sent = _sent(client)
    await _push(client)
    assert len(sent) == 1 and FIELD not in sent[0]

    # The rep's toggle arrives later (a grant on a consent basis): the payload changed.
    columns = ", ".join(f"{k} = :{k}" for k in LEGACY_TOGGLE)
    await _sql(
        f"UPDATE lead SET updated_at = updated_at + interval '1 second', {columns} "
        "WHERE id = :id",
        id=lead_id, **LEGACY_TOGGLE,
    )
    await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("queued", None)
    await _push(client)
    assert len(sent) == 2 and sent[1][FIELD] == "Yes"

    # A decline holds the row and nothing is sent again (MKT-6).
    columns = ", ".join(f"{k} = :{k}" for k in DECLINED)
    await _sql(
        f"UPDATE lead SET updated_at = updated_at + interval '1 second', {columns} "
        "WHERE id = :id",
        id=lead_id, **DECLINED,
    )
    await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("held", "consent_declined")
    assert (await _push(client)).claimed == 0 and len(sent) == 2


# --- the preview ---------------------------------------------------------------------------- #


async def test_the_preview_shows_the_opt_in_only_when_it_would_be_sent(
    browser, marketo_on, monkeypatch
):
    def no_client():
        raise AssertionError("the preview makes no Marketo call")

    monkeypatch.setattr(marketo, "get_marketo_client", no_client)
    owner, event_id = await _signed_in(browser, marketo_on)
    granted = await _lead(event_id, owner, email="granted@example.com", **LEGACY_TOGGLE)
    li = await _lead(event_id, owner, email="li@example.com", **NOT_ASKED_LI)
    await sweep_marketo_eligibility({})
    async with SessionLocal() as db:
        states = dict(
            (await db.execute(select(MarketoSync.lead_id, MarketoSync.state))).all()
        )
    assert states == {granted: "queued", li: "queued"}

    page = await browser.get(f"/admin/events/{event_id}/marketo/leads/{granted}")
    assert page.status_code == 200
    plain, technical = page.text.split("<summary>Technical details</summary>")
    assert "<dt>List upload opt-in</dt><dd>Yes</dd>" in plain
    assert f"<code>{FIELD}</code>" in technical

    page = await browser.get(f"/admin/events/{event_id}/marketo/leads/{li}")
    assert page.status_code == 200
    assert "<dt>Email</dt><dd>li@example.com</dd>" in page.text
    assert "List upload opt-in" not in page.text and FIELD not in page.text
