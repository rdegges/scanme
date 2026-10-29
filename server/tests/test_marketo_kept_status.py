"""The status a lead keeps (spec MKT-4 amendment, BDFL M11 rework): edges the maker's and the
first gate's tests do not reach. Two leads bound to one Marketo person in one program, a hot
status equal to the event status, a 1037 in a new program, "Use existing person", and the
checkpoint rules that write or clear `kept_member_status`.

The stub applies any status whose name differs from the one the person has (as the PR's own
rename test relies on: Marketo may apply a move between two statuses at one step). Every run
goes through the stub; nothing reaches Marketo.
"""

from app.config import settings
from app.core import marketo_sync
from app.core.marketo import MarketoError
from app.database import SessionLocal
from app.deps import CurrentUser
from app.models import Event
from app.web.app import _outcome
from tests.test_marketo_hot_status import (
    HOT,
    NOTES_FIELD,
    _hot_event,
    _marketo_status,
    _synced_lead,
    _tick,
)
from tests.test_marketo_hot_status import stub as stub  # noqa: PLC0414 — reused fixture
from tests.test_marketo_hot_status_edges import OTHER_HOT, _set_hot_and_check
from tests.test_marketo_sync import PROGRAM, STATUS, _edit, _event, _lead, _owner, _row, _sql
from tests.test_marketo_worker import _correct, _run

NEW_DEFAULT = "Attended"


async def _kept(stub, owner, event_id, email):
    lead_id = await _synced_lead(stub, event_id, owner, email, hot_flag=True)
    await _edit(lead_id, hot_flag=False)
    await _tick(stub)
    row = await _row(lead_id)
    assert (row.membership_outcome, row.kept_member_status) == ("kept", HOT)
    return lead_id


# --- one Marketo person, two leads in one program ------------------------------------------ #


async def test_a_second_lead_of_the_same_person_never_lowers_the_hot_status_applied(
    stub, monkeypatch
):
    """DEFECT PROOF (BDFL rule: scanme never lowers a status; spec "Green means: ... no call
    lowers a status that Marketo applied"). A badge is scanned hot at one event and Marketo
    applies the hot status to the person in the program. The same person is scanned at a
    second event on the same program (a two-day conference, for example) and is not hot.
    That lead's row has nothing kept, so its run sends the event status to the same Marketo
    person in the same program, and a same-step move (as the stub, and the PR's rename test,
    model it) lowers the person from the hot status. `kept_member_status` is per scanme row;
    what Marketo has is per Marketo person and program."""
    monkeypatch.setattr(settings, "marketo_field_conference_notes", NOTES_FIELD)
    owner = await _owner()
    day_one = await _hot_event(owner, stub.fingerprint)
    day_two = await _hot_event(owner, stub.fingerprint)
    hot = await _synced_lead(stub, day_one, owner, "pat@example.com", hot_flag=True)
    assert await _marketo_status(stub, hot) == HOT
    rescan = await _lead(day_two, owner, email="pat@example.com")
    await _tick(stub)
    assert (await _row(rescan)).state == "synced"
    assert len(stub.people) == 1  # one Marketo person for both leads
    assert await _marketo_status(stub, hot) == HOT, stub.sent


async def test_a_lead_answered_1037_for_the_hot_status_does_not_lower_it_when_no_longer_hot(
    stub, monkeypatch
):
    """DEFECT PROOF, the same hole from the other side. Two hot leads of one person, at two
    events on one program: the first gets the hot status applied, the second's hot call is
    answered 1037 (Marketo has it), so the second row keeps nothing (by design: 1037 never
    writes `kept_member_status`). The second lead is then marked not hot: its run sends the
    event status to the person, which lowers the status Marketo applied for the first lead."""
    monkeypatch.setattr(settings, "marketo_field_conference_notes", NOTES_FIELD)
    owner = await _owner()
    day_one = await _hot_event(owner, stub.fingerprint)
    day_two = await _hot_event(owner, stub.fingerprint)
    first = await _synced_lead(stub, day_one, owner, "pat@example.com", hot_flag=True)
    second = await _synced_lead(stub, day_two, owner, "pat@example.com", hot_flag=True)
    row = await _row(second)
    assert (row.membership_outcome, row.kept_member_status) == ("already_at_or_past", None)
    await _edit(second, hot_flag=False)
    await _tick(stub)
    assert await _marketo_status(stub, first) == HOT, stub.sent


