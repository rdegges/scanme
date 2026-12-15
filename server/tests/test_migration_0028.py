"""Migration 0028 (one Marketo program, one event) on a populated 0027 database.

A scratch database (the suite database name + `_m0028`) is migrated by a real Alembic process.
What a pass proves: with a program on more than one event (archived events included), the
upgrade fails, names every such program and its events, and changes nothing; once each program
is on one event, it adds the index, which then refuses a second event on any program, archived
or not, and allows any number of events without one; the downgrade removes it. The database is
dropped afterwards. It does not prove what production holds: the read-only audit in the PR does.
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

SCRATCH = m.SCRATCH.removesuffix("_m0020") + "_m0028"
ADMIN_URL = m._swap(m.ADMIN_URL, SCRATCH)
APP_URL = m._swap(m.APP_URL, SCRATCH)
PG_URL = ADMIN_URL.replace("+asyncpg", "")
_DROP = (
    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
    f"WHERE datname = '{SCRATCH}' AND pid <> pg_backend_pid()",
    f'DROP DATABASE IF EXISTS "{SCRATCH}"',
)
INDEX = "uq_event_marketo_program_id"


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


async def _has_index(conn) -> bool:
    return bool(await conn.fetchval("SELECT count(*) FROM pg_indexes WHERE indexname = $1", INDEX))


async def _version(conn) -> str:
    return await conn.fetchval("SELECT version_num FROM alembic_version")


def test_0028_refuses_duplicates_by_name_then_adds_the_index_and_back(scratch_db):
    up = _alembic("upgrade", "0027")
    assert up.returncode == 0, up.stderr
    a, b, archived, c, plain, other = (uuid.uuid4() for _ in range(6))

    async def seed(conn):
        user = await conn.fetchval(
            "INSERT INTO app_user (id, email, role) VALUES ($1, 'owner@example.com', 'owner') "
            "RETURNING id",
            uuid.uuid4(),
        )
        rows = (
            (a, "Booth A", 1001, "active"),
            (b, "Booth B", 1001, "active"),
            (archived, "Old Booth", 77, "archived"),
            (c, "Booth C", 77, "active"),
            (plain, "No Program", None, "active"),
            (other, "Also None", None, "active"),
        )
        for n, (event_id, name, program, status) in enumerate(rows):
            await conn.execute(
                "INSERT INTO event (id, name, timezone, starts_at, created_by, status, "
                "marketo_program_id, created_at) "
                "VALUES ($1, $2, 'UTC', $3, $4, $5, $6, now() + make_interval(secs => $7))",
                event_id, name, date(2026, 5, 4), user, status, program, n,
            )

    _sql(seed)
    up = _alembic("upgrade", "0028")
    assert up.returncode != 0
    # Every duplicated program, with its events oldest first; the archived event counts.
    assert f"program 77: events {archived}, {c}" in up.stderr, up.stderr
    assert f"program 1001: events {a}, {b}" in up.stderr, up.stderr
    assert str(plain) not in up.stderr and str(other) not in up.stderr
    assert _sql(_has_index) is False
    assert _sql(_version) == "0027"

    async def keep_one(conn):
        await conn.execute(
            "UPDATE event SET marketo_program_id = NULL WHERE id = ANY($1::uuid[])", [b, c]
        )

    _sql(keep_one)
    up = _alembic("upgrade", "0028")
    assert up.returncode == 0, up.stderr
    assert _sql(_has_index) is True

    async def refused(conn):
        for taken in (1001, 77):  # 77 belongs to the archived event
            with pytest.raises(asyncpg.UniqueViolationError, match=INDEX):
                await conn.execute(
                    "UPDATE event SET marketo_program_id = $1 WHERE id = $2", taken, plain
                )
        # Events without a program are not limited.
        await conn.execute("UPDATE event SET marketo_program_id = NULL WHERE id = $1", a)
        assert await conn.fetchval(
            "SELECT count(*) FROM event WHERE marketo_program_id IS NULL"
        ) == 5

    _sql(refused)
    down = _alembic("downgrade", "0027")
    assert down.returncode == 0, down.stderr
    assert _sql(_has_index) is False
    up = _alembic("upgrade", "head")
    assert up.returncode == 0, up.stderr
    assert _sql(_has_index) is True
