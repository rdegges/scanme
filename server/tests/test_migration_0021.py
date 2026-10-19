"""Migration 0021 (enrichment jobs, the quota, the event switch), fresh and on a populated 0020
database, down and up again.

A scratch database (the suite database name + `_m0021`) is migrated by a real Alembic process.
Existing events get auto-enrich off, a lead keeps at most one open job, and the downgrade removes
every table and column it added. The database is dropped afterwards.
"""

import asyncio
import os
import subprocess
import sys
import uuid
from datetime import UTC, date, datetime

import asyncpg
import pytest

from tests import test_migration_0020 as m

SCRATCH = m.SCRATCH.removesuffix("_m0020") + "_m0021"
TABLES = {"enrichment_job", "enrichment_quota"}
ADMIN_URL = m._swap(m.ADMIN_URL, SCRATCH)
APP_URL = m._swap(m.APP_URL, SCRATCH)
PG_URL = ADMIN_URL.replace("+asyncpg", "")
_DROP = (
    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
    f"WHERE datname = '{SCRATCH}' AND pid <> pg_backend_pid()",
    f'DROP DATABASE IF EXISTS "{SCRATCH}"',
)


def _sql(fn):
    async def run():
        conn = await asyncpg.connect(PG_URL)
        try:
            return await fn(conn)
        finally:
            await conn.close()

    return asyncio.run(run())


def _alembic(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=m.ROOT,
        env={**os.environ, "DATABASE_URL": APP_URL, "ADMIN_DATABASE_URL": ADMIN_URL},
        capture_output=True,
        text=True,
        timeout=180,
    )


@pytest.fixture
def scratch_db():
    m._maintenance(*_DROP, f'CREATE DATABASE "{SCRATCH}"')
    try:
        yield
    finally:
        m._maintenance(*_DROP)


async def _schema(conn) -> tuple[set[str], bool]:
    tables = {
        r["table_name"]
        for r in await conn.fetch(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'"
        )
    }
    column = await conn.fetchval(
        "SELECT count(*) FROM information_schema.columns "
        "WHERE table_name = 'event' AND column_name = 'auto_enrich'"
    )
    return tables & TABLES, bool(column)


def test_0021_on_a_fresh_database(scratch_db):
    up = _alembic("upgrade", "head")
    assert up.returncode == 0, up.stderr
    assert _sql(_schema) == (TABLES, True)


def test_0021_on_a_populated_0020_database_and_back(scratch_db):
    up = _alembic("upgrade", "0020")
    assert up.returncode == 0, up.stderr
    event_id, lead_id = uuid.uuid4(), uuid.uuid4()

    async def seed(conn):
        user = await conn.fetchval(
            "INSERT INTO app_user (id, email, role) VALUES ($1, 'owner@example.com', 'owner') "
            "RETURNING id",
            uuid.uuid4(),
        )
        await conn.execute(
            "INSERT INTO event (id, name, timezone, starts_at, created_by) "
            "VALUES ($1, 'Old Booth', 'UTC', $2, $3)",
            event_id, date(2026, 5, 4), user,
        )
        await conn.execute(
            "INSERT INTO lead (id, event_id, captured_by, client_uuid, last_name, captured_at) "
            "VALUES ($1, $2, $3, $4, 'Lane', $5)",
            lead_id, event_id, user, uuid.uuid4(), datetime(2026, 5, 4, tzinfo=UTC),
        )

    _sql(seed)
    up = _alembic("upgrade", "0021")
    assert up.returncode == 0, up.stderr
    assert _sql(_schema) == (TABLES, True)

    async def check(conn):
        assert await conn.fetchval("SELECT auto_enrich FROM event WHERE id = $1", event_id) is False
        insert = "INSERT INTO enrichment_job (id, lead_id, state) VALUES ($1, $2, $3)"
        await conn.execute(insert, uuid.uuid4(), lead_id, "queued")
        with pytest.raises(asyncpg.UniqueViolationError):
            await conn.execute(insert, uuid.uuid4(), lead_id, "running")
        await conn.execute(insert, uuid.uuid4(), lead_id, "skipped")  # closed jobs may repeat
        with pytest.raises(asyncpg.CheckViolationError):
            await conn.execute(insert, uuid.uuid4(), lead_id, "verified")
        with pytest.raises(asyncpg.CheckViolationError):
            await conn.execute(
                "INSERT INTO enrichment_job (id, lead_id, state, candidates) "
                "VALUES ($1, $2, 'done', '[1, 2, 3, 4]'::jsonb)",
                uuid.uuid4(), lead_id,
            )
        await conn.execute("DELETE FROM lead WHERE id = $1", lead_id)
        assert await conn.fetchval("SELECT count(*) FROM enrichment_job") == 0

    _sql(check)
    down = _alembic("downgrade", "0020")
    assert down.returncode == 0, down.stderr
    assert _sql(_schema) == (set(), False)
    up = _alembic("upgrade", "0021")
    assert up.returncode == 0, up.stderr
    assert _sql(_schema) == (TABLES, True)