# --- a hot status that is also the event status ------------------------------------------- #


async def test_a_lead_never_hot_follows_a_new_event_status_when_hot_equals_the_default(stub):
    """DEFECT PROOF (step 2(c): a new default status moves the leads with no status kept;
    the "kept" label means the lead is no longer hot). The operator sets the hot status to
    the event status itself. A lead that was never hot gets that status applied, and the
    checkpoint stores it as `kept_member_status`, because the call "carried the hot status".
    When the event status later changes, that never-hot lead is treated as kept: it stays
    behind at the old status and the portal says "Kept at ...". Refusing a hot status equal
    to the event status at Check is an equally valid fix: then this test passes at once."""
    owner = await _owner()
    event_id = await _event(owner, stub.fingerprint)
    await _sql(
        "UPDATE event SET marketo_hot_member_status = :s WHERE id = :id", id=event_id, s=STATUS
    )
    try:
        await marketo_sync.check_event(
            stub, actor=CurrentUser(id=owner, role="owner"), request_id="t", event_id=event_id
        )
    except (MarketoError, marketo_sync.MarketoSettingsInvalid):
        return  # the hot status equal to the event status is refused: the hole is closed
    cold = await _synced_lead(stub, event_id, owner, "cold@example.com")
    await _sql(
        "UPDATE event SET marketo_member_status = :s, marketo_check_digest = :d, "
        "marketo_config_generation = marketo_config_generation + 1 WHERE id = :id",
        id=event_id, s=NEW_DEFAULT,
        d=marketo_sync.check_digest(stub.fingerprint, PROGRAM, NEW_DEFAULT, STATUS),
    )
    stub.sent.clear()
    await _tick(stub)
    row = await _row(cold)
    assert row.membership_outcome != "kept", _outcome(row)
    assert await _marketo_status(stub, cold) == NEW_DEFAULT, stub.sent


# --- the checkpoint rules for `kept_member_status` ----------------------------------------- #


async def _move_program(stub, event_id, program):
    await _sql(
        "UPDATE event SET marketo_program_id = :p, marketo_check_digest = :d, "
        "marketo_config_generation = marketo_config_generation + 1 WHERE id = :id",
        id=event_id, p=program,
        d=marketo_sync.check_digest(stub.fingerprint, program, STATUS, HOT),
    )


async def test_a_1037_for_the_hot_status_in_a_new_program_forgets_the_old_programs_status(
    stub,
):
    """Spec: "A call to another program sets it again (an applied hot status) or clears it."
    A lead kept at HOT in the old program is hot again when the event moves to a new program,
    and Marketo answers 1037 there (the person has it already): the new program's row keeps
    nothing, because scanme never applied it there. Later, not hot, it is not "kept"."""
    owner = await _owner()
    event_id = await _hot_event(owner, stub.fingerprint)
    lead_id = await _kept(stub, owner, event_id, "pat@example.com")
    other = PROGRAM + 7
    await _move_program(stub, event_id, other)
    marketo_id = next(iter(stub.people))
    stub.memberships[(other, marketo_id)] = HOT  # Marketo has it: the call answers 1037
    await _edit(lead_id, hot_flag=True)
    await _tick(stub)
    row = await _row(lead_id)
    assert (row.sent_program_id, row.sent_member_status, row.membership_outcome) == (
        other, HOT, "already_at_or_past",
    )
    assert row.kept_member_status is None
    await _edit(lead_id, hot_flag=False)
    await _tick(stub)
    row = await _row(lead_id)
    assert row.membership_outcome != "kept"
    assert "Kept at" not in _outcome(row)


async def test_an_applied_hot_status_in_a_new_program_is_the_one_kept_there(stub):
    owner = await _owner()
    event_id = await _hot_event(owner, stub.fingerprint)
    lead_id = await _kept(stub, owner, event_id, "pat@example.com")
    other = PROGRAM + 7
    await _move_program(stub, event_id, other)
    await _edit(lead_id, hot_flag=True)
    stub.sent.clear()
    await _tick(stub)
    assert stub.sent == [(HOT, [1])]
    row = await _row(lead_id)
    assert (row.sent_program_id, row.kept_member_status, row.membership_outcome) == (
        other, HOT, "applied",
    )
    # Not hot again: kept in the new program, with no call.
    await _edit(lead_id, hot_flag=False)
    stub.sent.clear()
    await _tick(stub)
    assert stub.sent == []
    assert (await _row(lead_id)).membership_outcome == "kept"


