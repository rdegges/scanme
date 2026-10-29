"""Edges of the per-lead member status (spec MKT-4 amendment, BDFL M11) that
test_marketo_hot_status.py does not reach: the operator's real flow (set the hot status, run
Check, no new generation), chunking per status, a refused default status in a mixed run, a hot
status renamed or cleared after leads were kept, a new default status, dry run, unparsed
channels, a Marketo person re-bound or found by email again, a hot status Marketo skipped, and
what the portal says when a kept lead's next send fails. Every run goes through the stub;
nothing reaches Marketo.
"""

import pytest

from app.config import settings
from app.core import marketo_sync
from app.core.marketo import (
    ChannelInfo,
    ChannelStatus,
    CheckedProgram,
    MarketoError,
    MembershipResult,
    UpsertResult,
)
from app.database import SessionLocal
from app.deps import CurrentUser
from app.models import Event
from app.web.app import _outcome
from app.worker import sweep_marketo_backstop
from tests.test_marketo_hot_status import (
    HOT,
    NOTES_FIELD,
    _hot_event,
    _marketo_status,
    _synced_lead,
    _tick,
)
from tests.test_marketo_hot_status import stub as stub  # noqa: PLC0414 — reused fixture
from tests.test_marketo_sync import PROGRAM, STATUS, _edit, _event, _lead, _owner, _row, _sql
from tests.test_marketo_worker import _run

OTHER_HOT = "Requested a Demo"  # a stub channel status at the same step (30) as STATUS


def _actor(owner):
    return CurrentUser(id=owner, role="owner")


async def _set_hot_and_check(stub, owner, event_id, hot):
    """Sets the column by SQL, skipping the form's retarget (no generation bump), then runs
    Check. These are backstop tests of Check and the worker; the form path is covered in
    test_marketo_status_picker.py."""
    await _sql(
        "UPDATE event SET marketo_hot_member_status = :hot WHERE id = :id", id=event_id, hot=hot
    )
    await marketo_sync.check_event(stub, actor=_actor(owner), request_id="t", event_id=event_id)
    async with SessionLocal() as db:
        event = await db.get(Event, event_id)
    assert marketo_sync.event_live(event, stub.fingerprint)


async def _backstop_run(stub):
    await sweep_marketo_backstop({})
    return await _run(stub)


# --- Check -------------------------------------------------------------------------------- #


async def test_check_fails_closed_when_the_channel_did_not_parse(stub):
    """The client proved the event's status, but its channel answer did not parse in full
    (CheckedProgram.channel is None): the hot status is unproven, so the Check fails with
    `channel_unreadable` (P13; P12 said `status_not_found`) and stores nothing."""
    owner = await _owner()
    event_id = await _event(owner, stub.fingerprint)
    await _sql(
        "UPDATE event SET marketo_hot_member_status = :hot, marketo_check_digest = NULL, "
        "marketo_checked_at = NULL, marketo_enabled = false WHERE id = :id",
        id=event_id, hot=HOT,
    )
    real = stub.check

    async def no_channel(program_id, status_name):
        return CheckedProgram((await real(program_id, status_name)).program, None)

    stub.check = no_channel
    with pytest.raises(MarketoError) as raised:
        await marketo_sync.check_event(
            stub, actor=_actor(owner), request_id="t", event_id=event_id
        )
    assert raised.value.code == "channel_unreadable"
    async with SessionLocal() as db:
        event = await db.get(Event, event_id)
    assert (event.marketo_checked_at, event.marketo_check_digest) == (None, None)


async def test_check_without_a_hot_status_fails_an_unparsed_channel(stub):
    """With no hot status, the member status still needs a visible status with a step (BDFL
    M12, re-ruled for P13): a channel that did not parse proves neither, so the Check fails
    with `channel_unreadable`, and the stored Check stays as it was."""
    owner = await _owner()
    event_id = await _event(owner, stub.fingerprint)
    real = stub.check

    async def no_channel(program_id, status_name):
        return CheckedProgram((await real(program_id, status_name)).program, None)

    stub.check = no_channel
    with pytest.raises(MarketoError) as raised:
        await marketo_sync.check_event(
            stub, actor=_actor(owner), request_id="t", event_id=event_id
        )
    assert raised.value.code == "channel_unreadable"
    async with SessionLocal() as db:
        event = await db.get(Event, event_id)
    assert event.marketo_check_digest == marketo_sync.check_digest(
        stub.fingerprint, PROGRAM, STATUS
    )


