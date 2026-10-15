"""Migration 0019 on a populated 0018 database (spec CON-3, §7 migration sequence).

A scratch database (the suite database name + `_m0019`) is stamped at 0018 by a real Alembic
process, filled with leads in every pre-consent state, and upgraded. The test checks the
backfill mapping and that no evidence is invented, that the expand step still accepts an old
build's `explicit_toggle` write, that new evidence can be written, and that a downgrade refuses
while new evidence exists and round-trips once it is gone. The database is dropped afterwards.
"""

import asyncio
import os
import subprocess
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path

import asyncpg
import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRATCH = os.environ.get("SCANME_TEST_DB", "scanme_test") + "_m0019"


def _swap(url: str, name: str) -> str:
    return url.rsplit("/", 1)[0] + "/" + name


ADMIN_URL = _swap(os.environ["ADMIN_DATABASE_URL"], SCRATCH)
APP_URL = _swap(os.environ["DATABASE_URL"], SCRATCH)
PG_URL = ADMIN_URL.replace("+asyncpg", "")


async def _maintenance(statement_sql: list[str]) -> None:
    conn = await asyncpg.connect(_swap(PG_URL, "postgres"))
    try:
        for sql in statement_sql:
            await conn.execute(sql)
    finally:
        await conn.close()


def _drop_sql() -> list[str]:
    return [
        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
        f"WHERE datname = '{SCRATCH}' AND pid <> pg_backend_pid()",
        f'DROP DATABASE IF EXISTS "{SCRATCH}"',
    ]


@pytest.fixture
def scratch_db():
    asyncio.run(_maintenance([*_drop_sql(), f'CREATE DATABASE "{SCRATCH}"']))
    try:
        yield
    finally:
        asyncio.run(_maintenance(_drop_sql()))


def _alembic(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=ROOT,
        env={**os.environ, "DATABASE_URL": APP_URL, "ADMIN_DATABASE_URL": ADMIN_URL},
        capture_output=True,
        text=True,
        timeout=180,
    )


def _sql(fn):
    async def run():
        conn = await asyncpg.connect(PG_URL)
        try:
            return await fn(conn)
        finally:
            await conn.close()

    return asyncio.run(run())


USER = uuid.uuid4()
EVENT = uuid.uuid4()
T = datetime(2026, 5, 4, 17, 0, tzinfo=UTC)
# Every combination the 0018 schema allows for consent, plus a duplicate and an emailless row.
LEGACY = {
    "li_default": ("legitimate_interest", "event_default", None, "primary", "li@example.com"),
    "consent_default": ("consent", "event_default", None, "primary", "c@example.com"),
    "none_default": ("none", "event_default", None, "primary", "none@example.com"),
    "toggled": ("consent", "explicit_toggle", T, "primary", "toggled@example.com"),
    "toggled_none": ("none", "explicit_toggle", T, "primary", "odd@example.com"),
    "toggled_dup": ("consent", "explicit_toggle", T, "duplicate", "toggled@example.com"),
    "emailless": ("legitimate_interest", "event_default", None, "primary", None),
}


async def _populate(conn):
    await conn.execute(
        "INSERT INTO app_user (id, email, role) VALUES ($1, 'owner@example.com', 'owner')", USER
    )
    await conn.execute(
        "INSERT INTO event (id, name, timezone, starts_at, created_by) "
        "VALUES ($1, 'Fictional Expo', 'UTC', '2026-05-04', $2)",
        EVENT,
        USER,
    )
    ids = {}
    for name, (basis, method, stamp, dedup, email) in LEGACY.items():
        ids[name] = uuid.uuid4()
        await conn.execute(
            "INSERT INTO lead (id, event_id, captured_by, client_uuid, email, consent_basis, "
            "consent_method, notice_version, consent_timestamp, dedup_state, captured_at) "
            "VALUES ($1, $2, $3, $4, $5, $6, $7, 'v1', $8, $9, $10)",
            ids[name], EVENT, USER, uuid.uuid4(), email, basis, method, stamp, dedup, T,
        )
    return ids


async def _leads(conn):
    rows = await conn.fetch("SELECT * FROM lead")
    return {row["id"]: dict(row) for row in rows}


