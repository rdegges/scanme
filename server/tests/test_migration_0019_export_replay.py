"""Migration 0019 replayed end to end: a populated 0018 database, upgraded, then exported by
the new code (spec §1 'Existing consent states retain their CSV bytes', CON-3, CON-6).

test_migration_0019_populated.py checks the stored mapping. This file checks what the mapping
means downstream: every lead the 0018 schema can hold must export the List Upload Opt-In cell
the 0018 code exported, and so must a row an old build writes during the deploy window. The
0018 rule (docs/M4_EXPORT.md before this change): `consent`/`legitimate_interest` -> `Yes`,
`none` -> blank, whatever the method.

A scratch database (the suite database name + `_m0019x`) is stamped at 0018 by a real Alembic
process, filled, upgraded, and exported through `core.export.generate_export`; it is dropped
afterwards. All people are fictional.
"""

import asyncio
import csv
import io
import os
import subprocess
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path

import asyncpg
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from app.core import export
from app.deps import CurrentUser
from app.models import Event

ROOT = Path(__file__).resolve().parents[1]
SCRATCH = os.environ.get("SCANME_TEST_DB", "scanme_test") + "_m0019x"


def _swap(url: str, name: str) -> str:
    return url.rsplit("/", 1)[0] + "/" + name


ADMIN_URL = _swap(os.environ["ADMIN_DATABASE_URL"], SCRATCH)
APP_URL = _swap(os.environ["DATABASE_URL"], SCRATCH)
PG_URL = ADMIN_URL.replace("+asyncpg", "")


async def _maintenance(statements: list[str]) -> None:
    conn = await asyncpg.connect(_swap(PG_URL, "postgres"))
    try:
        for sql in statements:
            await conn.execute(sql)
    finally:
        await conn.close()


def _drop() -> list[str]:
    return [
        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
        f"WHERE datname = '{SCRATCH}' AND pid <> pg_backend_pid()",
        f'DROP DATABASE IF EXISTS "{SCRATCH}"',
    ]


@pytest.fixture
def scratch_db():
    asyncio.run(_maintenance([*_drop(), f'CREATE DATABASE "{SCRATCH}"']))
    try:
        yield
    finally:
        asyncio.run(_maintenance(_drop()))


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
BASES = ("legitimate_interest", "consent", "none")
METHODS = ("event_default", "explicit_toggle")


def _opt_in_0018(basis: str) -> str:
    return "Yes" if basis in ("consent", "legitimate_interest") else ""


async def _insert(conn, email, basis, method, dedup="primary", minute=0):
    await conn.execute(
        "INSERT INTO lead (id, event_id, captured_by, client_uuid, email, last_name, company, "
        "consent_basis, consent_method, notice_version, consent_timestamp, dedup_state, "
        "captured_at) VALUES ($1, $2, $3, $4, $5, 'Fictional', 'Test Co', $6, $7, 'v1', $8, "
        "$9, $10)",
        uuid.uuid4(), EVENT, USER, uuid.uuid4(), email, basis, method,
        T if method == "explicit_toggle" else None, dedup,
        datetime(2026, 5, 4, 17, minute, tzinfo=UTC),
    )


async def _populate(conn) -> dict[str, str]:
    """Every (basis, method) pair the 0018 CHECKs allow, as primaries, plus a duplicate row
    of each that must not reach the CSV. Returns {email: 0018 opt-in cell}."""
    await conn.execute(
        "INSERT INTO app_user (id, email, role) VALUES ($1, 'owner@example.com', 'owner')", USER
    )
    await conn.execute(
        "INSERT INTO event (id, name, timezone, starts_at, created_by) "
        "VALUES ($1, 'Fictional Expo', 'UTC', '2026-05-04', $2)",
        EVENT, USER,
    )
    expected = {}
    minute = 0
    for basis in BASES:
        for method in METHODS:
            email = f"{basis}.{method}@example.com".replace("_", "-")
            minute += 1
            await _insert(conn, email, basis, method, minute=minute)
            await _insert(conn, email, basis, method, dedup="duplicate", minute=minute + 30)
            expected[email] = _opt_in_0018(basis)
    return expected


def _export_csv() -> str:
    async def run():
        engine = create_async_engine(
            ADMIN_URL, poolclass=NullPool, connect_args={"statement_cache_size": 0}
        )
        try:
            async with AsyncSession(engine, expire_on_commit=False) as db, db.begin():
                event = (await db.execute(select(Event).where(Event.id == EVENT))).scalar_one()
                result = await export.generate_export(
                    db, event, "csv", actor=CurrentUser(id=USER, role="owner"), request_id="t"
                )
                return result.body.decode()
        finally:
            await engine.dispose()

    return asyncio.run(run())


def _opt_ins(body: str) -> dict[str, str]:
    return {row["Email"]: row["List Upload Opt-In"] for row in csv.DictReader(io.StringIO(body))}


def test_every_0018_consent_state_exports_its_0018_opt_in_after_the_upgrade(scratch_db):
    assert (stamped := _alembic("upgrade", "0018")).returncode == 0, stamped.stderr
    expected = _sql(_populate)
    assert (upgraded := _alembic("upgrade", "0019")).returncode == 0, upgraded.stderr
    # Today's export code maps every later column too; revisions after 0019 add none of these.
    assert (head := _alembic("upgrade", "head")).returncode == 0, head.stderr

    first = _export_csv()
    got = _opt_ins(first)
    assert set(got) == set(expected)  # one row per primary; duplicates stay out
    mismatched = {
        email: (got[email], cell) for email, cell in expected.items() if got[email] != cell
    }
    assert not mismatched, f"opt-in changed by the upgrade (got, 0018): {mismatched}"
    # Re-running the upgrade target and the export changes nothing.
    assert (again := _alembic("upgrade", "head")).returncode == 0, again.stderr
    assert _export_csv() == first


def test_an_old_build_write_during_the_deploy_window_exports_its_0018_opt_in(scratch_db):
    """The expand step exists because a 0018 build keeps serving while 0019 is applied. Whatever
    that build writes must export what that build would have exported."""
    assert (stamped := _alembic("upgrade", "0018")).returncode == 0, stamped.stderr
    _sql(_populate)
    assert (upgraded := _alembic("upgrade", "0019")).returncode == 0, upgraded.stderr

    async def old_build(conn) -> dict[str, str]:
        written = {}
        for basis in BASES:
            for method in METHODS:
                email = f"old-build.{basis}.{method}@example.com".replace("_", "-")
                # The 0018 ORM knows neither consent_decision nor the new columns.
                await _insert(conn, email, basis, method, minute=59)
                written[email] = _opt_in_0018(basis)
        return written

    expected = _sql(old_build)
    assert (head := _alembic("upgrade", "head")).returncode == 0, head.stderr
    got = _opt_ins(_export_csv())
    mismatched = {
        email: (got[email], cell) for email, cell in expected.items() if got[email] != cell
    }
    assert not mismatched, f"old-build rows export a different opt-in (got, 0018): {mismatched}"
