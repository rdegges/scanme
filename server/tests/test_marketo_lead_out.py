"""LeadOut's additive Marketo fields (spec MKT-5, §7): `marketo_state`, `marketo_hold_reason`,
`marketo_last_attempt_at`, `pipeline_updated_at` (= the sync row's `updated_at`), and the
`marketo_suppressed` warning with its as-of, only while the event is enabled for Marketo.

No test reaches Marketo; rows the worker would write are seeded with SQL.
"""

import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from app.config import settings
from app.core.marketo import connection_fingerprint
from app.database import SessionLocal
from app.models import User
from app.worker import sweep_marketo_eligibility
from tests.helpers import auth, otp_login
from tests.test_marketo_sync import _event, _lead, _row, _sql

PIPELINE = (
    "marketo_state", "marketo_hold_reason", "marketo_last_attempt_at", "pipeline_updated_at",
)


@pytest.fixture
def marketo_on(monkeypatch):
    monkeypatch.setattr(settings, "marketo_provider", "stub")
    monkeypatch.setattr(settings, "marketo_base_url", "https://mkto.example")
    monkeypatch.setattr(settings, "marketo_client_id", "scanme-tests")
    return connection_fingerprint(settings)


async def _setup(client, fp, **event):
    headers = auth((await otp_login(client, "owner@example.com"))["access_token"])
    async with SessionLocal() as db:
        owner = (
            await db.execute(select(User.id).where(User.email == "owner@example.com"))
        ).scalar_one()
    return headers, owner, await _event(owner, fp, **event)


def _at(value: str | None) -> datetime | None:
    return None if value is None else datetime.fromisoformat(value)


async def test_a_lead_without_a_sync_row_reports_no_pipeline(client, marketo_on):
    headers, owner, event_id = await _setup(client, marketo_on, enabled=False)
    lead_id = await _lead(event_id, owner)
    await sweep_marketo_eligibility({})  # an event that is off gets no rows
    body = (await client.get(f"/v1/leads/{lead_id}", headers=headers)).json()
    assert {name: body[name] for name in PIPELINE} == dict.fromkeys(PIPELINE)
    assert body["warnings"] == []


async def test_the_fields_mirror_the_sync_row_on_detail_list_and_patch(client, marketo_on):
    headers, owner, event_id = await _setup(client, marketo_on)
    lead_id = await _lead(event_id, owner)
    await sweep_marketo_eligibility({})
    row = await _row(lead_id)
    body = (await client.get(f"/v1/leads/{lead_id}", headers=headers)).json()
    assert (body["marketo_state"], body["marketo_hold_reason"]) == ("queued", None)
    assert body["marketo_last_attempt_at"] is None
    assert _at(body["pipeline_updated_at"]) == row.updated_at
    assert body["warnings"] == []

    attempt = datetime(2026, 5, 4, 18, 30, tzinfo=UTC)
    await _sql(
        "UPDATE marketo_sync SET state = 'synced', phase = 'complete', last_attempt_at = :t, "
        "updated_at = :t WHERE lead_id = :id",
        t=attempt, id=lead_id,
    )
    [listed] = (await client.get(f"/v1/events/{event_id}/leads", headers=headers)).json()["leads"]
    assert listed["marketo_state"] == "synced"
    assert _at(listed["marketo_last_attempt_at"]) == attempt
    assert _at(listed["pipeline_updated_at"]) == attempt
    # The pipeline clock is the sync row's, independent of the lead's own updated_at.
    patched = (
        await client.patch(f"/v1/leads/{lead_id}", json={"notes": "Met at booth"}, headers=headers)
    ).json()
    assert patched["marketo_state"] == "synced"
    assert _at(patched["pipeline_updated_at"]) == attempt
    assert _at(patched["updated_at"]) != attempt


async def test_suppression_is_a_warning_with_its_as_of_only_while_the_event_is_enabled(
    client, marketo_on
):
    headers, owner, event_id = await _setup(client, marketo_on)
    lead_id = await _lead(event_id, owner)
    other = await _lead(event_id, owner, email="other@example.com")
    await sweep_marketo_eligibility({})
    attempt = datetime(2026, 5, 4, 18, 30, tzinfo=UTC)
    await _sql(
        "UPDATE marketo_sync SET state = 'held', hold_reason = 'marketo_suppressed', "
        "last_attempt_at = :t WHERE lead_id = :id",
        t=attempt, id=lead_id,
    )
    body = (await client.get(f"/v1/leads/{lead_id}", headers=headers)).json()
    assert (body["marketo_state"], body["marketo_hold_reason"]) == ("held", "marketo_suppressed")
    assert [(w["code"], _at(w["as_of"])) for w in body["warnings"]] == [
        ("marketo_suppressed", attempt)
    ]
    listed = {
        lead["id"]: lead
        for lead in (await client.get(f"/v1/events/{event_id}/leads", headers=headers)).json()[
            "leads"
        ]
    }
    assert [w["code"] for w in listed[str(lead_id)]["warnings"]] == ["marketo_suppressed"]
    assert listed[str(other)]["warnings"] == []

    # Turned off for the event: no further attempt will refresh the fact, so it is not shown
    # as a warning; the row's own state is still reported as it is.
    await _sql("UPDATE event SET marketo_enabled = false WHERE id = :id", id=event_id)
    body = (await client.get(f"/v1/leads/{lead_id}", headers=headers)).json()
    assert body["warnings"] == []
    assert body["marketo_hold_reason"] == "marketo_suppressed"


async def test_a_suppression_with_no_attempt_time_uses_the_row_time(client, marketo_on):
    headers, owner, event_id = await _setup(client, marketo_on)
    lead_id = await _lead(event_id, owner)
    await sweep_marketo_eligibility({})
    await _sql(
        "UPDATE marketo_sync SET state = 'held', hold_reason = 'marketo_suppressed' "
        "WHERE lead_id = :id",
        id=lead_id,
    )
    row = await _row(lead_id)
    body = (await client.get(f"/v1/leads/{lead_id}", headers=headers)).json()
    assert [_at(w["as_of"]) for w in body["warnings"]] == [row.updated_at]


async def test_members_read_the_same_fields(client, marketo_on):
    _, owner, event_id = await _setup(client, marketo_on)
    lead_id = await _lead(event_id, owner, email=f"{uuid.uuid4().hex[:8]}@example.com")
    await sweep_marketo_eligibility({})
    member = auth((await otp_login(client, "member@example.com"))["access_token"])
    body = (await client.get(f"/v1/leads/{lead_id}", headers=member)).json()
    assert body["marketo_state"] == "queued"


async def test_consent_and_marketo_warnings_share_one_list(client, marketo_on):
    headers, owner, event_id = await _setup(client, marketo_on)
    lead_id = await _lead(event_id, owner, email="both@example.com")
    other_event = await _event(owner, marketo_on, enabled=False)
    await _lead(
        other_event, owner, email="both@example.com", consent_decision="declined",
        consent_method="admin_declined", consent_basis="none",
    )
    await sweep_marketo_eligibility({})
    await _sql(
        "UPDATE marketo_sync SET state = 'held', hold_reason = 'marketo_suppressed', "
        "last_attempt_at = now() WHERE lead_id = :id",
        id=lead_id,
    )
    body = (await client.get(f"/v1/leads/{lead_id}", headers=headers)).json()
    assert [w["code"] for w in body["warnings"]] == ["prior_decline", "marketo_suppressed"]