# --- the operator's flow ------------------------------------------------------------------ #


async def test_a_hot_status_set_and_checked_upgrades_synced_hot_leads_at_the_backstop(stub):
    """No settings UI: the operator sets the column and runs Check, which does not move the
    config generation. The leads already synced at the event status are re-evaluated by the
    hourly backstop: the hot one moves to the hot status, the cold one gets no call."""
    owner = await _owner()
    event_id = await _event(owner, stub.fingerprint)
    cold = await _synced_lead(stub, event_id, owner, "cold@example.com")
    hot = await _synced_lead(stub, event_id, owner, "hot@example.com", hot_flag=True)
    assert await _marketo_status(stub, hot) == STATUS
    await _set_hot_and_check(stub, owner, event_id, HOT)
    stub.sent.clear()
    await _backstop_run(stub)
    assert stub.sent == [(HOT, [2])]
    assert await _marketo_status(stub, hot) == HOT
    assert await _marketo_status(stub, cold) == STATUS
    assert (await _row(hot)).sent_member_status == HOT
    # Idempotent: the next sweeps and runs send nothing.
    stub.sent.clear()
    await _tick(stub)
    await _backstop_run(stub)
    assert stub.sent == []


# --- calls per status --------------------------------------------------------------------- #


async def test_each_status_is_chunked_on_its_own_within_the_batch_limit(stub, monkeypatch):
    """At most MAX_BATCH_RECORDS rows per membership call, one status per call, the event
    status's calls first. The limit is lowered to 2 so the split shows with five leads."""
    monkeypatch.setattr(marketo_sync, "MAX_BATCH_RECORDS", 2)
    owner = await _owner()
    event_id = await _hot_event(owner, stub.fingerprint)
    leads = {}
    for n in range(3):
        leads[f"hot{n}"] = await _lead(event_id, owner, email=f"hot{n}@example.com",
                                       hot_flag=True)
    for n in range(2):
        leads[f"cold{n}"] = await _lead(event_id, owner, email=f"cold{n}@example.com")
    await _tick(stub)
    assert [(status, len(ids)) for status, ids in stub.sent] == [
        (STATUS, 2), (HOT, 2), (HOT, 1),
    ]
    all_ids = [i for _, ids in stub.sent for i in ids]
    assert len(all_ids) == len(set(all_ids)) == 5  # each person in exactly one call
    for name, lead_id in leads.items():
        row = await _row(lead_id)
        want = HOT if name.startswith("hot") else STATUS
        assert (row.state, row.sent_member_status) == ("synced", want), name
        assert await _marketo_status(stub, lead_id) == want, name


async def test_a_refused_event_status_stops_the_hot_call_of_the_same_run(stub):
    """Spec: rows of later calls in that run wait through the event pause. The event
    status's call goes first and Marketo refuses it (1025): the hot call is not sent."""
    owner = await _owner()
    event_id = await _hot_event(owner, stub.fingerprint)
    cold = await _lead(event_id, owner, email="cold@example.com")
    hot = await _lead(event_id, owner, email="hot@example.com", hot_flag=True)
    real = stub.set_program_status

    async def refuse_default(program_id, status_name, lead_ids):
        if status_name == STATUS:
            stub.sent.append((status_name, list(lead_ids)))
            stub.calls.append("set_program_status")
            return [MembershipResult(lead_id=i, status="failed", code="1025") for i in lead_ids]
        return await real(program_id, status_name, lead_ids)

    stub.set_program_status = refuse_default
    await _tick(stub)
    assert [status for status, _ in stub.sent] == [STATUS]
    assert (await _row(cold)).hold_reason == "marketo_config"
    hot_row = await _row(hot)
    assert hot_row.state != "synced"
    assert hot_row.sent_member_status is None
    async with SessionLocal() as db:
        assert (await db.get(Event, event_id)).marketo_config_failed_at is not None


