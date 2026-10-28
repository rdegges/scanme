"""Migration 0025 (retry Marketo-side transient errors forever) on a populated 0024 database,
down and up again, and its one-time requeue on the suite database, where the next tick claims
the requeued row.

The scratch database (the suite database name + `_m0025`) is migrated by a real Alembic process
and dropped afterwards. Only rows failed with the exact message of a transient code queue again.
"""

import asyncio
import importlib.util
import os
import subprocess
import sys
import uuid
from datetime import date

import asyncpg
import pytest

from app import worker
from app.config import settings
from app.core.marketo import MarketoError, StubMarketoClient
from tests import test_migration_0020 as m
from tests.test_marketo_sync import _owner, _row, _sql
from tests.test_marketo_worker import _assert_synced, _queued

SCRATCH = m.SCRATCH.removesuffix("_m0020") + "_m0025"
ADMIN_URL = m._swap(m.ADMIN_URL, SCRATCH)
APP_URL = m._swap(m.APP_URL, SCRATCH)
PG_URL = ADMIN_URL.replace("+asyncpg", "")
_DROP = (
    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
    f"WHERE datname = '{SCRATCH}' AND pid <> pg_backend_pid()",
    f'DROP DATABASE IF EXISTS "{SCRATCH}"',
)
TRANSIENT = ("http_5xx", "connection", "timeout", "601", "602")
COLUMNS = {"retries", "queued_at"}


