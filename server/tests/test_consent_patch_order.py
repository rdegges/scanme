"""The event PATCH applies the consent settings before the metadata (spec CON-2 decisions), and
`set_event_consent(None, ...)` keeps the current mode or notice list. These pin what the new order
must still guarantee: a metadata refusal after the consent write rolls back both, the precondition
is checked before either write, each half records only its own activity, and a mode-only change
(which takes no notice lock) never leaves an attendee consent event without an active notice when
it races a retirement. The last section runs a batch flush against a notice change on its
event: neither may deadlock the other. The fold's re-run after a vanished primary is bounded.
Every notice is made-up wording.
"""

import asyncio
import uuid

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.api import events as events_api
from app.core import consent
from app.core import leads as lead_ops
from app.database import SessionLocal
from app.models import AdminActivity, Event, Lead
from app.schemas import EventPatch, LeadCreate
from tests.helpers import auth
from tests.test_consent_api import _decision, _notice, _owner, _post
from tests.test_consent_dedup_races import (
    _capture,
    _in_own_transaction,
    _ingest,
    _lock_waiters,
    _race,
    _setup,
)


async def _actions(ev) -> list[str]:
    async with SessionLocal() as db:
        return list(
            (
                await db.execute(
                    select(AdminActivity.action)
                    .where(AdminActivity.target_id == uuid.UUID(str(ev)))
                    .order_by(AdminActivity.occurred_at)
                )
            ).scalars()
        )


@pytest.mark.parametrize(
    "metadata",
    [{"timezone": "Not/AZone"}, {"ends_at": "2026-05-01"}],
    ids=["bad_timezone", "ends_before_start"],
)
async def test_a_refused_metadata_change_rolls_back_the_consent_settings_applied_before_it(
    client, metadata
):
    tok, owner, ev = await _owner(client)
    notice = await _notice(owner)
    start = (await client.get(f"/v1/events/{ev}", headers=auth(tok))).json()
    before = await _actions(ev)
    r = await client.patch(
        f"/v1/events/{ev}",
        json={"consent_mode": "attendee_opt_in", "consent_notice_ids": [str(notice.id)],
              "expected_revision": start["configuration_revision"], **metadata},
        headers=auth(tok),
    )
    assert r.status_code == 422, r.text
    assert (await client.get(f"/v1/events/{ev}", headers=auth(tok))).json() == start
    assert await _actions(ev) == before


async def test_a_stale_revision_with_both_halves_changes_neither(client):
    tok, owner, ev = await _owner(client)
    notice = await _notice(owner)
    start = (await client.get(f"/v1/events/{ev}", headers=auth(tok))).json()
    r = await client.patch(
        f"/v1/events/{ev}",
        json={"name": "Renamed Booth", "consent_mode": "attendee_opt_in",
              "consent_notice_ids": [str(notice.id)],
              "expected_revision": start["configuration_revision"] + 5},
        headers=auth(tok),
    )
    assert r.status_code == 409, r.text
    assert (await client.get(f"/v1/events/{ev}", headers=auth(tok))).json() == start


async def test_each_half_of_an_event_patch_records_only_its_own_change(client):
    tok, owner, ev = await _owner(client)
    notice = await _notice(owner)
    start = (await client.get(f"/v1/events/{ev}", headers=auth(tok))).json()
    before = await _actions(ev)
    # Consent only, with the precondition: one revision step and no metadata activity.
    r = await client.patch(
        f"/v1/events/{ev}",
        json={"consent_mode": "attendee_opt_in", "consent_notice_ids": [str(notice.id)],
              "expected_revision": start["configuration_revision"]},
        headers=auth(tok),
    )
    assert r.status_code == 200, r.text
    assert r.json()["configuration_revision"] == start["configuration_revision"] + 1
    assert (await _actions(ev))[len(before):] == ["event.consent_changed"]
    # Metadata only, with the new precondition: the consent settings stay as they are.
    r = await client.patch(
        f"/v1/events/{ev}",
        json={"name": "Renamed Booth", "expected_revision": start["configuration_revision"] + 1},
        headers=auth(tok),
    )
    assert r.status_code == 200, r.text
    assert (r.json()["name"], r.json()["consent_mode"]) == ("Renamed Booth", "attendee_opt_in")
    assert r.json()["configuration_revision"] == start["configuration_revision"] + 2
    assert (await _actions(ev))[len(before):] == ["event.consent_changed", "event.updated"]
    detail = (await client.get(f"/v1/events/{ev}", headers=auth(tok))).json()
    assert [n["id"] for n in detail["consent_notices"]] == [str(notice.id)]


async def test_set_event_consent_with_neither_setting_changes_nothing(client):
    tok, owner, ev = await _owner(client)
    notice = await _notice(owner)
    r = await client.patch(
        f"/v1/events/{ev}",
        json={"consent_mode": "attendee_opt_in", "consent_notice_ids": [str(notice.id)]},
        headers=auth(tok),
    )
    assert r.status_code == 200, r.text
    before = await _actions(ev)
    async with SessionLocal() as db, db.begin():
        event = await consent.set_event_consent(
            db, actor=owner, request_id="t", event_id=uuid.UUID(ev), mode=None, notice_ids=None
        )
        assert (event.consent_mode, event.configuration_revision) == (
            "attendee_opt_in", r.json()["configuration_revision"]
        )
        assert [n.id for n in await consent.event_notices(db, event.id)] == [notice.id]
    assert await _actions(ev) == before


