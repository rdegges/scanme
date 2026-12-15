"""Each lead syncs at its own member status, and hot leads get the event's hot status (spec
MKT-4 amendment, BDFL M11).

A membership-only run compares the status a lead should have with the one its last membership
call sent, in the same program: a different one needs a call, the same one needs none, whatever
the config generation says. A lead that is no longer hot keeps the hot status Marketo applied
(`kept_member_status`): a status is never lowered. A run that upserts always sends membership,
a kept row's with the status it keeps. Membership calls are grouped by status. With no
hot status, everything is as before. The statuses are compared by name, never by step: the
real Events channel has "Visited Booth" and "Visited Booth - Hot Lead" at the same step.
Every run goes through the stub; nothing reaches Marketo.
"""

import hashlib
import json

import pytest

from app.config import settings
from app.core import marketo_sync
from app.core.marketo import MarketoError, MembershipResult, StubMarketoClient, UpsertResult
from app.database import SessionLocal
from app.deps import CurrentUser
from app.models import Event, Lead
from app.web.app import _outcome
from app.worker import sweep_marketo_backstop, sweep_marketo_eligibility
from tests.test_marketo_sync import PROGRAM, STATUS, _edit, _event, _lead, _owner, _row, _sql
from tests.test_marketo_worker import _run

HOT = "Visited Booth - Hot Lead"  # the stub channel's: the same step (30) as STATUS
NOTES_FIELD = "Conference_Notes__c"
STATUS_1025 = "Marketo 1025: program status not found"


@pytest.fixture
def stub(monkeypatch):
    monkeypatch.setattr(settings, "marketo_provider", "stub")
    monkeypatch.setattr(settings, "marketo_base_url", "https://mkto.example")
    monkeypatch.setattr(settings, "marketo_client_id", "scanme-tests")
    client = StubMarketoClient()
    client.sent = []  # (status, Marketo lead ids) of every membership call
    real = client.set_program_status

    async def recorded(program_id, status_name, lead_ids):
        client.sent.append((status_name, list(lead_ids)))
        return await real(program_id, status_name, lead_ids)

    client.set_program_status = recorded
    return client


@pytest.fixture(params=["notes", "no_notes"])
def notes(request, monkeypatch) -> bool:
    """With the Conference Notes field, a hot flag change is a payload change ("Hot lead:
    yes"), so a full run; without it, only the status can change."""
    on = request.param == "notes"
    monkeypatch.setattr(settings, "marketo_field_conference_notes", NOTES_FIELD if on else "")
    return on


async def _hot_event(owner, fp, hot=HOT):
    event_id = await _event(owner, fp)
    async with SessionLocal() as db:  # one program per event: a test's second event has its own
        program = (await db.get(Event, event_id)).marketo_program_id
    await _sql(
        "UPDATE event SET marketo_hot_member_status = :hot, marketo_check_digest = :d "
        "WHERE id = :id",
        id=event_id, hot=hot, d=marketo_sync.check_digest(fp, program, STATUS, hot),
    )
    return event_id


async def _tick(stub):
    await sweep_marketo_eligibility({})
    return await _run(stub)


async def _synced_lead(stub, event_id, owner, email="pat.lane@example.com", **lead):
    lead_id = await _lead(event_id, owner, email=email, **lead)
    await _tick(stub)
    row = await _row(lead_id)
    assert (row.state, row.phase) == ("synced", "complete")
    return lead_id


async def _marketo_status(stub, lead_id) -> str | None:
    async with SessionLocal() as db:
        email = (await db.get(Lead, lead_id)).email
    (marketo_id,) = [i for i, p in stub.people.items() if p["email"] == email.lower()]
    return stub.memberships.get((PROGRAM, marketo_id))


# --- the digest ------------------------------------------------------------------------------ #