# --- the hot status changes after a lead was kept ----------------------------------------- #


async def _kept_lead(stub, owner, event_id, email="kept@example.com"):
    lead_id = await _synced_lead(stub, event_id, owner, email, hot_flag=True)
    await _edit(lead_id, hot_flag=False)
    await _tick(stub)
    row = await _row(lead_id)
    assert (row.membership_outcome, row.sent_member_status) == ("kept", HOT)
    return lead_id


async def test_a_renamed_hot_status_never_lowers_a_kept_lead(stub):
    """Rule: a lead that is no longer hot keeps the hot status Marketo applied; scanme never
    lowers a status. The operator renames the event's hot status (HOT to another status at
    the same step) and runs Check. The kept lead is not hot, so the new hot status is not its
    target, and the status it keeps (HOT) is not the event's current hot status. scanme must
    not send the event status to it: the stub (as a same-step move in Marketo would) would
    move the lead down from HOT."""
    owner = await _owner()
    event_id = await _hot_event(owner, stub.fingerprint)
    lead_id = await _kept_lead(stub, owner, event_id)
    await _set_hot_and_check(stub, owner, event_id, OTHER_HOT)
    stub.sent.clear()
    await _backstop_run(stub)
    assert (STATUS, [1]) not in stub.sent
    assert await _marketo_status(stub, lead_id) == HOT


async def test_a_renamed_hot_status_moves_a_still_hot_lead_to_the_new_one(stub):
    """The other half of the rename: a lead that is still hot gets the new hot status."""
    owner = await _owner()
    event_id = await _hot_event(owner, stub.fingerprint)
    lead_id = await _synced_lead(stub, event_id, owner, hot_flag=True)
    await _set_hot_and_check(stub, owner, event_id, OTHER_HOT)
    stub.sent.clear()
    await _backstop_run(stub)
    assert stub.sent == [(OTHER_HOT, [1])]
    assert await _marketo_status(stub, lead_id) == OTHER_HOT


async def test_clearing_the_hot_status_lowers_no_lead(stub):
    """Leads that Marketo has at the old hot status keep it when the hot status is cleared:
    the still-hot lead and the kept one alike get no call."""
    owner = await _owner()
    event_id = await _hot_event(owner, stub.fingerprint)
    still_hot = await _synced_lead(stub, event_id, owner, "still@example.com", hot_flag=True)
    kept = await _kept_lead(stub, owner, event_id)
    await _set_hot_and_check(stub, owner, event_id, None)
    stub.sent.clear()
    await _backstop_run(stub)
    assert stub.sent == []
    assert await _marketo_status(stub, still_hot) == HOT
    assert await _marketo_status(stub, kept) == HOT


# --- dry run ------------------------------------------------------------------------------- #


async def test_a_dry_run_records_no_status_sent_and_live_sends_the_hot_status(stub):
    """Only a live membership checkpoint writes the status sent. A hot lead previewed in dry
    run has none, and the first live run sends it the hot status."""
    owner = await _owner()
    event_id = await _hot_event(owner, stub.fingerprint)
    await _sql("UPDATE event SET marketo_dry_run = true WHERE id = :id", id=event_id)
    lead_id = await _lead(event_id, owner, hot_flag=True)
    await _tick(stub)
    row = await _row(lead_id)
    assert (row.state, row.sent_program_id, row.sent_member_status) == ("dry_run", None, None)
    assert stub.sent == []
    await _sql(
        "UPDATE event SET marketo_dry_run = false, "
        "marketo_config_generation = marketo_config_generation + 1 WHERE id = :id",
        id=event_id,
    )
    await _tick(stub)
    assert stub.sent == [(HOT, [1])]
    row = await _row(lead_id)
    assert (row.state, row.sent_member_status) == ("synced", HOT)


