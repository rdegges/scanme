"""Pressure on the correction precondition, the keyset cursor, and the writeback paths
(spec LEAD-1, scenario 12).

Companion to tests/test_lead_corrections.py: that file proves the contract on a quiet row,
this one proves it still holds when two admins save at the same instant, when a client spells
`expected_updated_at` in another time zone, when the worker gives up on an extraction, and
when the page marker in the URL has been rewritten by hand.
"""

import asyncio
import base64
import json
import re
import uuid
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from app.core import leads as corrections
from app.database import SessionLocal
from app.deps import CurrentUser
from app.models import AdminActivity, Event, ExtractionJob, Lead
from tests.helpers import auth, create_event, otp_login

_UUID_TEXT = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


async def _setup(client):
    token = (await otp_login(client, "owner@example.com"))["access_token"]
    headers = auth(token)
    event_id = (await create_event(client, token))["id"]
    return headers, event_id


async def _owner_id(client, headers) -> uuid.UUID:
    users = (await client.get("/v1/users", headers=headers)).json()
    return uuid.UUID(next(u["id"] for u in users if u["role"] == "owner"))


async def _ingest(client, headers, event_id, captured_at="2026-05-04T10:00:00-07:00", **fields):
    key = str(uuid.uuid4())
    body = {
        "client_uuid": key,
        "captured_at": captured_at,
        "source_type": "manual",
        **fields,
    }
    response = await client.post(
        f"/v1/events/{event_id}/leads",
        json=body,
        headers={**headers, "Idempotency-Key": key},
    )
    assert response.status_code in (200, 201), response.text
    return response.json()


async def test_two_admins_saving_at_once_leave_one_change_and_one_conflict(client):
    """The row lock serializes the two transactions and the loser re-reads under the lock, so
    exactly one correction lands, the other is `LeadChanged`, and the history has one row."""
    headers, event_id = await _setup(client)
    lead = await _ingest(client, headers, event_id, email="ada@example.com", company="Original")
    owner = await _owner_id(client, headers)
    expected = datetime.fromisoformat(lead["updated_at"])

    async def save(value: str) -> str:
        async with SessionLocal() as db, db.begin():
            try:
                await corrections.correct(
                    db,
                    actor=CurrentUser(id=owner, role="owner"),
                    request_id="t",
                    lead_id=uuid.UUID(lead["id"]),
                    expected_updated_at=expected,
                    changes={"company": value},
                    custom_values=None,
                )
                return "saved"
            except corrections.LeadChanged:
                return "conflict"

    outcomes = sorted(await asyncio.gather(save("Analytical"), save("Difference")))
    assert outcomes == ["conflict", "saved"]
    after = (await client.get(f"/v1/leads/{lead['id']}", headers=headers)).json()
    assert after["company"] in ("Analytical", "Difference")
    assert after["updated_at"] > lead["updated_at"]
    async with SessionLocal() as db:
        rows = (
            (
                await db.execute(
                    select(AdminActivity).where(AdminActivity.action == "lead.corrected")
                )
            )
            .scalars()
            .all()
        )
        # The refused transaction rolled back, so it left no history behind.
        assert len(rows) == 1, [r.changed_fields for r in rows]
        assert set(rows[0].changed_fields) == {"company"}


@pytest.mark.parametrize(
    "spelling",
    ["as_sent", "explicit_utc_offset", "another_zone", "naive", "space_separated"],
)
async def test_a_precondition_is_accepted_however_the_client_spells_the_instant(client, spelling):
    """The same instant written `…Z`, `+00:00`, in Tokyo's offset, naive, or space-separated is
    the same precondition. A client that re-serializes the timestamp must not be told its save
    is stale."""
    headers, event_id = await _setup(client)
    lead = await _ingest(client, headers, event_id, email=f"{spelling}@example.com")
    exact = datetime.fromisoformat(lead["updated_at"])
    value = {
        "as_sent": lead["updated_at"],
        "explicit_utc_offset": exact.isoformat(),
        "another_zone": exact.astimezone(ZoneInfo("Asia/Tokyo")).isoformat(),
        "naive": exact.replace(tzinfo=None).isoformat(),
        "space_separated": exact.isoformat(sep=" "),
    }[spelling]
    response = await client.patch(
        f"/v1/leads/{lead['id']}",
        json={"notes": "checked", "expected_updated_at": value},
        headers=headers,
    )
    assert response.status_code == 200, (value, response.text)


async def test_a_precondition_one_microsecond_off_in_either_direction_is_refused(client):
    headers, event_id = await _setup(client)
    lead = await _ingest(client, headers, event_id, email="ada@example.com")
    exact = datetime.fromisoformat(lead["updated_at"])
    for drift in (timedelta(microseconds=-1), timedelta(microseconds=1)):
        response = await client.patch(
            f"/v1/leads/{lead['id']}",
            json={"notes": "x", "expected_updated_at": (exact + drift).isoformat()},
            headers=headers,
        )
        assert response.status_code == 409, (drift, response.text)
    unchanged = (await client.get(f"/v1/leads/{lead['id']}", headers=headers)).json()
    assert unchanged["updated_at"] == lead["updated_at"] and unchanged["notes"] is None


