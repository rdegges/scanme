"""The models in app/models.py match the schema the migrations build (phase 1).

A scratch database (the suite database name + `_mdrift`) is migrated to head by a real Alembic
process, then Alembic's autogenerate compares it with `Base.metadata`, with `compare_type=True`
as migrations/env.py sets it. What a pass proves: every table, column, column type,
nullability, and foreign key in the models is in the migrated schema, and the schema has
nothing of those kinds that the models lack. So a model column without a migration fails here.

Phase 1 ignores indexes and unique constraints. The models declare almost no indexes, and the
migrations' raw SQL names unique constraints the Postgres way (`app_user_oidc_sub_key`), not by
the models' naming convention (`uq_app_user_oidc_sub`). Phase 2 (issue #208) declares them in
the models and removes `_IGNORED`. It does not compare server defaults or CHECK constraints:
Alembic's autogenerate does not compare CHECK constraints, and the migrations own both.
"""

import asyncio
import os
import subprocess
import sys

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app.models import Base
from tests import test_migration_0020 as m

SCRATCH = m.SCRATCH.removesuffix("_m0020") + "_mdrift"
ADMIN_URL = m._swap(m.ADMIN_URL, SCRATCH)
APP_URL = m._swap(m.APP_URL, SCRATCH)
_DROP = (
    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
    f"WHERE datname = '{SCRATCH}' AND pid <> pg_backend_pid()",
    f'DROP DATABASE IF EXISTS "{SCRATCH}"',
)
# Phase 1 only. Phase 2 declares the indexes and constraint names in the models, then removes
# this filter.
_IGNORED = {"index", "unique_constraint"}


def _include_object(obj, name, type_, reflected, compare_to) -> bool:
    return type_ not in _IGNORED


def _drift() -> list:
    async def run():
        engine = create_async_engine(ADMIN_URL, poolclass=NullPool)
        try:
            async with engine.connect() as conn:
                return await conn.run_sync(
                    lambda sync: compare_metadata(
                        MigrationContext.configure(
                            sync,
                            opts={"compare_type": True, "include_object": _include_object},
                        ),
                        Base.metadata,
                    )
                )
        finally:
            await engine.dispose()

    return asyncio.run(run())


@pytest.fixture
def scratch_db():
    m._maintenance(*_DROP, f'CREATE DATABASE "{SCRATCH}"')
    try:
        yield
    finally:
        m._maintenance(*_DROP)


def test_the_models_match_the_migrated_schema(scratch_db):
    up = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=m.ROOT,
        env={**os.environ, "DATABASE_URL": APP_URL, "ADMIN_DATABASE_URL": ADMIN_URL},
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert up.returncode == 0, up.stderr
    drift = _drift()
    assert drift == [], "models and migrations differ:\n" + "\n".join(map(repr, drift))
