"""Migration 0027 (each lead at its own member status) on a populated 0026 database, down and up
again.

The scratch database (the suite database name + `_m0027`) is migrated by a real Alembic process
and dropped afterwards. The upgrade adds the hot status, the status sent, and the `kept`
outcome, and backfills the status sent only for rows whose membership finished live at the
event's current config generation, with no status kept; the downgrade turns `kept` into
`applied`.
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

SCRATCH = m.SCRATCH.removesuffix("_m0020") + "_m0027"
ADMIN_URL = m._swap(m.ADMIN_URL, SCRATCH)
APP_URL = m._swap(m.APP_URL, SCRATCH)
PG_URL = ADMIN_URL.replace("+asyncpg", "")
_DROP = (
    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
    f"WHERE datname = '{SCRATCH}' AND pid <> pg_backend_pid()",
    f'DROP DATABASE IF EXISTS "{SCRATCH}"',
)
PROGRAM, STATUS = 1001, "Visited Booth"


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


async def _columns(conn) -> set[tuple[str, str]]:
    rows = await conn.fetch(
        "SELECT table_name, column_name FROM information_schema.columns "
        "WHERE table_schema = 'public' AND column_name IN "
        "('marketo_hot_member_status', 'sent_program_id', 'sent_member_status', "
        "'kept_member_status')"
    )
    return {(r["table_name"], r["column_name"]) for r in rows}


async def _outcome(conn, lead_id, outcome) -> None:
    await conn.execute(
        "UPDATE marketo_sync SET membership_outcome = $2 WHERE lead_id = $1", lead_id, outcome
    )


# (phase, sent_mode, target_generation) per row; the event is at generation 3.
ROWS = {
    "current": ("complete", "live", 3),
    "stale_generation": ("complete", "live", 2),
    "no_generation": ("complete", "live", None),
    "dry_run": ("complete", "dry_run", 3),
    "upserted": ("upserted", "live", 3),
    "never_sent": (None, None, None),
}


def test_0027_backfills_only_current_live_rows_and_downgrades_cleanly(scratch_db):
    up = _alembic("upgrade", "0026")
    assert up.returncode == 0, up.stderr
    user, event, connection = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    leads = {name: uuid.uuid4() for name in ROWS}

    async def seed(conn):
        await conn.execute(
            "INSERT INTO app_user (id, email, role) VALUES ($1, 'owner@example.com', 'owner')",
            user,
        )
        await conn.execute(
            "INSERT INTO event (id, name, timezone, starts_at, created_by, marketo_program_id, "
            "marketo_member_status, marketo_config_generation) "
            "VALUES ($1, 'Booth', 'UTC', $2, $3, $4, $5, 3)",
            event, date(2026, 11, 18), user, PROGRAM, STATUS,
        )
        await conn.execute(
            "INSERT INTO marketo_connection (id, connection_fp) VALUES ($1, 'fp')", connection
        )
        for name, lead_id in leads.items():
            phase, mode, generation = ROWS[name]
            await conn.execute(
                "INSERT INTO lead (id, event_id, captured_by, client_uuid, last_name, "
                "captured_at) VALUES ($1, $2, $3, $4, 'Lane', now())",
                lead_id, event, user, uuid.uuid4(),
            )
            await conn.execute(
                "INSERT INTO marketo_sync (lead_id, event_id, connection_id, state, phase, "
                "sent_mode, target_generation, membership_outcome) "
                "VALUES ($1, $2, $3, 'synced', $4, $5, $6, $7)",
                lead_id, event, connection, phase, mode, generation,
                "applied" if phase == "complete" else None,
            )
        with pytest.raises(asyncpg.CheckViolationError):
            await _outcome(conn, leads["current"], "kept")
        assert await _columns(conn) == set()

    _sql(seed)
    up = _alembic("upgrade", "0027")
    assert up.returncode == 0, up.stderr

    async def upgraded(conn):
        assert await _columns(conn) == {
            ("event", "marketo_hot_member_status"),
            ("marketo_sync", "sent_program_id"),
            ("marketo_sync", "sent_member_status"),
            ("marketo_sync", "kept_member_status"),
        }
        assert await conn.fetchval("SELECT marketo_hot_member_status FROM event") is None
        sent = {
            r["lead_id"]: (r["sent_program_id"], r["sent_member_status"])
            for r in await conn.fetch(
                "SELECT lead_id, sent_program_id, sent_member_status FROM marketo_sync"
            )
        }
        assert sent == {
            lead_id: (PROGRAM, STATUS) if name == "current" else (None, None)
            for name, lead_id in leads.items()
        }
        assert await conn.fetchval(
            "SELECT count(*) FROM marketo_sync WHERE kept_member_status IS NOT NULL"
        ) == 0
        await _outcome(conn, leads["current"], "kept")
        with pytest.raises(asyncpg.CheckViolationError):
            await _outcome(conn, leads["dry_run"], "lowered")

    _sql(upgraded)
    down = _alembic("downgrade", "0026")
    assert down.returncode == 0, down.stderr

    async def downgraded(conn):
        assert await _columns(conn) == set()
        assert await conn.fetchval(
            "SELECT membership_outcome FROM marketo_sync WHERE lead_id = $1", leads["current"]
        ) == "applied"
        with pytest.raises(asyncpg.CheckViolationError):
            await _outcome(conn, leads["current"], "kept")

    _sql(downgraded)
    up = _alembic("upgrade", "head")
    assert up.returncode == 0, up.stderr
    assert len(_sql(_columns)) == 4