async def test_a_terminal_extraction_failure_moves_updated_at_so_an_open_form_conflicts(client):
    """`_finalize` is the worker's give-up path (retries exhausted / cancelled). It flips the
    lead into review, so an admin form read before it is stale and must not overwrite it."""
    from app.worker import _finalize

    headers, event_id = await _setup(client)
    lead = await _ingest(client, headers, event_id, email="ada@example.com", last_name="L")
    before = lead["updated_at"]
    async with SessionLocal() as db, db.begin():
        job = ExtractionJob(
            lead_id=uuid.UUID(lead["id"]),
            image_object_key="owner/none.jpg",
            state="running",
            attempts=3,
        )
        db.add(job)
        await db.flush()
        job_id = job.id
    await _finalize(
        job_id, uuid.UUID(lead["id"]), lead_state="failed", job_state="failed", error="gave up"
    )
    after = (await client.get(f"/v1/leads/{lead['id']}", headers=headers)).json()
    assert after["updated_at"] > before and after["needs_review"] is True
    stale = await client.patch(
        f"/v1/leads/{lead['id']}",
        json={"needs_review": False, "expected_updated_at": before},
        headers=headers,
    )
    assert stale.status_code == 409, stale.text


async def test_the_page_marker_walks_rows_that_all_share_one_timestamp(client, db_session):
    """Keyset paging at the smallest page size over rows the sort key cannot tell apart by
    time: every row is visited once, in descending id order, and the last page stops."""
    headers, event_id = await _setup(client)
    created = {
        (await _ingest(client, headers, event_id, email=f"same{i}@example.com"))["id"]
        for i in range(5)
    }
    event = (
        await db_session.execute(select(Event).where(Event.id == uuid.UUID(event_id)))
    ).scalar_one()
    seen: list[str] = []
    cursor = None
    for _ in range(6):
        page = await corrections.list_page(
            db_session, event, corrections.Filters(), cursor=cursor, limit=1
        )
        assert page.matching == 5 and page.total_primary == 5
        seen += [str(row.id) for row in page.rows]
        cursor = page.next_cursor
        if cursor is None:
            break
    assert cursor is None
    assert len(seen) == 5 and set(seen) == created
    assert seen == sorted(seen, reverse=True)  # ties break on id, descending


async def test_the_page_marker_carries_no_attendee_data(client, db_session):
    headers, event_id = await _setup(client)
    await _ingest(
        client, headers, event_id, email="ada@example.com", first_name="Ada", company="Analytical"
    )
    await _ingest(client, headers, event_id, email="bob@example.com", first_name="Bob")
    event = (
        await db_session.execute(select(Event).where(Event.id == uuid.UUID(event_id)))
    ).scalar_one()
    page = await corrections.list_page(db_session, event, corrections.Filters(), limit=1)
    decoded = base64.urlsafe_b64decode(
        page.next_cursor + "=" * (-len(page.next_cursor) % 4)
    ).decode()
    # The marker carries a random row UUID, and lowercase hex can spell "ada" (about 1 run
    # in 150 failed on that). A UUID holds no attendee data, so blank the UUIDs first.
    residue = _UUID_TEXT.sub("<uuid>", decoded)
    for secret in ("ada", "bob", "Analytical", "example.com"):
        assert secret not in residue, decoded


async def test_a_rewritten_page_marker_cannot_cross_the_event_or_the_record_class(
    client, db_session
):
    """The marker only moves the keyset window; it is never a filter of its own. A hand-made
    marker still sees this event's primary rows and nothing else."""
    token = (await otp_login(client, "owner@example.com"))["access_token"]
    headers = auth(token)
    mine = (await create_event(client, token))["id"]
    theirs = (await create_event(client, token, name="Another event"))["id"]
    await _ingest(client, headers, mine, email="mine@example.com")
    await _ingest(client, headers, theirs, email="theirs@example.com")
    duplicate = Lead(
        event_id=uuid.UUID(mine),
        captured_by=await _owner_id(client, headers),
        client_uuid=uuid.uuid4(),
        captured_at=datetime.fromisoformat("2026-05-04T12:00:00-07:00"),
        source_type="photo",
        dedup_state="duplicate",
        email="mine@example.com",
    )
    db_session.add(duplicate)
    await db_session.commit()
    event = (
        await db_session.execute(select(Event).where(Event.id == uuid.UUID(mine)))
    ).scalar_one()

    def marker(payload) -> str:
        return base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")

    forged = marker(["2099-12-31T23:59:59+00:00", str(uuid.uuid4())])
    page = await corrections.list_page(db_session, event, corrections.Filters(), cursor=forged)
    assert [row.email for row in page.rows] == ["mine@example.com"]
    duplicates = await corrections.list_page(
        db_session, event, corrections.Filters(duplicates=True), cursor=forged
    )
    assert [row.id for row in duplicates.rows] == [duplicate.id]
    for unusable in (
        marker({"captured_at": "2026-05-04T10:00:00+00:00"}),
        marker(["2026-05-04T10:00:00+00:00", "not-a-uuid"]),
        marker([None, None]),
        marker(5),
        "%%%",
        "!" * 40,
    ):
        with pytest.raises(corrections.LeadInvalid):
            await corrections.list_page(
                db_session, event, corrections.Filters(), cursor=unusable
            )