async def test_a_dry_run_after_a_kept_lead_keeps_the_status_sent(stub):
    """Dry run writes nothing Marketo-side, so it must not forget what the last live call
    sent: back live, the lead is still kept and gets no lower status."""
    owner = await _owner()
    event_id = await _hot_event(owner, stub.fingerprint)
    lead_id = await _kept_lead(stub, owner, event_id)
    for dry in (True, False):
        await _sql(
            "UPDATE event SET marketo_dry_run = :dry, "
            "marketo_config_generation = marketo_config_generation + 1 WHERE id = :id",
            id=event_id, dry=dry,
        )
        await _tick(stub)
    row = await _row(lead_id)
    assert (row.state, row.sent_member_status) == ("synced", HOT)
    assert (STATUS, [1]) not in stub.sent
    assert await _marketo_status(stub, lead_id) == HOT


# --- names ------------------------------------------------------------------------------- #


async def test_a_long_unicode_hot_status_round_trips_to_the_portal_text(stub):
    """A status name is free text up to the column's 80 characters: it reaches Marketo, the
    row, and the portal sentence unchanged."""
    name = ("Stand visité – Lead chaud 🔥 " * 4)[:80]
    assert len(name) == 80
    owner = await _owner()
    program_channel = stub.programs[PROGRAM].channel
    channel = stub.channels[program_channel]
    stub.channels[program_channel] = ChannelInfo(
        channel.name, (*channel.statuses, ChannelStatus(name, 30, True, False))
    )
    event_id = await _event(owner, stub.fingerprint)
    await _set_hot_and_check(stub, owner, event_id, name)
    lead_id = await _synced_lead(stub, event_id, owner, hot_flag=True)
    assert await _marketo_status(stub, lead_id) == name
    await _edit(lead_id, hot_flag=False)
    await _tick(stub)
    row = await _row(lead_id)
    assert row.sent_member_status == name
    assert _outcome(row) == f"Kept at {name} in Marketo"


# --- what the portal says ---------------------------------------------------------------- #


async def test_a_kept_lead_whose_next_update_fails_does_not_read_as_kept(stub, monkeypatch):
    """Truthful status (MKT-5). A kept lead is edited, and Marketo refuses the update (1003).
    The upsert failure leaves `membership_outcome='kept'`, so the portal says the failure
    first, then the status kept: never the kept sentence alone."""
    monkeypatch.setattr(settings, "marketo_field_conference_notes", "Conference_Notes__c")
    owner = await _owner()
    event_id = await _hot_event(owner, stub.fingerprint)
    lead_id = await _kept_lead(stub, owner, event_id)

    async def refuse(records):
        stub.calls.append("update_by_id")
        return [UpsertResult(status="failed", code="1003") for _ in records]

    stub.update_by_id = refuse
    await _edit(lead_id, company="Renamed Co")
    await _tick(stub)
    row = await _row(lead_id)
    assert (row.state, row.upsert_outcome, row.upsert_code) == ("failed", "failed", 1003)
    text = _outcome(row)
    assert "(Marketo 1003)" in text, text
    assert text == (
        f"Marketo did not accept the person (Marketo 1003), kept at {HOT} in Marketo"
    )


# --- a new default status ------------------------------------------------------------------ #


async def test_a_new_default_status_moves_only_the_leads_with_no_status_kept(stub):
    owner = await _owner()
    event_id = await _hot_event(owner, stub.fingerprint)
    cold = await _synced_lead(stub, event_id, owner, "cold@example.com")
    kept = await _kept_lead(stub, owner, event_id)
    new_default = "Attended"
    await _sql(
        "UPDATE event SET marketo_member_status = :s, marketo_check_digest = :d, "
        "marketo_config_generation = marketo_config_generation + 1 WHERE id = :id",
        id=event_id, s=new_default,
        d=marketo_sync.check_digest(stub.fingerprint, PROGRAM, new_default, HOT),
    )
    stub.sent.clear()
    await _tick(stub)
    assert stub.sent == [(new_default, [1])]
    assert await _marketo_status(stub, cold) == new_default
    assert await _marketo_status(stub, kept) == HOT
    assert (await _row(kept)).membership_outcome == "kept"


