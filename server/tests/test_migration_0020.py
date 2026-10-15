"""Migration 0020 (the Marketo schema) on a populated 0019 database, down and up again.

A scratch database (the suite database name + `_m0020`) is migrated by a real Alembic process.
Existing events get Marketo off, and the downgrade removes every table and column it added.
The database is dropped afterwards.
"""

import asyncio
import os
import subprocess
import sys
import uuid
from datetime import date
from pathlib import Path

import asyncpg
import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRATCH = os.environ.get("SCANME_TEST_DB", "scanme_test") + "_m0020"
TABLES = {"marketo_connection", "marketo_person", "marketo_sync"}
EVENT_COLUMNS = {
    "marketo_enabled", "marketo_program_id", "marketo_member_status", "marketo_dry_run",
    "marketo_config_generation", "marketo_checked_at", "marketo_check_digest",
}


def _swap(url: str, name: str) -> str:
    return url.rsplit("/", 1)[0] + "/" + name


ADMIN_URL = _swap(os.environ["ADMIN_DATABASE_URL"], SCRATCH)
APP_URL = _swap(os.environ["DATABASE_URL"], SCRATCH)
PG_URL = ADMIN_URL.replace("+asyncpg", "")


def _sql(fn):
    async def run():
        conn = await asyncpg.connect(PG_URL)
        try:
            return await fn(conn)
        finally:
            await conn.close()

    return asyncio.run(run())


def _maintenance(*statements: str) -> None:
    async def run():
        conn = await asyncpg.connect(_swap(PG_URL, "postgres"))
        try:
            for sql in statements:
                await conn.execute(sql)
        finally:
            await conn.close()

    asyncio.run(run())


_DROP = (
    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
    f"WHERE datname = '{SCRATCH}' AND pid <> pg_backend_pid()",
    f'DROP DATABASE IF EXISTS "{SCRATCH}"',
)


@pytest.fixture
def scratch_db():
    _maintenance(*_DROP, f'CREATE DATABASE "{SCRATCH}"')
    try:
        yield
    finally:
        _maintenance(*_DROP)


def _alembic(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=ROOT,
        env={**os.environ, "DATABASE_URL": APP_URL, "ADMIN_DATABASE_URL": ADMIN_URL},
        capture_output=True,
        text=True,
        timeout=180,
    )


async def _schema(conn) -> tuple[set[str], set[str]]:
    tables = {
        r["table_name"]
        for r in await conn.fetch(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'"
        )
    }
    columns = {
        r["column_name"]
        for r in await conn.fetch(
            "SELECT column_name FROM information_schema.columns WHERE table_name = 'event'"
        )
    }
    return tables & TABLES, columns & EVENT_COLUMNS


def test_0020_adds_the_marketo_schema_with_marketo_off_and_downgrades_cleanly(scratch_db):
    up = _alembic("upgrade", "0019")
    assert up.returncode == 0, up.stderr
    event_id = uuid.uuid4()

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

    _sql(seed)
    up = _alembic("upgrade", "0020")
    assert up.returncode == 0, up.stderr
    assert _sql(_schema) == (TABLES, EVENT_COLUMNS)

    async def event_row(conn):
        return dict(await conn.fetchrow("SELECT * FROM event WHERE id = $1", event_id))

    row = _sql(event_row)
    assert (row["marketo_enabled"], row["marketo_dry_run"]) == (False, False)
    assert row["marketo_config_generation"] == 0
    assert row["marketo_checked_at"] is None and row["marketo_check_digest"] is None

    down = _alembic("downgrade", "0019")
    assert down.returncode == 0, down.stderr
    assert _sql(_schema) == (set(), set())
    up = _alembic("upgrade", "0020")
    assert up.returncode == 0, up.stderr
    assert _sql(_schema) == (TABLES, EVENT_COLUMNS)
