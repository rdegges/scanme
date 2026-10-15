"""Acceptance-gate tester checks for the MKT-5 connection-change ruling: the registry update
that makes a new connection current disables every event and clears its Check. These are the
edges the maker's tests leave open: two registrations of the new connection at once, an event
that has nothing to clear, an event with only part of the state set, a dry-run event, Marketo
switched off and back on under another instance, and the worker sweep as the trigger.

No test reaches Marketo.
"""

import asyncio

from sqlalchemy import func, select

from app.config import settings
from app.core import marketo_sync
from app.core.marketo import connection_fingerprint
from app.database import SessionLocal
from app.models import MarketoConnection
from app.worker import sweep_marketo_eligibility
from tests.test_marketo_controls_hardening import (
    _activity,
    _actor,
    _claim,
    _connection,
    _get,
    _queued,
    marketo_on,  # noqa: F401 — the fixture
)
from tests.test_marketo_sync import PROGRAM, STATUS, _event, _sql, _state

NEW_URL = "https://new-mkto.example"


async def _current_connections() -> int:
    async with SessionLocal() as db:
        return (
            await db.execute(
                select(func.count())
                .select_from(MarketoConnection)
                .where(MarketoConnection.retired_at.is_(None))
            )
        ).scalar_one()


async def test_two_registrations_of_a_new_connection_at_once_disable_each_event_once(
    marketo_on, monkeypatch  # noqa: F811
):
    """The worker and a Check can register the new connection in the same moment; the event
    must take one disable, one generation step, and one activity row, not two."""
    actor = await _actor()
    await _connection()
    first = await _event(actor.id, marketo_on)
    second = await _event(actor.id, marketo_on)
    before = {e: await _get(e) for e in (first, second)}
    monkeypatch.setattr(settings, "marketo_base_url", NEW_URL)
    a, b = await asyncio.gather(_connection(), _connection())
    assert a == b
    assert await _current_connections() == 1
    for event_id in (first, second):
        event = await _get(event_id)
        assert (event.marketo_enabled, event.marketo_check_digest) == (False, None)
        assert event.marketo_config_generation == (
            before[event_id].marketo_config_generation + 1
        )
        assert event.configuration_revision == before[event_id].configuration_revision + 1
    rows = await _activity("event.marketo_settings_changed")
    assert sorted(r.target_id for r in rows) == sorted([first, second])


async def test_an_event_with_nothing_to_clear_is_left_alone(marketo_on, monkeypatch):  # noqa: F811
    actor = await _actor()
    await _connection()
    untouched = await _event(actor.id, marketo_on, enabled=False)
    before = await _get(untouched)
    monkeypatch.setattr(settings, "marketo_base_url", NEW_URL)
    await _connection()
    event = await _get(untouched)
    assert event.marketo_config_generation == before.marketo_config_generation
    assert event.configuration_revision == before.configuration_revision
    assert await _activity("event.marketo_settings_changed") == []


async def test_a_disabled_event_with_a_stored_check_loses_only_the_check(
    marketo_on, monkeypatch  # noqa: F811
):
    actor = await _actor()
    await _connection()
    event_id = await _event(actor.id, marketo_on)
    await _sql("UPDATE event SET marketo_enabled = false WHERE id = :id", id=event_id)
    monkeypatch.setattr(settings, "marketo_base_url", NEW_URL)
    await _connection()
    event = await _get(event_id)
    assert (event.marketo_enabled, event.marketo_checked_at, event.marketo_check_digest) == (
        False, None, None,
    )
    [row] = await _activity("event.marketo_settings_changed")
    assert set(row.changed_fields) == {"marketo_checked_at", "marketo_check_digest"}
    # The record names fields only: no program id, status, or connection value.
    text = repr((row.changed_fields, row.counts))
    for value in (str(PROGRAM), STATUS, NEW_URL, "mkto.example"):
        assert value not in text


async def test_a_dry_run_event_is_disabled_too_and_hands_out_no_work(
    marketo_on, monkeypatch  # noqa: F811
):
    """A dry run looks persons up in the instance, so it is attendee data going to the new
    destination as much as a live run is."""
    owner = (await _actor()).id
    event_id, lead_id = await _queued(owner, marketo_on, dry_run=True)
    monkeypatch.setattr(settings, "marketo_base_url", NEW_URL)
    await sweep_marketo_eligibility({})  # the worker's own registry update is the trigger
    assert (await _get(event_id)).marketo_enabled is False
    assert await _state(lead_id) == ("held", "disabled")
    assert await _claim() == []


async def test_marketo_off_then_on_under_a_new_instance_still_disables(
    marketo_on, monkeypatch  # noqa: F811
):
    """Switching Marketo off writes nothing to the registry, so the old connection is still
    current when it comes back under another instance: that return is a connection change."""
    owner = (await _actor()).id
    event_id, lead_id = await _queued(owner, marketo_on)
    monkeypatch.setattr(settings, "marketo_provider", "disabled")
    assert await _connection() is None
    assert (await _get(event_id)).marketo_enabled is True
    monkeypatch.setattr(settings, "marketo_provider", "stub")
    monkeypatch.setattr(settings, "marketo_base_url", NEW_URL)
    await sweep_marketo_eligibility({})
    event = await _get(event_id)
    assert (event.marketo_enabled, event.marketo_check_digest) == (False, None)
    assert await _state(lead_id) == ("held", "disabled")
    assert not marketo_sync.event_live(event, connection_fingerprint(settings))


async def test_marketo_off_then_on_under_the_same_instance_changes_nothing(
    marketo_on, monkeypatch  # noqa: F811
):
    owner = (await _actor()).id
    event_id, lead_id = await _queued(owner, marketo_on)
    before = await _get(event_id)
    monkeypatch.setattr(settings, "marketo_provider", "disabled")
    await sweep_marketo_eligibility({})
    monkeypatch.setattr(settings, "marketo_provider", "stub")
    await sweep_marketo_eligibility({})
    event = await _get(event_id)
    assert event.marketo_enabled is True
    assert event.marketo_check_digest == marketo_sync.check_digest(marketo_on, PROGRAM, STATUS)
    assert event.marketo_config_generation == before.marketo_config_generation
    assert await _state(lead_id) == ("queued", None)
    assert await _activity("event.marketo_settings_changed") == []