def test_no_hot_status_adds_nothing_to_the_check_digest():
    # Before the field rule, no hot status kept the text byte identical; since it, every
    # digest also binds the field names (test_marketo_field_check), so none matches `old`.
    old = hashlib.sha256(f"fp\n{PROGRAM}\n{STATUS}".encode()).hexdigest()
    plain = marketo_sync.check_digest("fp", PROGRAM, STATUS)
    assert marketo_sync.check_digest("fp", PROGRAM, STATUS, None) == plain != old
    assert marketo_sync.check_digest("fp", PROGRAM, STATUS, HOT) != plain
    # The exact text, so a change to it (which makes every stored Check stale) goes red.
    fields = json.dumps(marketo_sync.custom_fields())
    assert plain == hashlib.sha256(
        f"fp\n{PROGRAM}\n{STATUS}\nfields{fields}".encode()
    ).hexdigest()
    assert marketo_sync.check_digest("fp", PROGRAM, STATUS, HOT) == hashlib.sha256(
        f"fp\n{PROGRAM}\n{STATUS}\n{HOT}\nfields{fields}".encode()
    ).hexdigest()
    assert marketo_sync.check_digest("fp", PROGRAM, STATUS, HOT) != marketo_sync.check_digest(
        "fp", PROGRAM, STATUS, "Booked Demo"
    )


async def test_a_stored_check_stays_valid_and_a_hot_status_needs_a_new_one(stub):
    owner = await _owner()
    event_id = await _event(owner, stub.fingerprint)  # stored with the digest from before
    async with SessionLocal() as db:
        event = await db.get(Event, event_id)
    assert marketo_sync.event_live(event, stub.fingerprint)
    assert marketo_sync.check_current(event)
    await _sql("UPDATE event SET marketo_hot_member_status = :hot WHERE id = :id",
               id=event_id, hot=HOT)
    async with SessionLocal() as db:
        event = await db.get(Event, event_id)
    assert not marketo_sync.event_live(event, stub.fingerprint)
    assert not marketo_sync.check_current(event)


async def test_check_binds_the_hot_status_it_read(stub):
    owner = await _owner()
    event_id = await _event(owner, stub.fingerprint)
    await _sql(
        "UPDATE event SET marketo_hot_member_status = :hot, marketo_check_digest = NULL, "
        "marketo_enabled = false WHERE id = :id",
        id=event_id, hot=HOT,
    )
    await marketo_sync.check_event(
        stub, actor=CurrentUser(id=owner, role="owner"), request_id="t", event_id=event_id
    )
    async with SessionLocal() as db:
        event = await db.get(Event, event_id)
    assert event.marketo_check_digest == marketo_sync.check_digest(
        stub.fingerprint, PROGRAM, STATUS, HOT
    )
    assert marketo_sync.check_current(event)


@pytest.mark.parametrize("hot", ["Visited the Booth", "Attended On-demand"])
async def test_check_fails_for_a_hot_status_the_channel_does_not_have(stub, hot):
    """Not a status of the program's channel (a typo, or another channel's status): the
    Check fails with no other call and stores nothing."""
    owner = await _owner()
    event_id = await _event(owner, stub.fingerprint)
    await _sql(
        "UPDATE event SET marketo_hot_member_status = :hot, marketo_check_digest = NULL, "
        "marketo_checked_at = NULL, marketo_enabled = false WHERE id = :id",
        id=event_id, hot=hot,
    )
    with pytest.raises(MarketoError) as raised:
        await marketo_sync.check_event(
            stub, actor=CurrentUser(id=owner, role="owner"), request_id="t", event_id=event_id
        )
    assert raised.value.code == "status_not_found"
    assert stub.calls == ["check"]
    async with SessionLocal() as db:
        event = await db.get(Event, event_id)
    assert (event.marketo_checked_at, event.marketo_check_digest) == (None, None)


