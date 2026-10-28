"""Migration 0026 (Marketo config errors pause the event) on a populated 0025 database, down and
up again.

The scratch database (the suite database name + `_m0026`) is migrated by a real Alembic process
and dropped afterwards. The upgrade adds the `marketo_config` hold reason and
`event.marketo_config_failed_at`, and changes no row; the downgrade fails the held rows, as the
code before it did on a config error.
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

SCRATCH = m.SCRATCH.removesuffix("_m0020") + "_m0026"
ADMIN_URL = m._swap(m.ADMIN_URL, SCRATCH)
APP_URL = m._swap(m.APP_URL, SCRATCH)
PG_URL = ADMIN_URL.replace("+asyncpg", "")
_DROP = (
    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
    f"WHERE datname = '{SCRATCH}' AND pid <> pg_backend_pid()",
    f'DROP DATABASE IF EXISTS "{SCRATCH}"',
)
PROGRAM_NOT_FOUND = "Marketo program_not_found: program not found"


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


async def _column(conn) -> bool:
    return bool(
        await conn.fetchval(
            "SELECT count(*) FROM information_schema.columns WHERE table_schema = 'public' "
            "AND table_name = 'event' AND column_name = 'marketo_config_failed_at'"
        )
    )


async def _hold(conn, lead_id, reason) -> None:
    await conn.execute(
        "UPDATE marketo_sync SET state = 'held', hold_reason = $2 WHERE lead_id = $1",
        lead_id, reason,
    )


def test_0026_adds_the_hold_and_the_column_and_downgrades_cleanly(scratch_db):
    up = _alembic("upgrade", "0025")
    assert up.returncode == 0, up.stderr
    user, event, connection = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    leads = {name: uuid.uuid4() for name in ("failed", "queued", "review", "config")}

    async def seed(conn):
        await conn.execute(
            "INSERT INTO app_user (id, email, role) VALUES ($1, 'owner@example.com', 'owner')",
            user,
        )
        await conn.execute(
            "INSERT INTO event (id, name, timezone, starts_at, created_by) "
            "VALUES ($1, 'Booth', 'UTC', $2, $3)",
            event, date(2026, 11, 18), user,
        )
        await conn.execute(
            "INSERT INTO marketo_connection (id, connection_fp) VALUES ($1, 'fp')", connection
        )
        for name, lead_id in leads.items():
            await conn.execute(
                "INSERT INTO lead (id, event_id, captured_by, client_uuid, last_name, "
                "captured_at) VALUES ($1, $2, $3, $4, 'Lane', now())",
                lead_id, event, user, uuid.uuid4(),
            )
            await conn.execute(
                "INSERT INTO marketo_sync (lead_id, event_id, connection_id, state, attempts, "
                "last_error) VALUES ($1, $2, $3, 'queued', 5, $4)",
                lead_id, event, connection, PROGRAM_NOT_FOUND if name == "failed" else None,
            )
        await conn.execute(
            "UPDATE marketo_sync SET state = 'failed' WHERE lead_id = $1", leads["failed"]
        )
        await _hold(conn, leads["review"], "review")
        with pytest.raises(asyncpg.CheckViolationError):
            await _hold(conn, leads["config"], "marketo_config")
        assert not await _column(conn)

    _sql(seed)
    before = _sql(lambda conn: conn.fetch("SELECT * FROM marketo_sync ORDER BY lead_id"))
    up = _alembic("upgrade", "0026")
    assert up.returncode == 0, up.stderr

    async def upgraded(conn):
        assert await _column(conn)
        assert await conn.fetchval("SELECT marketo_config_failed_at FROM event") is None
        # Rows a config error failed stay failed: the event's next passing Check releases them.
        assert [tuple(r) for r in await conn.fetch(
            "SELECT * FROM marketo_sync ORDER BY lead_id"
        )] == [tuple(r) for r in before]
        await conn.execute("UPDATE event SET marketo_config_failed_at = now()")
        await _hold(conn, leads["config"], "marketo_config")

    _sql(upgraded)
    down = _alembic("downgrade", "0025")
    assert down.returncode == 0, down.stderr

    async def downgraded(conn):
        assert not await _column(conn)
        rows = {
            r["lead_id"]: (r["state"], r["hold_reason"])
            for r in await conn.fetch("SELECT lead_id, state, hold_reason FROM marketo_sync")
        }
        assert rows == {
            leads["failed"]: ("failed", None),
            leads["queued"]: ("queued", None),
            leads["review"]: ("held", "review"),
            leads["config"]: ("failed", None),
        }
        with pytest.raises(asyncpg.CheckViolationError):
            await _hold(conn, leads["queued"], "marketo_config")

    _sql(downgraded)
    up = _alembic("upgrade", "head")
    assert up.returncode == 0, up.stderr
    assert _sql(_column)