def _migration():
    path = m.ROOT / "migrations" / "versions" / "0025_marketo_sync_retries.py"
    spec = importlib.util.spec_from_file_location("migration_0025", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _sql_scratch(fn):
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


def test_the_migration_matches_the_codes_messages_exactly():
    assert _migration().TRANSIENT_ERRORS == tuple(str(MarketoError(c)) for c in TRANSIENT)


def test_0025_requeues_only_transient_failures_and_downgrades_cleanly(scratch_db):
    up = _alembic("upgrade", "0024")
    assert up.returncode == 0, up.stderr
    user, event, connection = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    rows = {
        **{code: ("failed", str(MarketoError(code))) for code in TRANSIENT},
        "603": ("failed", str(MarketoError("603"))),
        "1003": ("failed", str(MarketoError("1003"))),
        "unexpected": ("failed", "unexpected_error"),
        "stale": ("failed", "stale_claim: the worker did not finish"),
        "queued_5xx": ("queued", str(MarketoError("http_5xx"))),
        "prefix": ("failed", str(MarketoError("http_5xx")) + "!"),
        # Failed outcomes of an earlier try, retired with the requeue (or a hold that comes and
        # goes fails them again).
        "upsert_failed": ("failed", str(MarketoError("timeout"))),
        "membership_failed": ("failed", str(MarketoError("connection"))),
    }
    leads = {name: uuid.uuid4() for name in rows}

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
        for name, (state, error) in rows.items():
            await conn.execute(
                "INSERT INTO lead (id, event_id, captured_by, client_uuid, last_name, "
                "captured_at) VALUES ($1, $2, $3, $4, 'Lane', now())",
                leads[name], event, user, uuid.uuid4(),
            )
            await conn.execute(
                "INSERT INTO marketo_sync (lead_id, event_id, connection_id, state, attempts, "
                "next_attempt_at, last_error, updated_at) "
                "VALUES ($1, $2, $3, $4, 5, now() - interval '3 days', $5, "
                "now() - interval '3 days')",
                leads[name], event, connection, state, error,
            )
        await conn.execute(
            "UPDATE marketo_sync SET upsert_outcome = 'failed', upsert_code = 1003 "
            "WHERE lead_id = $1",
            leads["upsert_failed"],
        )
        await conn.execute(
            "UPDATE marketo_sync SET phase = 'upserted', upsert_outcome = 'created', "
            "membership_outcome = 'failed', membership_code = 1025 WHERE lead_id = $1",
            leads["membership_failed"],
        )
        await conn.execute(
            "UPDATE marketo_sync SET upsert_outcome = 'failed', upsert_code = 1003 "
            "WHERE lead_id = $1",
            leads["1003"],
        )

    _sql_scratch(seed)
    up = _alembic("upgrade", "0025")
    assert up.returncode == 0, up.stderr

    async def after(conn):
        found = {}
        for name, lead_id in leads.items():
            found[name] = dict(
                await conn.fetchrow(
                    "SELECT state, attempts, retries, queued_at, last_error, upsert_outcome, "
                    "upsert_code, membership_outcome, membership_code, "
                    "next_attempt_at > now() - interval '1 minute' AS due_now, "
                    "updated_at > now() - interval '1 minute' AS moved "
                    "FROM marketo_sync WHERE lead_id = $1",
                    lead_id,
                )
            )
        return found

    found = _sql_scratch(after)
    for code in (*TRANSIENT, "upsert_failed", "membership_failed"):
        row = found[code]
        assert (row["state"], row["attempts"], row["retries"]) == ("queued", 0, 0), code
        assert row["due_now"] and row["moved"] and row["queued_at"] is not None, code
    for code in TRANSIENT:
        assert found[code]["last_error"] == str(MarketoError(code))  # shown as retrying
    row = found["upsert_failed"]
    assert (row["upsert_outcome"], row["upsert_code"]) == (None, None)
    row = found["membership_failed"]
    assert (row["upsert_outcome"], row["membership_outcome"], row["membership_code"]) == (
        "created", None, None,
    )
    row = found["1003"]  # not requeued: its failure stays recorded
    assert (row["upsert_outcome"], row["upsert_code"]) == ("failed", 1003)
    for name in ("603", "1003", "unexpected", "stale", "prefix"):
        row = found[name]
        assert (row["state"], row["attempts"], row["retries"]) == ("failed", 5, 0), name
        assert not row["due_now"] and row["queued_at"] is None, name
    row = found["queued_5xx"]
    assert (row["state"], row["attempts"], row["queued_at"]) == ("queued", 5, None)

    async def columns(conn):
        got = await conn.fetch(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = 'marketo_sync'"
        )
        return {r["column_name"] for r in got} & COLUMNS

    assert _sql_scratch(columns) == COLUMNS
    down = _alembic("downgrade", "0024")
    assert down.returncode == 0, down.stderr
    assert _sql_scratch(columns) == set()
    up = _alembic("upgrade", "head")
    assert up.returncode == 0, up.stderr
    assert _sql_scratch(columns) == COLUMNS


@pytest.fixture
def stub(monkeypatch):
    monkeypatch.setattr(settings, "marketo_provider", "stub")
    monkeypatch.setattr(settings, "marketo_base_url", "https://mkto.example")
    monkeypatch.setattr(settings, "marketo_client_id", "scanme-tests")
    return StubMarketoClient()


async def test_a_requeued_row_is_claimed_and_synced_by_the_next_tick(stub):
    """A row that a 5xx failed under the old attempts bound, as the old code left it; the
    migration's requeue statement, then one tick."""
    owner = await _owner()
    _, lead_id = await _queued(owner, stub.fingerprint)
    await _sql(
        "UPDATE marketo_sync SET state = 'failed', attempts = :n, last_error = :error, "
        "last_attempt_at = now(), claim_at = now(), next_attempt_at = now() + interval '15 min' "
        "WHERE lead_id = :id",
        n=settings.marketo_max_tries, error=str(MarketoError("http_5xx")), id=lead_id,
    )
    assert await worker.marketo_tick({"marketo": stub}) == 0
    assert stub.calls == []  # failed: nothing claims it
    await _sql(_migration().REQUEUE)
    assert await worker.marketo_tick({"marketo": stub}) == 1
    assert stub.calls == ["lookup", "upsert_by_email", "set_program_status"]
    _assert_synced(await _row(lead_id))