async def test_a_hot_status_changed_during_check_stores_nothing(stub):
    owner = await _owner()
    event_id = await _event(owner, stub.fingerprint)
    real = stub.check

    async def check_then_change(program_id, status_name):
        result = await real(program_id, status_name)
        await _sql("UPDATE event SET marketo_hot_member_status = :hot WHERE id = :id",
                   id=event_id, hot=HOT)
        return result

    stub.check = check_then_change
    with pytest.raises(marketo_sync.MarketoCheckStale):
        await marketo_sync.check_event(
            stub, actor=CurrentUser(id=owner, role="owner"), request_id="t", event_id=event_id
        )


# --- the pure rule --------------------------------------------------------------------------- #


class _Lead:
    def __init__(self, hot):
        self.hot_flag = hot


class _Ev:
    def __init__(self, hot=HOT, program=PROGRAM, generation=1, dry=False):
        self.marketo_member_status, self.marketo_hot_member_status = STATUS, hot
        self.marketo_program_id, self.marketo_config_generation = program, generation
        self.marketo_dry_run = dry


class _Row:
    def __init__(self, **kw):
        defaults = {
            "phase": "complete", "sent_mode": "live", "sent_payload_digest": "d",
            "person_id": object(), "target_generation": 1, "sent_program_id": PROGRAM,
            "sent_member_status": STATUS, "kept_member_status": None,
            "membership_outcome": "applied",
        }
        self.__dict__.update(defaults | kw)


@pytest.mark.parametrize(
    ("row", "hot_lead", "event", "expected"),
    [
        ({}, False, {}, None),
        ({}, True, {}, "membership"),
        ({"person_id": None}, True, {}, "full"),
        ({"sent_member_status": HOT, "kept_member_status": HOT}, True, {}, None),
        ({"sent_member_status": HOT, "kept_member_status": HOT}, False, {}, "record"),
        ({"sent_member_status": HOT, "kept_member_status": HOT, "membership_outcome": "kept"},
         False, {}, None),
        ({"sent_member_status": HOT, "kept_member_status": HOT, "membership_outcome": "kept"},
         False, {"generation": 2}, "record"),
        ({}, False, {"generation": 2}, "record"),
        ({}, True, {"generation": 2}, "membership"),
        ({"sent_member_status": HOT, "kept_member_status": HOT}, False,
         {"program": PROGRAM + 1, "generation": 2}, "membership"),
        ({}, True, {"hot": None}, None),
        ({"sent_member_status": None}, True, {}, None),
        ({"sent_member_status": None}, False, {"generation": 2}, "membership"),
        ({"phase": "upserted", "sent_member_status": HOT, "kept_member_status": HOT}, False,
         {}, "membership"),
        ({"phase": "upserted"}, True, {}, "membership"),
        ({"sent_payload_digest": "before"}, True, {}, "full"),
        ({"sent_mode": "dry_run"}, True, {}, "full"),
        ({}, True, {"dry": True}, None),
        ({"sent_member_status": HOT, "sent_program_id": None}, False, {}, None),
        ({"sent_member_status": HOT}, False, {}, "membership"),
        ({"sent_member_status": HOT, "kept_member_status": HOT}, False, {"hot": "Booked Demo"},
         "record"),
        ({"sent_member_status": HOT, "kept_member_status": HOT}, False, {"hot": None},
         "record"),
    ],
    ids=[
        "same_status", "hot_after_sync", "hot_after_sync_unbound", "hot_stays_hot",
        "unhot_is_kept", "kept_stays_kept", "kept_at_a_new_generation", "new_generation_same",
        "new_generation_hot", "new_program_is_not_kept", "no_hot_status_is_as_before",
        "nothing_on_record_is_as_before", "nothing_on_record_new_generation",
        "upserted_resume_kept_sends", "upserted_resume_hot", "payload_changed", "dry_run_to_live",
        "dry_mode_sends_nothing", "no_call_on_record_is_as_before",
        "hot_answered_1037_is_not_kept", "kept_through_a_renamed_hot_status",
        "kept_through_a_cleared_hot_status",
    ],
)
def test_lead_run_kind_table(row, hot_lead, event, expected):
    kind = marketo_sync.lead_run_kind(_Row(**row), _Lead(hot_lead), _Ev(**event), "d")
    assert kind == expected


