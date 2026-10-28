"""List Upload Opt-In through the real write paths (spec MKT-2 amendment, 2026-10-27).

tests/test_marketo_opt_in.py pins the rule on rows written with raw column values. This file
drives the paths that actually write consent evidence (the lead create API, the later-screen
PATCH, `record_decision`) and checks what the worker hands Marketo afterwards, plus two
invariants over every consent column combination: the opt-in is only ever `Yes` or absent, and
it is never on a lead the processing hold would stop. No test here reaches Marketo: the pushes
go to StubMarketoClient.
"""

import itertools
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from app.config import settings
from app.core import consent, marketo_sync
from app.core.marketo import StubMarketoClient, connection_fingerprint
from app.database import SessionLocal
from app.models import CONSENT_BASES, CONSENT_DECISIONS, CONSENT_METHODS, CONSENT_MODES, Lead
from app.worker import sweep_marketo_eligibility
from tests.helpers import auth
from tests.test_consent_api import _decision, _notice, _owner, _patch, _post
from tests.test_marketo_opt_in import _push, _sent
from tests.test_marketo_sync import PROGRAM, STATUS, _sql, _state

FIELD = "listUploadOptIn"
# Every stored method, plus the pre-0019 value the CHECK still accepts.
METHODS = (*CONSENT_METHODS, "explicit_toggle")


@pytest.fixture
def marketo_on(monkeypatch):
    monkeypatch.setattr(settings, "marketo_provider", "stub")
    monkeypatch.setattr(settings, "marketo_base_url", "https://mkto.example")
    monkeypatch.setattr(settings, "marketo_client_id", "scanme-tests")
    monkeypatch.setattr(settings, "marketo_field_list_upload_opt_in", FIELD)
    return connection_fingerprint(settings)


async def _enable(event_id, fp):
    """Turn the Marketo push on for an API-created event, as a stored Check would."""
    await _sql(
        "UPDATE event SET marketo_enabled = true, marketo_program_id = :p, "
        "marketo_member_status = :s, marketo_checked_at = now(), marketo_check_digest = :d "
        "WHERE id = :id",
        p=PROGRAM, s=STATUS, d=marketo_sync.check_digest(fp, PROGRAM, STATUS),
        id=uuid.UUID(str(event_id)),
    )


def _by_email(sent) -> dict[str, dict]:
    return {record["email"]: record for record in sent}


# --- invariants over every consent column combination --------------------------------------- #


def _combos():
    return itertools.product(METHODS, CONSENT_DECISIONS, CONSENT_BASES)


def test_the_payload_carries_yes_or_nothing_for_every_consent_combination(monkeypatch):
    """Never `No`, never a blank, and present exactly when `marketing_opt_in` says so."""
    monkeypatch.setattr(settings, "marketo_field_list_upload_opt_in", FIELD)
    seen = set()
    for method, decision, basis in _combos():
        lead = Lead(
            email="pat.lane@example.com", first_name="Pat", last_name="Lane",
            company="Fictional Co", consent_method=method, consent_decision=decision,
            consent_basis=basis,
        )
        payload = marketo_sync.marketo_payload(lead, {})
        assert payload.get(FIELD, "Yes") == "Yes", (method, decision, basis)
        assert (FIELD in payload) is consent.marketing_opt_in(lead), (method, decision, basis)
        seen.add(FIELD in payload)
    assert seen == {True, False}  # the matrix exercises both outcomes


def test_the_rule_is_exactly_an_effective_grant_on_a_consent_basis():
    allowed = set()
    for method, decision, basis in _combos():
        lead = SimpleNamespace(consent_method=method, consent_decision=decision,
                               consent_basis=basis)
        if consent.marketing_opt_in(lead):
            allowed.add((method, decision, basis))
    # Any method that stored a grant, plus the pre-0019 pair that reads as one; never a
    # legitimate-interest or basis-less grant, and never pending, not_asked, or declined.
    expected = {(m, "granted", "consent") for m in METHODS} | {
        ("explicit_toggle", "not_asked", "consent")
    }
    assert allowed == expected


def test_a_lead_the_rule_sends_yes_for_is_never_held_unless_its_group_declined():
    """The opt-in rule is stricter than the processing hold: anything it accepts is
    processable on its own evidence. A decline elsewhere in the same-email group still holds
    it, so the push never sends Yes for a lead in a declined group either."""
    for (method, decision, basis), mode in itertools.product(_combos(), CONSENT_MODES):
        lead = SimpleNamespace(id=uuid.uuid4(), consent_method=method,
                               consent_decision=decision, consent_basis=basis)
        if not consent.marketing_opt_in(lead):
            continue
        assert consent._hold(lead, mode, set()) is None, (method, decision, basis, mode)
        assert consent._hold(lead, mode, {uuid.uuid4()}) == "consent_declined_group"


# --- the lead create API -------------------------------------------------------------------- #


async def test_the_reps_toggle_at_capture_sends_yes_and_an_untoggled_capture_does_not(
    client, marketo_on
):
    tok, _, ev = await _owner(client)
    await _enable(ev, marketo_on)
    toggled = await _post(client, tok, ev, email="toggled@example.com", opted_in=True)
    plain = await _post(client, tok, ev, email="plain@example.com")
    # The rep asserted consent; the other lead rides on the event's legitimate interest.
    assert (toggled["consent_method"], toggled["consent_basis"]) == ("legacy_toggle", "consent")
    assert (plain["consent_method"], plain["consent_basis"]) == (
        "event_default", "legitimate_interest",
    )
    await sweep_marketo_eligibility({})
    client_ = StubMarketoClient()
    sent = _sent(client_)
    assert (await _push(client_)).synced == 2
    by_email = _by_email(sent)
    assert by_email["toggled@example.com"][FIELD] == "Yes"
    assert FIELD not in by_email["plain@example.com"]