def _insert_lead(method: str, decision: str | None = None, notice=None):
    async def run(conn):
        lead_id = uuid.uuid4()
        columns = "id, event_id, captured_by, client_uuid, consent_method, captured_at"
        values = [lead_id, EVENT, USER, uuid.uuid4(), method, T]
        if decision is not None:
            columns += ", consent_decision, consent_notice_id, consent_decided_by"
            values += [decision, notice, USER]
        marks = ", ".join(f"${i}" for i in range(1, len(values) + 1))
        await conn.execute(f"INSERT INTO lead ({columns}) VALUES ({marks})", *values)
        return lead_id

    return run


def test_upgrade_from_a_populated_0018_maps_states_without_inventing_evidence(scratch_db):
    stamped = _alembic("upgrade", "0018")
    assert stamped.returncode == 0, stamped.stderr
    ids = _sql(_populate)
    before = _sql(_leads)

    upgraded = _alembic("upgrade", "0019")
    assert upgraded.returncode == 0, upgraded.stderr
    after = _sql(_leads)
    for name, lead_id in ids.items():
        old, new = before[lead_id], after[lead_id]
        toggled = old["consent_method"] == "explicit_toggle"
        assert new["consent_decision"] == ("granted" if toggled else "not_asked"), name
        assert new["consent_method"] == ("legacy_toggle" if toggled else old["consent_method"])
        # No invented evidence: basis, device time, and notice label are as they were.
        for column in ("consent_basis", "consent_timestamp", "notice_version", "updated_at"):
            assert new[column] == old[column], (name, column)
        assert new["consent_notice_id"] is None and new["consent_decided_by"] is None, name
        assert new["consent_recorded_at"] is None, name
    mode = _sql(lambda c: c.fetchval("SELECT consent_mode FROM event WHERE id = $1", EVENT))
    assert mode == "event_default"

    # Expand step: an old build still serving during the deploy writes explicit_toggle.
    old_write = _sql(_insert_lead("explicit_toggle"))
    row = _sql(lambda c: c.fetchrow("SELECT * FROM lead WHERE id = $1", old_write))
    assert (row["consent_method"], row["consent_decision"]) == ("explicit_toggle", "not_asked")
    # New evidence can be written; an unknown method still cannot.
    notice = uuid.uuid4()
    _sql(
        lambda c: c.execute(
            "INSERT INTO consent_notice (id, region_key, title, body, agree_label, privacy_url, "
            "version, privacy_notice_version, created_by) VALUES ($1, 'eu', 'Fictional notice', "
            "'Made-up test wording, not legal text.', 'Okay', "
            "'https://privacy.example.test/fictional', 'm-1', 'pn-m-1', $2)",
            notice,
            USER,
        )
    )
    later = _sql(_insert_lead("attendee_screen_later", "granted", notice))
    method = _sql(lambda c: c.fetchval("SELECT consent_method FROM lead WHERE id = $1", later))
    assert method == "attendee_screen_later"
    with pytest.raises(asyncpg.CheckViolationError):
        _sql(_insert_lead("rep_said_so"))
    with pytest.raises(asyncpg.CheckViolationError):
        _sql(_insert_lead("event_default", "maybe"))

    # Downgrade refuses while a lead holds a decision that cannot survive the round trip: new
    # evidence, or a held legacy toggle that a second upgrade would turn into a grant...
    held_toggle = _sql(_insert_lead("legacy_toggle", "pending"))
    for blocker in (later, held_toggle):
        refused = _alembic("downgrade", "0018")
        assert refused.returncode != 0
        assert "cannot represent" in refused.stderr
        assert _sql(lambda c: c.fetchval("SELECT version_num FROM alembic_version")) == "0019"
        _sql(lambda c, lead_id=blocker: c.execute("DELETE FROM lead WHERE id = $1", lead_id))
    # ...and round-trips once they are gone: 0019 -> 0018 -> 0019 gives the same mapping.
    down = _alembic("downgrade", "0018")
    assert down.returncode == 0, down.stderr
    restored = _sql(_leads)
    for name, lead_id in ids.items():
        assert restored[lead_id]["consent_method"] == before[lead_id]["consent_method"], name
        assert "consent_decision" not in restored[lead_id]
    assert restored[old_write]["consent_method"] == "explicit_toggle"
    up_again = _alembic("upgrade", "0019")
    assert up_again.returncode == 0, up_again.stderr
    again = _sql(_leads)
    for lead_id in ids.values():
        assert (again[lead_id]["consent_method"], again[lead_id]["consent_decision"]) == (
            after[lead_id]["consent_method"], after[lead_id]["consent_decision"],
        )
    assert (again[old_write]["consent_method"], again[old_write]["consent_decision"]) == (
        "legacy_toggle", "granted",
    )