def test_member_status_compares_names_not_steps():
    """Two statuses at one step are two statuses: a hot lead moves to the hot one, and a lead
    no longer hot keeps it; neither is "already at or past" the other here."""
    kept = _Row(sent_member_status=HOT, kept_member_status=HOT)
    assert marketo_sync.member_status(_Row(), _Lead(True), _Ev()) == HOT
    assert marketo_sync.member_status(kept, _Lead(False), _Ev()) is None
    assert marketo_sync.member_status(kept, _Lead(True), _Ev()) == HOT
    # The hot status is the event's status too: nothing to keep.
    assert marketo_sync.member_status(kept, _Lead(False), _Ev(hot=STATUS)) == STATUS
    # Another program: what the old one has is not kept in the new one.
    assert marketo_sync.member_status(kept, _Lead(False), _Ev(program=PROGRAM + 1)) == STATUS
    # A hot status Marketo answered with 1037 is not kept: it never applied it.
    assert marketo_sync.member_status(_Row(sent_member_status=HOT), _Lead(False), _Ev()) == (
        STATUS
    )
    # The status kept outlives a renamed or cleared hot status; a still-hot lead moves on.
    for hot in ("Booked Demo", None):
        assert marketo_sync.member_status(kept, _Lead(False), _Ev(hot=hot)) is None
    assert marketo_sync.member_status(kept, _Lead(True), _Ev(hot="Booked Demo")) == (
        "Booked Demo"
    )
    # A kept row's call carries the status it keeps.
    assert marketo_sync.call_status(kept, _Lead(False), _Ev()) == HOT


# --- through the worker ---------------------------------------------------------------------- #


async def test_a_hot_lead_syncs_at_the_hot_status(stub, notes):
    owner = await _owner()
    event_id = await _hot_event(owner, stub.fingerprint)
    hot = await _synced_lead(stub, event_id, owner, "hot@example.com", hot_flag=True)
    cold = await _synced_lead(stub, event_id, owner, "cold@example.com")
    assert await _marketo_status(stub, hot) == HOT
    assert await _marketo_status(stub, cold) == STATUS
    row = await _row(hot)
    assert (row.sent_program_id, row.sent_member_status, row.membership_outcome) == (
        PROGRAM, HOT, "applied",
    )
    assert (await _row(cold)).sent_member_status == STATUS


async def test_no_hot_status_syncs_a_hot_lead_at_the_event_status(stub):
    owner = await _owner()
    event_id = await _event(owner, stub.fingerprint)
    lead_id = await _synced_lead(stub, event_id, owner, hot_flag=True)
    assert stub.sent == [(STATUS, [1])]
    assert (await _row(lead_id)).sent_member_status == STATUS


async def test_hot_after_sync_upgrades_the_membership(stub, notes):
    owner = await _owner()
    event_id = await _hot_event(owner, stub.fingerprint)
    lead_id = await _synced_lead(stub, event_id, owner)
    stub.calls.clear()
    stub.sent.clear()
    await _edit(lead_id, hot_flag=True)
    await _tick(stub)
    # Without the notes field, the payload is the one sent: a membership-only upgrade.
    upsert = ["update_by_id"] if notes else []
    assert stub.calls == ["lookup", *upsert, "set_program_status"]
    assert stub.sent == [(HOT, [1])]
    assert await _marketo_status(stub, lead_id) == HOT
    row = await _row(lead_id)
    assert (row.state, row.sent_member_status, row.membership_outcome) == (
        "synced", HOT, "applied",
    )


