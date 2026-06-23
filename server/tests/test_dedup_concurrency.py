"""Verify the ON CONFLICT DO NOTHING dedup the concurrent-ingest path relies on.

Simulates a concurrent insert that slipped past the in-Python pre-check: a duplicate
client_uuid insert must be skipped (no duplicate row) without poisoning the transaction,
so the ingest handler can re-query and return the winner instead of 500ing.
"""

import uuid
from datetime import UTC, datetime

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert

from tests.helpers import auth, create_event, create_team, otp_login


async def test_duplicate_insert_is_skipped_via_on_conflict(client):
    owner = await otp_login(client, "owner@snyk.io")
    team = await create_team(client, owner["access_token"], name="Snyk")
    token = team["access_token"]
    tenant_id = team["team"]["id"]
    user_id = (await client.get("/v1/me", headers=auth(token))).json()["id"]
    event = await create_event(client, token)

    cu = str(uuid.uuid4())
    body = {
        "client_uuid": cu,
        "captured_at": "2026-05-04T10:00:00-07:00",
        "email": "a@b.io",
        "first_name": "A",
        "last_name": "B",
        "company": "C",
    }
    r = await client.post(
        f"/v1/events/{event['id']}/leads", json=body, headers={**auth(token), "Idempotency-Key": cu}
    )
    assert r.status_code == 201

    from app.database import SessionLocal
    from app.models import Lead

    async with SessionLocal() as s, s.begin():
        await s.execute(text("SELECT set_config('app.current_tenant', :t, true)"), {"t": tenant_id})
        stmt = (
            pg_insert(Lead)
            .values(
                tenant_id=uuid.UUID(tenant_id),
                event_id=uuid.UUID(event["id"]),
                captured_by=uuid.UUID(user_id),
                client_uuid=uuid.UUID(cu),  # duplicate -> conflicts
                captured_at=datetime(2026, 5, 4, 17, 0, tzinfo=UTC),
            )
            .on_conflict_do_nothing()
            .returning(Lead.id)
        )
        new_id = (await s.execute(stmt)).scalar_one_or_none()
        assert new_id is None  # conflict skipped; nothing inserted

        # The transaction is still usable, and there is exactly one row for this client_uuid.
        rows = (
            (await s.execute(select(Lead).where(Lead.client_uuid == uuid.UUID(cu)))).scalars().all()
        )
        assert len(rows) == 1