async def test_a_correction_refuses_a_field_id_from_another_event(client, db_session):
    """`correct` looks the answer key up server-side. A field id belonging to a different event
    must be refused, not silently attached: an orphaned answer would carry a foreign key into
    this event's export."""
    token = (await otp_login(client, "owner@example.com"))["access_token"]
    headers = auth(token)
    mine = (await create_event(client, token))["id"]
    theirs = (await create_event(client, token, name="Another event"))["id"]
    foreign = (
        await client.post(
            f"/v1/events/{theirs}/custom-fields",
            json={"key": "interest", "label": "Interest", "field_type": "text"},
            headers=headers,
        )
    ).json()
    lead = await _ingest(client, headers, mine, email="ada@example.com")
    response = await client.patch(
        f"/v1/leads/{lead['id']}",
        json={
            "custom_values": [
                {"field_id": foreign["id"], "key": "interest", "value": "smuggled"}
            ]
        },
        headers=headers,
    )
    assert response.status_code == 422, response.text
    assert "unknown custom field id" in response.json()["detail"]
    after = (await client.get(f"/v1/leads/{lead['id']}", headers=headers)).json()
    assert after["custom_values"] == []
    # A made-up id is the same answer, and the message names it rather than guessing a key.
    invented = str(uuid.uuid4())
    response = await client.patch(
        f"/v1/leads/{lead['id']}",
        json={"custom_values": [{"field_id": invented, "key": "interest", "value": "x"}]},
        headers=headers,
    )
    assert response.status_code == 422 and invented in response.json()["detail"]


async def test_core_refuses_a_change_set_no_transport_can_build(client):
    """Both transports filter the change set before calling `correct`, so these refusals are
    the core's own last line. They are reached directly, the way a future caller would."""
    headers, event_id = await _setup(client)
    lead = await _ingest(client, headers, event_id, email="ada@example.com")
    owner = await _owner_id(client, headers)
    actor = CurrentUser(id=owner, role="owner")
    for changes, fragment in (
        ({"dedup_state": "duplicate"}, "unknown field(s): dedup_state"),
        ({"id": str(uuid.uuid4()), "event_id": str(uuid.uuid4())}, "event_id, id"),
        ({"hot_flag": None}, "hot_flag cannot be null"),
        ({"needs_review": None}, "needs_review cannot be null"),
    ):
        async with SessionLocal() as db, db.begin():
            with pytest.raises(corrections.LeadInvalid) as raised:
                await corrections.correct(
                    db,
                    actor=actor,
                    request_id="t",
                    lead_id=uuid.UUID(lead["id"]),
                    expected_updated_at=None,
                    changes=dict(changes),
                    custom_values=None,
                )
            assert fragment in str(raised.value)
    after = (await client.get(f"/v1/leads/{lead['id']}", headers=headers)).json()
    assert after["updated_at"] == lead["updated_at"]


async def test_core_refuses_an_export_format_neither_transport_offers(client, db_session):
    headers, event_id = await _setup(client)
    event = (
        await db_session.execute(select(Event).where(Event.id == uuid.UUID(event_id)))
    ).scalar_one()
    from app.core import export as exports

    for fmt in ("xlsx", "CSV", "", "csv,json"):
        with pytest.raises(exports.ExportInvalid):
            await exports.generate_export(
                db_session,
                event,
                fmt,
                actor=CurrentUser(id=await _owner_id(client, headers), role="owner"),
                request_id="t",
            )
    exports = (
        await db_session.execute(
            select(AdminActivity).where(AdminActivity.action.like("export.%"))
        )
    ).scalars().all()
    assert exports == []  # a refused format generates nothing and records nothing


@pytest.mark.parametrize(
    "value,text",
    [
        (None, ""),
        ("plain", "plain"),
        (True, "Yes"),
        (False, "No"),
        (12000, "12000"),
        (["Go", "Python"], "Go, Python"),
        ({"tier": "Gold"}, '{"tier": "Gold"}'),
        (["Ausrüstung", "日本"], "Ausrüstung, 日本"),
        ({"note": "Ausrüstung"}, '{"note": "Ausrüstung"}'),
    ],
)
def test_a_stored_answer_renders_as_readable_text_for_every_stored_shape(value, text):
    """`as_text` renders retired answers into a read-only cell. Every shape the phone can store
    has to come out readable, and non-ASCII must not be escaped into \\u sequences."""
    assert corrections.as_text(value) == text