async def test_unhot_after_sync_keeps_the_hot_status(stub, notes):
    """Without the notes field only the status could change, and it is kept: no call. With
    it, the upsert drops "Hot lead: yes", and the full run sends membership as every full
    run does, with the status kept: Marketo answers 1037, and nothing is lowered."""
    owner = await _owner()
    event_id = await _hot_event(owner, stub.fingerprint)
    lead_id = await _synced_lead(stub, event_id, owner, hot_flag=True)
    stub.calls.clear()
    stub.sent.clear()
    await _edit(lead_id, hot_flag=False)
    await _tick(stub)
    assert stub.calls == (["lookup", "update_by_id", "set_program_status"] if notes else [])
    assert stub.sent == ([(HOT, [1])] if notes else [])
    assert await _marketo_status(stub, lead_id) == HOT
    row = await _row(lead_id)
    assert (row.state, row.phase, row.membership_outcome, row.sent_member_status) == (
        "synced", "complete", "kept", HOT,
    )
    assert row.kept_member_status == HOT
    assert _outcome(row) == f"Kept at {HOT} in Marketo"
    # Nothing more to do: the backstop finds the row as it is, and no run sends anything.
    stub.calls.clear()
    await sweep_marketo_backstop({})
    await _run(stub)
    assert stub.calls == []
    assert (await _row(lead_id)).state == "synced"
    # Hot again: the status sent is the lead's, so no membership-only run. A full run (the
    # notes changed) still sends its membership, as it always has: Marketo answers 1037.
    stub.sent.clear()
    await _edit(lead_id, hot_flag=True)
    await _tick(stub)
    assert stub.calls == (["lookup", "update_by_id", "set_program_status"] if notes else [])
    assert stub.sent == ([(HOT, [1])] if notes else [])


async def test_an_ordinary_edit_of_a_kept_lead_keeps_the_hot_status(stub):
    owner = await _owner()
    event_id = await _hot_event(owner, stub.fingerprint)
    lead_id = await _synced_lead(stub, event_id, owner, hot_flag=True)
    await _edit(lead_id, hot_flag=False)
    await _tick(stub)
    stub.calls.clear()
    await _edit(lead_id, company="Renamed Co")
    await _tick(stub)
    # The full run sends membership with the status kept, never the event's status.
    assert stub.calls == ["lookup", "update_by_id", "set_program_status"]
    assert stub.sent == [(HOT, [1]), (HOT, [1])]
    assert await _marketo_status(stub, lead_id) == HOT
    assert (await _row(lead_id)).membership_outcome == "kept"


async def test_a_mixed_batch_sends_one_request_per_status_the_event_status_first(stub, notes):
    owner = await _owner()
    event_id = await _hot_event(owner, stub.fingerprint)
    await _lead(event_id, owner, email="hot.one@example.com", hot_flag=True)
    await _lead(event_id, owner, email="cold.one@example.com")
    await _lead(event_id, owner, email="hot.two@example.com", hot_flag=True)
    await _tick(stub)
    assert [status for status, _ in stub.sent] == [STATUS, HOT]
    assert sorted(len(ids) for _, ids in stub.sent) == [1, 2]
    assert stub.calls.count("set_program_status") == 2


async def test_a_new_generation_with_the_same_status_makes_no_call(stub):
    """Off and on again (a new config generation): the status sent is still the event's, so
    the rows record the new generation with no call, and stay quiet after."""
    owner = await _owner()
    event_id = await _hot_event(owner, stub.fingerprint)
    cold = await _synced_lead(stub, event_id, owner, "cold@example.com")
    hot = await _synced_lead(stub, event_id, owner, "hot@example.com", hot_flag=True)
    await _sql(
        "UPDATE event SET marketo_config_generation = marketo_config_generation + 1 "
        "WHERE id = :id", id=event_id,
    )
    stub.calls.clear()
    await _tick(stub)
    assert stub.calls == []
    for lead_id in (cold, hot):
        row = await _row(lead_id)
        assert (row.state, row.target_generation, row.attempts) == ("synced", 2, 0)
    await sweep_marketo_eligibility({})
    assert [(await _row(x)).state for x in (cold, hot)] == ["synced", "synced"]
    assert stub.calls == []