# --- a mode-only PATCH keeps the list without a notice lock (CON-2) ------------------------- #


@pytest.mark.parametrize("retire_first", [False, True], ids=["patch_first", "retire_first"])
async def test_a_mode_only_patch_racing_the_retirement_of_its_only_notice_never_leaves_it_empty(
    client, retire_first
):
    owner, _, ev, notice_id = await _setup(client)
    # The notice is assigned while the event is still event_default, so the retirement alone
    # is allowed; switching the mode to attendee_opt_in is what makes it the last active notice.
    async with SessionLocal() as db, db.begin():
        await consent.set_event_consent(
            db, actor=owner, request_id="t", event_id=ev, mode="event_default",
            notice_ids=[notice_id],
        )

    async def patch(db):
        return await events_api.patch_event(
            ev, EventPatch(consent_mode="attendee_opt_in"), user=owner, db=db, request_id="t"
        )

    async def retire(db):
        return await consent.retire_notice(db, actor=owner, request_id="t", notice_id=notice_id)

    first, second = (retire, patch) if retire_first else (patch, retire)
    _, second_result = await _race(first, second)
    if retire_first:
        assert isinstance(second_result, HTTPException), second_result
        assert second_result.status_code == 422
    else:
        assert isinstance(second_result, consent.ConsentInvalid), second_result
    async with SessionLocal() as db:
        mode = (await db.execute(select(Event.consent_mode).where(Event.id == ev))).scalar_one()
        active = [n for n in await consent.event_notices(db, ev) if n.retired_at is None]
    assert (mode, len(active)) == (("event_default", 0) if retire_first else ("attendee_opt_in", 1))


# --- a batch flush in flight while an admin changes the notice (CON-2) ---------------------- #


@pytest.mark.parametrize("change", ["assign", "retire"])
async def test_a_batch_flush_and_a_notice_change_on_its_event_both_complete(client, change):
    """A batch flush is one transaction. Its first lead takes the event's foreign-key share lock;
    a later lead that names a notice takes that notice's. An admin change that holds the notice
    and then waits for the event must not close a cycle with it: both requests are valid, and a
    deadlock aborts one of them (a 500 to the phone or to the admin)."""
    owner, member, ev, notice_id = await _setup(client)
    async with SessionLocal() as db, db.begin():
        await consent.set_event_consent(
            db, actor=owner, request_id="t", event_id=ev, mode="event_default",
            notice_ids=[notice_id] if change == "retire" else [],
        )

    async def admin_change(db):
        if change == "assign":
            return await events_api.patch_event(
                ev, EventPatch(consent_notice_ids=[notice_id]), user=owner, db=db, request_id="t"
            )
        return await consent.retire_notice(db, actor=owner, request_id="t", notice_id=notice_id)

    plain = LeadCreate(
        client_uuid=uuid.uuid4(), captured_at="2026-05-04T10:00:00-07:00", source_type="manual",
        email="first.in.batch@example.com", last_name="Batch", company="Flush Co",
    )
    batch = SessionLocal()
    batch_error = None
    try:
        await batch.begin()
        await _ingest(batch, ev, member, plain)
        blocked = asyncio.create_task(_in_own_transaction(admin_change))
        for _ in range(200):
            if await _lock_waiters() >= 1 or blocked.done():
                break
            await asyncio.sleep(0.05)
        try:
            await _ingest(
                batch, ev, member, _capture(notice_id, "granted", email="second@example.com")
            )
            await batch.commit()
        except Exception as exc:  # noqa: BLE001 — the deadlock victim, reported below
            batch_error = exc
            await batch.rollback()
    finally:
        await batch.close()
    [admin_result] = await asyncio.wait_for(
        asyncio.gather(blocked, return_exceptions=True), timeout=20
    )
    assert batch_error is None, f"the batch flush failed: {batch_error!r}"
    assert not isinstance(admin_result, BaseException), f"the admin change failed: {admin_result!r}"


# --- the fold's re-run is bounded (CON-4) --------------------------------------------------- #


async def test_a_duplicate_decline_whose_primary_vanishes_twice_is_409_and_stores_nothing(
    client, monkeypatch
):
    """The fold re-runs the capture once when its primary vanishes under it. If the re-run's
    primary vanishes too, the answer is the in-flight 409 the phone retries, never a loop and
    never a half-stored capture."""
    tok, owner, ev = await _owner(client)
    notice = await _notice(owner)
    primary = await _post(client, tok, ev, email="vanishing@example.com")
    calls = []

    async def vanished(db, lead_id, **_):
        calls.append(lead_id)
        raise lead_ops.LeadNotFound()

    monkeypatch.setattr(lead_ops, "lock_lead", vanished)
    cu = str(uuid.uuid4())
    r = await client.post(
        f"/v1/events/{ev}/leads",
        json={"client_uuid": cu, "captured_at": "2026-05-04T10:00:00-07:00",
              "source_type": "manual", "email": "vanishing@example.com", "last_name": "Again",
              "company": "Test Co", "consent": _decision("declined", notice.id)},
        headers={**auth(tok), "Idempotency-Key": cu},
    )
    assert (r.status_code, r.json()["detail"]) == (409, "request already in flight"), r.text
    assert calls == [uuid.UUID(primary["id"])] * 2
    async with SessionLocal() as db:
        rows = (
            await db.execute(select(Lead).where(Lead.event_id == uuid.UUID(ev)))
        ).scalars().all()
    assert [(str(x.id), x.consent_decision) for x in rows] == [(primary["id"], "not_asked")]
