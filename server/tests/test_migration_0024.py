"""Migration 0024 (the event's program as Check saw it) on a populated 0023 database, down and
up again.

A scratch database (the suite database name + `_m0024`) is migrated by a real Alembic process.
An existing event keeps its Marketo settings and gets the six columns empty, and the downgrade
removes them. The database is dropped afterwards.
"""

import asyncio
import os
import subprocess
import sys
import uuid
from datetime import date

import asyncpg
import pytest

from tests import test_migration_0020 as m

SCRATCH = m.SCRATCH.removesuffix("_m0020") + "_m0024"
COLUMNS = {
    "marketo_program_name",
    "marketo_program_type",
    "marketo_program_channel",
    "marketo_program_url",
    "marketo_sfdc_campaign_id",
    "marketo_sfdc_campaign_name",
}
ADMIN_URL = m._swap(m.ADMIN_URL, SCRATCH)
APP_URL = m._swap(m.APP_URL, SCRATCH)
PG_URL = ADMIN_URL.replace("+asyncpg", "")
_DROP = (
    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
    f"WHERE datname = '{SCRATCH}' AND pid <> pg_backend_pid()",
    f'DROP DATABASE IF EXISTS "{SCRATCH}"',
)


def _run(fn):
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


async def _columns(conn) -> set[str]:
    rows = await conn.fetch(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = 'public' AND table_name = 'event'"
    )
    return {r["column_name"] for r in rows} & COLUMNS


def test_0024_on_a_populated_0023_database_and_back(scratch_db):
    up = _alembic("upgrade", "0023")
    assert up.returncode == 0, up.stderr
    user, event = uuid.uuid4(), uuid.uuid4()

    async def seed(conn):
        await conn.execute(
            "INSERT INTO app_user (id, email, role) VALUES ($1, 'owner@example.com', 'owner')",
            user,
        )
        await conn.execute(
            "INSERT INTO event (id, name, timezone, starts_at, created_by, marketo_program_id, "
            "marketo_member_status) VALUES ($1, 'Booth', 'UTC', $2, $3, 4821, 'Visited Booth')",
            event, date(2026, 11, 18), user,
        )

    _run(seed)
    up = _alembic("upgrade", "0024")
    assert up.returncode == 0, up.stderr
    assert _run(_columns) == COLUMNS

    async def check(conn):
        row = await conn.fetchrow("SELECT * FROM event WHERE id = $1", event)
        assert (row["marketo_program_id"], row["marketo_member_status"]) == (4821, "Visited Booth")
        assert all(row[column] is None for column in COLUMNS)
        await conn.execute(
            "UPDATE event SET marketo_program_name = 'evt_261118_example_summit', "
            "marketo_sfdc_campaign_id = NULL WHERE id = $1",
            event,
        )

    _run(check)
    down = _alembic("downgrade", "0023")
    assert down.returncode == 0, down.stderr
    assert _run(_columns) == set()
    up = _alembic("upgrade", "head")
    assert up.returncode == 0, up.stderr
    assert _run(_columns) == COLUMNS
