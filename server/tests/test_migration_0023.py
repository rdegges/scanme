"""Migration 0023 (the Marketo program cache) on a populated 0022 database, down and up again.

A scratch database (the suite database name + `_m0023`) is migrated by a real Alembic process.
The cache's rows go with their connection, and the downgrade removes every table it added. The
database is dropped afterwards.
"""

import asyncio
import os
import subprocess
import sys
import uuid

import asyncpg
import pytest

from tests import test_migration_0020 as m

SCRATCH = m.SCRATCH.removesuffix("_m0020") + "_m0023"
TABLES = {"marketo_program", "marketo_channel", "marketo_program_refresh"}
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


async def _listed_at(conn) -> bool:
    return bool(
        await conn.fetchval(
            "SELECT count(*) FROM information_schema.columns "
            "WHERE table_name = 'marketo_program' AND column_name = 'listed_at'"
        )
    )


async def _tables(conn) -> set[str]:
    rows = await conn.fetch(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'"
    )
    return {r["table_name"] for r in rows} & TABLES


def test_0023_on_a_populated_0022_database_and_back(scratch_db):
    up = _alembic("upgrade", "0022")
    assert up.returncode == 0, up.stderr
    connection_id = uuid.uuid4()

    async def seed(conn):
        await conn.execute(
            "INSERT INTO marketo_connection (id, connection_fp) VALUES ($1, 'fp')", connection_id
        )

    _run(seed)
    up = _alembic("upgrade", "0023")
    assert up.returncode == 0, up.stderr
    assert _run(_tables) == TABLES
    assert _run(_listed_at) is True

    async def check(conn):
        program = (
            "INSERT INTO marketo_program (connection_id, program_id, name, type, channel, "
            "folder_id, fetched_at) VALUES ($1, $2, 'evt_x', 'Event', 'Events', 9, now())"
        )
        await conn.execute(program, connection_id, 1001)
        with pytest.raises(asyncpg.UniqueViolationError):
            await conn.execute(program, connection_id, 1001)
        with pytest.raises(asyncpg.CheckViolationError):
            await conn.execute(program, connection_id, 0)
        with pytest.raises(asyncpg.CheckViolationError):
            await conn.execute(
                "INSERT INTO marketo_channel (connection_id, name, statuses, fetched_at) "
                "VALUES ($1, 'Events', '{}'::jsonb, now())",
                connection_id,
            )
        await conn.execute(
            "INSERT INTO marketo_channel (connection_id, name, statuses, fetched_at) "
            "VALUES ($1, 'Events', '[]'::jsonb, now())",
            connection_id,
        )
        await conn.execute(
            "INSERT INTO marketo_program_refresh (connection_id) VALUES ($1)", connection_id
        )
        row = await conn.fetchrow("SELECT * FROM marketo_program_refresh")
        assert (row["folders"], row["next_offset"], row["failures"], row["refreshed_at"]) == (
            "", 0, 0, None
        )
        await conn.execute("DELETE FROM marketo_connection WHERE id = $1", connection_id)
        for table in sorted(TABLES):
            assert await conn.fetchval(f"SELECT count(*) FROM {table}") == 0

    _run(check)
    down = _alembic("downgrade", "0022")
    assert down.returncode == 0, down.stderr
    assert _run(_tables) == set()
    assert _run(_listed_at) is False
    up = _alembic("upgrade", "head")
    assert up.returncode == 0, up.stderr
    assert _run(_tables) == TABLES