async def test_a_new_hot_status_upgrades_only_the_hot_leads(stub):
    owner = await _owner()
    event_id = await _event(owner, stub.fingerprint)
    cold = await _synced_lead(stub, event_id, owner, "cold@example.com")
    hot = await _synced_lead(stub, event_id, owner, "hot@example.com", hot_flag=True)
    await _sql(
        "UPDATE event SET marketo_hot_member_status = :hot, marketo_check_digest = :d, "
        "marketo_config_generation = marketo_config_generation + 1 WHERE id = :id",
        id=event_id, hot=HOT, d=marketo_sync.check_digest(stub.fingerprint, PROGRAM, STATUS, HOT),
    )
    stub.calls.clear()
    stub.sent.clear()
    await _tick(stub)
    assert stub.calls == ["lookup", "set_program_status"]
    assert stub.sent == [(HOT, [2])]
    assert await _marketo_status(stub, hot) == HOT
    assert await _marketo_status(stub, cold) == STATUS


async def test_a_new_program_sends_the_status_again_even_for_a_lead_no_longer_hot(stub):
    owner = await _owner()
    event_id = await _hot_event(owner, stub.fingerprint)
    lead_id = await _synced_lead(stub, event_id, owner, hot_flag=True)
    await _edit(lead_id, hot_flag=False)
    await _tick(stub)
    other = PROGRAM + 7
    await _sql(
        "UPDATE event SET marketo_program_id = :p, marketo_check_digest = :d, "
        "marketo_config_generation = marketo_config_generation + 1 WHERE id = :id",
        id=event_id, p=other, d=marketo_sync.check_digest(stub.fingerprint, other, STATUS, HOT),
    )
    stub.sent.clear()
    await _tick(stub)
    assert stub.sent == [(STATUS, [1])]  # nothing to keep in a program it was never in
    row = await _row(lead_id)
    assert (row.sent_program_id, row.sent_member_status, row.membership_outcome) == (
        other, STATUS, "applied",
    )


async def test_a_same_step_move_marketo_skips_is_recorded_and_not_sent_again(stub):
    """Whether Marketo moves a person between two statuses of one step is not known. If it
    answers 1037 (already at or past), the row records Marketo's answer and the status it
    asked for, and the status is not sent again."""
    owner = await _owner()
    event_id = await _hot_event(owner, stub.fingerprint)
    lead_id = await _synced_lead(stub, event_id, owner)
    real = stub.set_program_status

    async def skip_lateral(program_id, status_name, lead_ids):
        if status_name == HOT:
            stub.calls.append("set_program_status")
            return [
                MembershipResult(lead_id=i, status="already_at_or_past", code="1037")
                for i in lead_ids
            ]
        return await real(program_id, status_name, lead_ids)

    stub.set_program_status = skip_lateral
    await _edit(lead_id, hot_flag=True)
    await _tick(stub)
    row = await _row(lead_id)
    assert (row.state, row.membership_outcome, row.membership_code, row.sent_member_status) == (
        "synced", "already_at_or_past", 1037, HOT,
    )
    stub.calls.clear()
    await sweep_marketo_backstop({})
    await _run(stub)
    assert stub.calls == []


async def test_a_person_found_by_email_again_gets_the_kept_status_sent(stub, monkeypatch):
    """Marketo no longer knows the bound id (1004): the row upserts by email again, and the
    person that answers may not be the one the hot status went to. The full run sends the
    status it keeps, never the lower one: a new person joins at it, the same one answers
    1037."""
    monkeypatch.setattr(settings, "marketo_field_conference_notes", NOTES_FIELD)
    owner = await _owner()
    event_id = await _hot_event(owner, stub.fingerprint)
    lead_id = await _synced_lead(stub, event_id, owner, hot_flag=True)
    stub.sent.clear()
    real = stub.update_by_id

    async def gone_once(records):
        stub.update_by_id = real
        stub.calls.append("update_by_id")
        return [UpsertResult(status="failed", code="1004") for _ in records]

    stub.update_by_id = gone_once
    await _edit(lead_id, hot_flag=False)
    await _tick(stub)
    row = await _row(lead_id)
    assert (row.state, row.sent_member_status) == ("queued", HOT)  # the id is forgotten
    await _run(stub)
    assert stub.calls[-2:] == ["upsert_by_email", "set_program_status"]
    assert stub.sent == [(HOT, [1])]
    row = await _row(lead_id)
    assert (row.state, row.sent_program_id, row.sent_member_status, row.kept_member_status) == (
        "synced", PROGRAM, HOT, HOT,
    )
    assert row.membership_outcome == "kept"


