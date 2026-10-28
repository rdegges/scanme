"""Migration 0022 (marketo_call_usage, the daily call budget's counter), on a populated 0021
database, down and up again.

A scratch database (the suite database name + `_m0022`) is migrated by a real Alembic process.
The table holds one row per budget day, never a negative count, and the downgrade removes it
without touching the rows of earlier migrations. The database is dropped afterwards.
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

SCRATCH = m.SCRATCH.removesuffix("_m0020") + "_m0022"
ADMIN_URL = m._swap(m.ADMIN_URL, SCRATCH)
APP_URL = m._swap(m.APP_URL, SCRATCH)
PG_URL = ADMIN_URL.replace("+asyncpg", "")
_DROP = (
    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
    f"WHERE datname = '{SCRATCH}' AND pid <> pg_backend_pid()",
    f'DROP DATABASE IF EXISTS "{SCRATCH}"',
)
# The statement app.core.marketo_budget.reserve sends, with asyncpg's placeholders.
RESERVE = (
    "INSERT INTO marketo_call_usage (day, used) "
    "SELECT CAST($1 AS DATE), 1 WHERE CAST($2 AS INTEGER) > 0 "
    "ON CONFLICT (day) DO UPDATE SET used = marketo_call_usage.used + 1 "
    "WHERE marketo_call_usage.used < CAST($2 AS INTEGER) RETURNING used"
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


async def _has_table(conn) -> bool:
    return bool(
        await conn.fetchval(
            "SELECT count(*) FROM information_schema.tables "
            "WHERE table_schema = 'public' AND table_name = 'marketo_call_usage'"
        )
    )


def test_0022_on_a_populated_0021_database_and_back(scratch_db):
    up = _alembic("upgrade", "0021")
    assert up.returncode == 0, up.stderr
    user = uuid.uuid4()

    async def seed(conn):
        await conn.execute(
            "INSERT INTO app_user (id, email, role) VALUES ($1, 'owner@example.com', 'owner')",
            user,
        )

    _sql(seed)
    up = _alembic("upgrade", "0022")
    assert up.returncode == 0, up.stderr
    assert _sql(_has_table)

    async def check(conn):
        day = date(2026, 11, 3)
        assert [await conn.fetchval(RESERVE, day, 2) for _ in range(3)] == [1, 2, None]
        assert await conn.fetchval(RESERVE, day, 0) is None  # a budget of 0 takes nothing
        assert await conn.fetchval(RESERVE, date(2026, 11, 4), 0) is None
        rows = await conn.fetch("SELECT day, used FROM marketo_call_usage ORDER BY day")
        assert [(r["day"], r["used"]) for r in rows] == [(day, 2)]
        with pytest.raises(asyncpg.UniqueViolationError):
            await conn.execute("INSERT INTO marketo_call_usage (day, used) VALUES ($1, 1)", day)
        with pytest.raises(asyncpg.CheckViolationError):
            await conn.execute(
                "INSERT INTO marketo_call_usage (day, used) VALUES ($1, -1)", date(2026, 1, 1)
            )
        await conn.execute("INSERT INTO marketo_call_usage (day) VALUES ($1)", date(2026, 1, 2))
        assert await conn.fetchval(
            "SELECT used FROM marketo_call_usage WHERE day = $1", date(2026, 1, 2)
        ) == 0

    _sql(check)
    down = _alembic("downgrade", "0021")
    assert down.returncode == 0, down.stderr
    assert not _sql(_has_table)

    async def kept(conn):
        return await conn.fetchval("SELECT count(*) FROM app_user WHERE id = $1", user)

    assert _sql(kept) == 1
    up = _alembic("upgrade", "0022")
    assert up.returncode == 0, up.stderr
    assert _sql(_has_table)