# --- a Marketo person found again, and a hot status Marketo skipped ------------------------ #


async def _gone_once(stub):
    """The next update by id answers 1004: Marketo no longer knows the bound id."""
    real = stub.update_by_id

    async def gone(records):
        stub.update_by_id = real
        stub.calls.append("update_by_id")
        return [UpsertResult(status="failed", code="1004") for _ in records]

    stub.update_by_id = gone


async def test_an_upsert_by_email_in_a_new_program_sends_the_event_status(stub, monkeypatch):
    """A lead kept at HOT in the old program: the event moves to another program, and the
    bound id is gone, so the row upserts by email. The lead was never hot in the new program,
    so it joins at the event status, never at HOT."""
    monkeypatch.setattr(settings, "marketo_field_conference_notes", NOTES_FIELD)
    owner = await _owner()
    event_id = await _hot_event(owner, stub.fingerprint)
    lead_id = await _kept_lead(stub, owner, event_id)
    other = PROGRAM + 7
    await _sql(
        "UPDATE event SET marketo_program_id = :p, marketo_check_digest = :d, "
        "marketo_config_generation = marketo_config_generation + 1 WHERE id = :id",
        id=event_id, p=other, d=marketo_sync.check_digest(stub.fingerprint, other, STATUS, HOT),
    )
    await _gone_once(stub)
    await _edit(lead_id, company="Other Co")
    stub.sent.clear()
    for _ in range(4):
        await _tick(stub)
    assert stub.sent == [(STATUS, [1])]
    row = await _row(lead_id)
    assert (row.state, row.sent_program_id, row.sent_member_status) == ("synced", other, STATUS)
    assert row.kept_member_status is None  # what the old program kept is not this one's


async def test_a_hot_status_marketo_skipped_is_never_called_kept(stub):
    """Marketo answers 1037 to the hot status: it never applied it, so the row keeps nothing,
    and the portal never says "Kept at" a status Marketo does not have."""
    owner = await _owner()
    event_id = await _hot_event(owner, stub.fingerprint)
    lead_id = await _synced_lead(stub, event_id, owner)
    real = stub.set_program_status

    async def skip_hot(program_id, status_name, lead_ids):
        if status_name == HOT:
            stub.calls.append("set_program_status")
            return [
                MembershipResult(lead_id=i, status="already_at_or_past", code="1037")
                for i in lead_ids
            ]
        return await real(program_id, status_name, lead_ids)

    stub.set_program_status = skip_hot
    await _edit(lead_id, hot_flag=True)
    await _tick(stub)
    row = await _row(lead_id)
    assert (row.sent_member_status, row.kept_member_status) == (HOT, None)
    await _edit(lead_id, hot_flag=False)
    await _tick(stub)
    row = await _row(lead_id)
    assert row.membership_outcome != "kept"
    assert row.kept_member_status is None
    assert "Kept at" not in _outcome(row)
    assert await _marketo_status(stub, lead_id) == STATUS


async def test_a_kept_lead_whose_person_was_re_bound_joins_the_program(stub, monkeypatch):
    """Marketo deleted the person, and the scanme person was re-bound to a new Marketo id.
    The kept lead's next full run updates by that id and sends membership with the status
    kept, so the new person joins the program at it."""
    monkeypatch.setattr(settings, "marketo_field_conference_notes", NOTES_FIELD)
    owner = await _owner()
    event_id = await _hot_event(owner, stub.fingerprint)
    lead_id = await _kept_lead(stub, owner, event_id, "pat@example.com")
    old_id = next(i for i, p in stub.people.items() if p["email"] == "pat@example.com")
    stub.people.pop(old_id)
    stub.memberships.pop((PROGRAM, old_id), None)
    new = stub.add_person("pat@example.com")
    await _sql(
        "UPDATE marketo_person SET marketo_lead_id = :n WHERE id = "
        "(SELECT person_id FROM marketo_sync WHERE lead_id = :id)", n=new.id, id=lead_id,
    )
    await _edit(lead_id, company="Other Co")
    stub.sent.clear()
    await _tick(stub)
    assert stub.sent == [(HOT, [new.id])]
    assert stub.memberships.get((PROGRAM, new.id)) == HOT
    row = await _row(lead_id)
    assert (row.state, row.membership_outcome, row.kept_member_status) == (
        "synced", "applied", HOT,
    )