async def test_a_resume_after_a_failed_membership_sends_the_kept_status(stub):
    """A kept lead's full run upserted, and its membership failed: Retry resumes it with a
    call (never a no-call record), at the status kept."""
    owner = await _owner()
    event_id = await _hot_event(owner, stub.fingerprint)
    lead_id = await _synced_lead(stub, event_id, owner, hot_flag=True)
    await _edit(lead_id, hot_flag=False)
    await _tick(stub)
    await _sql(
        "UPDATE marketo_sync SET phase = 'upserted', state = 'failed', "
        "membership_outcome = 'failed', membership_code = 1004 WHERE lead_id = :id",
        id=lead_id,
    )
    await marketo_sync_retry(owner, event_id)
    stub.sent.clear()
    await _tick(stub)
    assert stub.sent == [(HOT, [1])]
    row = await _row(lead_id)
    assert (row.state, row.phase, row.sent_program_id) == ("synced", "complete", PROGRAM)
    assert row.membership_outcome == "kept"


async def marketo_sync_retry(owner, event_id):
    async with SessionLocal() as db, db.begin():
        await marketo_sync.retry_failed(
            db, actor=CurrentUser(id=owner, role="owner"), request_id="t", event_id=event_id
        )


async def test_adoption_forgets_the_status_sent(stub):
    owner = await _owner()
    event_id = await _hot_event(owner, stub.fingerprint)
    lead_id = await _synced_lead(stub, event_id, owner, hot_flag=True)
    reset = marketo_sync._ADOPTION_RESET
    assert reset["sent_program_id"] is None and reset["sent_member_status"] is None
    assert reset["kept_member_status"] is None
    assert (await _row(lead_id)).sent_member_status == HOT


# --- races ----------------------------------------------------------------------------------- #


async def test_a_hot_flip_before_the_membership_call_sends_the_new_status(stub):
    """Flagged hot while the run is between its claim and the membership call: the call
    never carries the old status, and the row goes back to be claimed afresh."""
    owner = await _owner()
    event_id = await _hot_event(owner, stub.fingerprint)
    lead_id = await _lead(event_id, owner)
    await sweep_marketo_eligibility({})
    real = stub.upsert_by_email
    flipped = False

    async def upsert_then_flip(records):
        nonlocal flipped
        result = await real(records)
        if not flipped:
            flipped = True
            await _edit(lead_id, hot_flag=True)
        return result

    stub.upsert_by_email = upsert_then_flip
    await _run(stub)
    assert stub.sent == []  # given back before the call
    row = await _row(lead_id)
    assert (row.state, row.phase, row.attempts) == ("queued", "upserted", 0)
    await _tick(stub)
    assert stub.sent == [(HOT, [1])]
    assert await _marketo_status(stub, lead_id) == HOT
    assert (await _row(lead_id)).sent_member_status == HOT


