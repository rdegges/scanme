"""Every migration, up to head, down to base, and up to head again.

A scratch database (the suite database name + `_mround`) is migrated by a real Alembic process.
The single-revision tests (test_migration_0020.py and later) run one downgrade each; this runs
every downgrade in the chain. What a pass proves: each downgrade runs on the schema its upgrade
made, base leaves no table, function, trigger, sequence, or type behind (apart from Alembic's
own version table), and the second head has the same tables, columns, constraints, indexes,
functions, and triggers as the first. It does not prove that a downgrade keeps data: the
databases here are empty. The database is dropped afterwards.
"""

import asyncio
import os
import subprocess
import sys

import asyncpg
import pytest

from tests import test_migration_0020 as m

SCRATCH = m.SCRATCH.removesuffix("_m0020") + "_mround"
ADMIN_URL = m._swap(m.ADMIN_URL, SCRATCH)
APP_URL = m._swap(m.APP_URL, SCRATCH)
PG_URL = ADMIN_URL.replace("+asyncpg", "")
_DROP = (
    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
    f"WHERE datname = '{SCRATCH}' AND pid <> pg_backend_pid()",
    f'DROP DATABASE IF EXISTS "{SCRATCH}"',
)

# One query per kind of schema object in `public`; each returns sorted text rows.
_SCHEMA = {
    "tables": "SELECT tablename FROM pg_tables WHERE schemaname = 'public'",
    "columns": (
        "SELECT table_name || '.' || column_name || ' ' || data_type || ' null=' || is_nullable "
        "|| ' default=' || coalesce(column_default, '') FROM information_schema.columns "
        "WHERE table_schema = 'public'"
    ),
    "constraints": (
        "SELECT conrelid::regclass || ' ' || conname || ' ' || pg_get_constraintdef(oid) "
        "FROM pg_constraint WHERE connamespace = 'public'::regnamespace"
    ),
    "indexes": "SELECT indexdef FROM pg_indexes WHERE schemaname = 'public'",
    "functions": (
        "SELECT p.proname FROM pg_proc p WHERE p.pronamespace = 'public'::regnamespace"
    ),
    "triggers": (
        "SELECT tgrelid::regclass || ' ' || tgname FROM pg_trigger "
        "WHERE NOT tgisinternal AND tgrelid::regclass::text NOT LIKE 'pg_%'"
    ),
    "sequences": "SELECT sequencename FROM pg_sequences WHERE schemaname = 'public'",
    "types": (
        "SELECT t.typname FROM pg_type t WHERE t.typnamespace = 'public'::regnamespace "
        "AND t.typtype IN ('e', 'd', 'c') AND t.typrelid = 0"
    ),
}


def _alembic(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=m.ROOT,
        env={**os.environ, "DATABASE_URL": APP_URL, "ADMIN_DATABASE_URL": ADMIN_URL},
        capture_output=True,
        text=True,
        timeout=300,
    )


def _schema() -> dict[str, list[str]]:
    async def run():
        conn = await asyncpg.connect(PG_URL)
        try:
            return {
                kind: sorted(row[0] for row in await conn.fetch(sql))
                for kind, sql in _SCHEMA.items()
            }
        finally:
            await conn.close()

    return asyncio.run(run())


@pytest.fixture
def scratch_db():
    m._maintenance(*_DROP, f'CREATE DATABASE "{SCRATCH}"')
    try:
        yield
    finally:
        m._maintenance(*_DROP)


def test_every_migration_upgrades_downgrades_to_base_and_upgrades_again(scratch_db):
    up = _alembic("upgrade", "head")
    assert up.returncode == 0, up.stderr
    first = _schema()
    assert "lead" in first["tables"] and "alembic_version" in first["tables"]

    down = _alembic("downgrade", "base")
    assert down.returncode == 0, down.stderr
    base = _schema()
    # Alembic keeps its own (now empty) version table and the constraint that names its key.
    assert base["tables"] == ["alembic_version"], base["tables"]
    assert all(c.startswith("alembic_version ") for c in base["constraints"]), base
    assert [i for i in base["indexes"] if "alembic_version" not in i] == [], base["indexes"]
    for kind in ("functions", "triggers", "sequences", "types"):
        assert base[kind] == [], (kind, base[kind])

    up = _alembic("upgrade", "head")
    assert up.returncode == 0, up.stderr
    second = _schema()
    for kind in _SCHEMA:
        assert second[kind] == first[kind], kind