# --- Check and the statuses kept ----------------------------------------------------------- #


def _drop_status(stub, name):
    """The program's channel no longer has `name` (renamed or deleted in Marketo)."""
    program_channel = stub.programs[PROGRAM].channel
    channel = stub.channels[program_channel]
    stub.channels[program_channel] = ChannelInfo(
        channel.name, tuple(x for x in channel.statuses if x.name != name)
    )


async def test_check_fails_when_a_status_kept_is_no_longer_in_the_channel(stub):
    """A lead kept at HOT; the hot status becomes OTHER_HOT, and HOT leaves the channel. The
    kept lead's next call would carry a status Marketo no longer has, so the Check fails
    closed, stores nothing, and keeps the event's config pause."""
    owner = await _owner()
    event_id = await _hot_event(owner, stub.fingerprint)
    lead_id = await _kept_lead(stub, owner, event_id)
    await _set_hot_and_check(stub, owner, event_id, OTHER_HOT)
    _drop_status(stub, HOT)
    await _sql("UPDATE event SET marketo_config_failed_at = now() WHERE id = :id", id=event_id)
    async with SessionLocal() as db:
        before = await db.get(Event, event_id)
    with pytest.raises(MarketoError) as raised:
        await marketo_sync.check_event(
            stub, actor=_actor(owner), request_id="t", event_id=event_id
        )
    assert raised.value.code == "status_not_found"
    async with SessionLocal() as db:
        event = await db.get(Event, event_id)
    assert event.marketo_config_failed_at is not None
    assert (event.marketo_checked_at, event.marketo_check_digest) == (
        before.marketo_checked_at, before.marketo_check_digest,
    )
    assert (await _row(lead_id)).kept_member_status == HOT


async def test_check_passes_when_every_status_kept_is_in_the_channel(stub):
    owner = await _owner()
    event_id = await _hot_event(owner, stub.fingerprint)
    await _kept_lead(stub, owner, event_id)
    await _sql("UPDATE event SET marketo_config_failed_at = now() WHERE id = :id", id=event_id)
    await _set_hot_and_check(stub, owner, event_id, OTHER_HOT)  # HOT is still in the channel
    async with SessionLocal() as db:
        event = await db.get(Event, event_id)
    assert event.marketo_config_failed_at is None
    assert event.marketo_check_digest == marketo_sync.check_digest(
        stub.fingerprint, PROGRAM, STATUS, OTHER_HOT
    )


async def test_check_ignores_a_status_kept_on_an_earlier_connection(stub):
    """A row of an earlier Marketo connection keeps a status of that instance: the Check
    adopts the row, which forgets it, so it cannot fail the Check (or no Check could ever
    pass to adopt it)."""
    owner = await _owner()
    event_id = await _hot_event(owner, stub.fingerprint)
    lead_id = await _kept_lead(stub, owner, event_id)
    await _sql(
        "INSERT INTO marketo_connection (id, connection_fp, retired_at) "
        "VALUES (gen_random_uuid(), 'earlier', now())"
    )
    await _sql(
        "UPDATE marketo_sync SET connection_id = (SELECT id FROM marketo_connection "
        "WHERE connection_fp = 'earlier') WHERE lead_id = :id", id=lead_id,
    )
    _drop_status(stub, HOT)
    await _set_hot_and_check(stub, owner, event_id, OTHER_HOT)
    row = await _row(lead_id)
    assert (row.kept_member_status, row.sent_program_id) == (None, None)  # adopted