async def test_a_hot_flip_during_the_membership_call_upgrades_on_the_next_run(stub):
    """Flagged hot while Marketo answers the default status's call: the row records what
    was sent, and the next run upgrades it."""
    owner = await _owner()
    event_id = await _hot_event(owner, stub.fingerprint)
    lead_id = await _lead(event_id, owner)
    await sweep_marketo_eligibility({})
    real = stub.set_program_status
    flipped = False

    async def call_then_flip(program_id, status_name, lead_ids):
        nonlocal flipped
        result = await real(program_id, status_name, lead_ids)
        if not flipped:
            flipped = True
            await _edit(lead_id, hot_flag=True)
        return result

    stub.set_program_status = call_then_flip
    await _run(stub)
    row = await _row(lead_id)
    assert (row.state, row.sent_member_status) == ("synced", STATUS)
    await _tick(stub)
    assert stub.sent == [(STATUS, [1]), (HOT, [1])]
    assert (await _row(lead_id)).sent_member_status == HOT


# --- a refused status holds only its own leads --------------------------------------------- #


async def test_a_refused_hot_status_holds_only_the_hot_leads(stub):
    """The hot status's call gets 1025: its leads hold `marketo_config` and the event pauses,
    as P8 does; the event status's call went first, and its leads stay synced."""
    owner = await _owner()
    event_id = await _hot_event(owner, stub.fingerprint)
    hot = await _lead(event_id, owner, email="hot@example.com", hot_flag=True)
    cold = await _lead(event_id, owner, email="cold@example.com")
    real = stub.set_program_status

    async def refuse_hot(program_id, status_name, lead_ids):
        if status_name == HOT:
            stub.calls.append("set_program_status")
            return [MembershipResult(lead_id=i, status="failed", code="1025") for i in lead_ids]
        return await real(program_id, status_name, lead_ids)

    stub.set_program_status = refuse_hot
    await _tick(stub)
    row = await _row(hot)
    assert (row.state, row.hold_reason, row.last_error, row.sent_member_status) == (
        "held", "marketo_config", STATUS_1025, None,
    )
    row = await _row(cold)
    assert (row.state, row.membership_outcome, row.sent_member_status) == (
        "synced", "applied", STATUS,
    )
    async with SessionLocal() as db:
        assert (await db.get(Event, event_id)).marketo_config_failed_at is not None


async def test_a_mixed_answer_holds_only_the_refused_records(stub):
    """One call, and Marketo refuses one record with 1025 and applies the other: the applied
    one is synced (Marketo has it), the refused one holds, and the event pauses."""
    owner = await _owner()
    event_id = await _hot_event(owner, stub.fingerprint)
    taken = await _lead(event_id, owner, email="taken@example.com")
    refused = await _lead(event_id, owner, email="refused@example.com")
    real = stub.set_program_status

    async def refuse_second(program_id, status_name, lead_ids):
        first = await real(program_id, status_name, lead_ids[:1])
        return first + [MembershipResult(lead_id=lead_ids[1], status="failed", code="1025")]

    stub.set_program_status = refuse_second
    await _tick(stub)
    assert stub.calls.count("set_program_status") == 1
    states = {x: await _row(x) for x in (taken, refused)}
    ids = sorted(states, key=lambda x: states[x].person_id is None)
    applied = [x for x in ids if states[x].state == "synced"]
    held = [x for x in ids if states[x].state == "held"]
    assert len(applied) == len(held) == 1
    assert states[applied[0]].membership_outcome == "applied"
    assert (states[held[0]].hold_reason, states[held[0]].last_error) == (
        "marketo_config", STATUS_1025,
    )
    async with SessionLocal() as db:
        assert (await db.get(Event, event_id)).marketo_config_failed_at is not None


async def test_a_whole_call_refused_with_1025_still_pauses_the_event(stub):
    owner = await _owner()
    event_id = await _hot_event(owner, stub.fingerprint)
    lead_id = await _lead(event_id, owner, hot_flag=True)
    await sweep_marketo_eligibility({})
    stub.fail_next("set_program_status", MarketoError("1025"))
    await _run(stub)
    row = await _row(lead_id)
    assert (row.state, row.hold_reason) == ("held", "marketo_config")
    async with SessionLocal() as db:
        assert (await db.get(Event, event_id)).marketo_config_failed_at is not None