async def test_an_applied_call_of_the_status_kept_keeps_it_after_the_hot_status_is_renamed(
    stub,
):
    """The checkpoint's third case: an applied call that carried a status other than the
    current hot status, in the same program, leaves `kept_member_status` as it is. The hot
    status is renamed, and Marketo lost the kept lead's membership; the lead's next full run
    sends the status kept (never the event status), Marketo applies it, and the row still
    keeps it."""
    owner = await _owner()
    event_id = await _hot_event(owner, stub.fingerprint)
    lead_id = await _kept(stub, owner, event_id, "pat@example.com")
    await _set_hot_and_check(stub, owner, event_id, OTHER_HOT)
    marketo_id = next(iter(stub.people))
    stub.memberships.pop((PROGRAM, marketo_id))  # Marketo lost the membership
    await _edit(lead_id, company="Other Co")
    stub.sent.clear()
    await _tick(stub)
    assert stub.sent == [(HOT, [marketo_id])]
    row = await _row(lead_id)
    assert (row.membership_outcome, row.kept_member_status, row.sent_member_status) == (
        "applied", HOT, HOT,
    )
    assert stub.memberships[(PROGRAM, marketo_id)] == HOT


# --- Use existing person ------------------------------------------------------------------ #


async def test_use_existing_person_forgets_the_status_kept(stub):
    """Step 1: "Clear it everywhere `sent_program_id`/`sent_member_status` are cleared (...
    Use existing person)". A kept lead's email is corrected to one another person owns, it
    holds, and Use existing person binds it there: the row keeps nothing, and its next run
    sends its own target status (the event status: it is not hot) to that person."""
    owner = await _owner()
    event_id = await _hot_event(owner, stub.fingerprint)
    other_event = await _hot_event(owner, stub.fingerprint)
    taken = await _synced_lead(stub, other_event, owner, "taken@example.com")
    mover = await _kept(stub, owner, event_id, "mover@example.com")
    await _correct(owner, mover, "taken@example.com")
    await _tick(stub)
    row = await _row(mover)
    assert (row.state, row.hold_reason) == ("held", "marketo_person_collision")
    async with SessionLocal() as db, db.begin():
        assert await marketo_sync.use_existing_person(db, lead_id=mover) is True
    row = await _row(mover)
    assert (row.sent_program_id, row.sent_member_status, row.kept_member_status) == (
        None, None, None,
    )
    assert row.membership_outcome is None
    stub.sent.clear()
    await _run(stub)
    taken_id = next(i for i, p in stub.people.items() if p["email"] == "taken@example.com")
    assert stub.sent == [(STATUS, [taken_id])]
    row = await _row(mover)
    assert (row.state, row.kept_member_status, row.membership_outcome) == (
        "synced", None, "already_at_or_past",
    )
    assert await _marketo_status(stub, taken) == STATUS


# --- the record path ---------------------------------------------------------------------- #


async def test_a_kept_row_turned_off_and_on_makes_no_call_and_stays_kept(stub):
    """Spec: a config-generation bump alone (the push off and on) sends no membership again.
    A kept row records the new generation with no call and still reads as kept."""
    owner = await _owner()
    event_id = await _hot_event(owner, stub.fingerprint)
    lead_id = await _kept(stub, owner, event_id, "pat@example.com")
    before = await _row(lead_id)
    await _sql(
        "UPDATE event SET marketo_config_generation = marketo_config_generation + 1 "
        "WHERE id = :id", id=event_id,
    )
    stub.calls.clear()
    stub.sent.clear()
    await _tick(stub)
    assert stub.calls == []
    row = await _row(lead_id)
    async with SessionLocal() as db:
        generation = (await db.get(Event, event_id)).marketo_config_generation
    assert (row.state, row.target_generation, row.membership_outcome) == (
        "synced", generation, "kept",
    )
    assert row.target_generation == before.target_generation + 1
    assert _outcome(row) == f"Kept at {HOT} in Marketo"