async def test_a_capture_that_names_the_consent_basis_but_was_never_asked_has_no_opt_in(
    client, marketo_on
):
    """`consent_basis: consent` on the capture is the event's lawful basis, not a decision:
    the lead is pushed, without the field."""
    tok, _, ev = await _owner(client)
    await _enable(ev, marketo_on)
    lead = await _post(client, tok, ev, email="basis.only@example.com", consent_basis="consent")
    assert (lead["consent_basis"], lead["consent_decision"]) == ("consent", "not_asked")
    await sweep_marketo_eligibility({})
    client_ = StubMarketoClient()
    sent = _sent(client_)
    assert (await _push(client_)).synced == 1
    assert sent[0]["email"] == "basis.only@example.com" and FIELD not in sent[0]


async def test_attendee_screen_captures_send_yes_only_for_a_complete_grant(client, marketo_on):
    tok, owner, ev = await _owner(client)
    notice = await _notice(owner)
    detail = (await client.get(f"/v1/events/{ev}", headers=auth(tok))).json()
    r = await client.patch(
        f"/v1/events/{ev}",
        json={"consent_mode": "attendee_opt_in", "consent_notice_ids": [str(notice.id)],
              "expected_revision": detail["configuration_revision"]},
        headers=auth(tok),
    )
    assert r.status_code == 200, r.text
    await _enable(ev, marketo_on)
    granted = await _post(client, tok, ev, email="granted@example.com",
                          consent=_decision("granted", notice.id))
    # A grant without a notice is stored as pending with a warning (CON-3).
    incomplete = await _post(client, tok, ev, email="incomplete@example.com",
                             consent=_decision("granted"))
    # The rep's toggle on an attendee consent event is pending, never a grant.
    toggled = await _post(client, tok, ev, email="toggled@example.com", opted_in=True)
    assert incomplete["consent_decision"] == "pending"
    assert toggled["consent_decision"] == "pending"

    await sweep_marketo_eligibility({})
    assert await _state(uuid.UUID(incomplete["id"])) == ("held", "consent_pending")
    assert await _state(uuid.UUID(toggled["id"])) == ("held", "consent_pending")
    client_ = StubMarketoClient()
    sent = _sent(client_)
    assert (await _push(client_)).synced == 1
    assert [(r["email"], r[FIELD]) for r in sent] == [("granted@example.com", "Yes")]
    assert granted["consent_method"] == "attendee_screen"


# --- a later decision ----------------------------------------------------------------------- #


async def test_a_later_screen_grant_queues_the_lead_again_and_the_next_push_sends_yes(
    client, marketo_on
):
    """The real write path: PATCH -> record_decision sets the consent basis and marks the row
    for re-evaluation, and the next sweep sees a different payload."""
    tok, owner, ev = await _owner(client)
    notice = await _notice(owner)
    await _enable(ev, marketo_on)
    lead = await _post(client, tok, ev, email="later@example.com")
    lead_id = uuid.UUID(lead["id"])
    await sweep_marketo_eligibility({})
    client_ = StubMarketoClient()
    sent = _sent(client_)
    assert (await _push(client_)).synced == 1
    assert FIELD not in sent[0]
    assert await _state(lead_id) == ("synced", None)

    out = await _patch(client, tok, lead["id"],
                       {"consent": _decision("granted", notice.id, origin="later_screen")})
    assert (out["consent_decision"], out["consent_basis"]) == ("granted", "consent")
    await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("queued", None)
    assert (await _push(client_)).synced == 1
    assert len(sent) == 2 and sent[1][FIELD] == "Yes"

    # A replay of the same grant changes nothing, so nothing is sent again.
    await _patch(client, tok, lead["id"],
                 {"consent": _decision("granted", notice.id, origin="later_screen")})
    await sweep_marketo_eligibility({})
    assert await _state(lead_id) == ("synced", None)
    assert (await _push(client_)).claimed == 0 and len(sent) == 2


async def test_a_decline_after_a_yes_holds_the_lead_and_sends_nothing(client, marketo_on):
    tok, owner, ev = await _owner(client)
    notice = await _notice(owner)
    await _enable(ev, marketo_on)
    lead = await _post(client, tok, ev, email="regret@example.com", opted_in=True)
    await sweep_marketo_eligibility({})
    client_ = StubMarketoClient()
    sent = _sent(client_)
    await _push(client_)
    assert [r[FIELD] for r in sent] == ["Yes"]

    async with SessionLocal() as db, db.begin():
        await consent.record_decision(
            db, actor=owner, request_id="t", lead_id=uuid.UUID(lead["id"]),
            decision="declined", method="admin_declined", notice_id=notice.id,
            decided_at=datetime(2026, 5, 4, 18, 0, tzinfo=UTC),
        )
    await sweep_marketo_eligibility({})
    assert await _state(uuid.UUID(lead["id"])) == ("held", "consent_declined")
    assert (await _push(client_)).claimed == 0 and len(sent) == 1
