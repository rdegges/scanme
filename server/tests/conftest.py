"""Test configuration.

Sets test env BEFORE any `app.*` import (settings are lru_cached), provisions a
fresh `scanme_test` database, runs migrations, and truncates between tests.
"""

import asyncio
import os
from pathlib import Path

# --- force test configuration before importing the app ---------------------- #
os.environ["ENVIRONMENT"] = "test"
os.environ["EMAIL_PROVIDER"] = "memory"
# The dev compose stack turns the no-code sign-in on; tests must start with it off.
os.environ["AUTH_DEV_BYPASS"] = "false"
os.environ["JWT_SECRET"] = "test-secret-test-secret-test-secret-0123"
os.environ["ADMIN_PORTAL_ENABLED"] = "false"
# No test reaches Marketo: a developer's .env or shell must not select a client or lend it
# credentials. Tests that want the stub build it themselves.
os.environ["MARKETO_PROVIDER"] = "disabled"
for _name in (
    "MARKETO_BASE_URL",
    "MARKETO_CLIENT_ID",
    "MARKETO_CLIENT_SECRET",
    "MARKETO_FIELD_CONFERENCE_NOTES",
    "MARKETO_FIELD_LIST_UPLOAD_OPT_IN",
    "MARKETO_PROGRAM_FOLDER_IDS",
):
    os.environ[_name] = ""
for _name in (
    "MARKETO_MAX_TRIES",
    "MARKETO_MAX_BACKOFF_SECONDS",
    "MARKETO_LEASE_SECONDS",
    "MARKETO_CONFERENCE_NOTES_MAX_BYTES",
    "MARKETO_CALLS_PER_20S",
    "MARKETO_DAILY_CALL_BUDGET",
    "MARKETO_SYNC_INTERVAL_SECONDS",
    "MARKETO_HEALTH_MAX_AGE_MINUTES",
):
    os.environ.pop(_name, None)
# Nor a real alert webhook: the health alert tests post through a mock transport only.
os.environ["ALERT_WEBHOOK_URL"] = ""
# Nor Sumble or Anthropic for enrichment: tests that want a provider build it with fakes (or
# select the stub) themselves.
os.environ["ENRICHMENT_PROVIDER"] = "disabled"
for _name in (
    "SUMBLE_API_KEY",
    "ANTHROPIC_API_KEY",
    "SUMBLE_BASE_URL",
    "ENRICHMENT_MODEL_ID",
    "ENRICHMENT_DAILY_CAP",
    "ENRICHMENT_CONFIDENCE_THRESHOLD",
    "ENRICHMENT_MAX_TRIES",
    "ENRICHMENT_CONCURRENCY",
):
    os.environ.pop(_name, None)

# Override to run two suites side by side against one Postgres (each recreates its database).
_TEST_DB = os.environ.get("SCANME_TEST_DB", "scanme_test")


def _swap_db(url: str, name: str) -> str:
    return url.rsplit("/", 1)[0] + "/" + name


_app_base = os.environ.get(
    "DATABASE_URL", "postgresql+asyncpg://scanme_app:scanme_app@localhost:5432/scanme"
)
_admin_base = os.environ.get(
    "ADMIN_DATABASE_URL", "postgresql+asyncpg://scanme:scanme@localhost:5432/scanme"
)
os.environ["DATABASE_URL"] = _swap_db(_app_base, _TEST_DB)  # least-privilege app role
os.environ["ADMIN_DATABASE_URL"] = _swap_db(_admin_base, _TEST_DB)  # owner: migrations + truncate

ROOT = Path(__file__).resolve().parents[1]

import asyncpg  # noqa: E402
import httpx  # noqa: E402
import pytest  # noqa: E402
from sqlalchemy import text  # noqa: E402

from app import config as _config  # noqa: E402

# Importing app.config builds the settings once, reading a developer's server/.env, so an
# invalid value in that file still fails the suite here, at import. The .env values are then
# discarded before any test builds settings: the rebuilt settings, which every later import
# sees, and every Settings() a test builds read no .env file (real provider keys included).
_config.Settings.model_config["env_file"] = None
_config.get_settings.cache_clear()
_config.settings = _config.get_settings()

_PROVIDER_KEYS = ("SUMBLE_API_KEY", "ANTHROPIC_API_KEY")


# With CI=true, a run that skips a test not listed here fails, and so does a listed test that
# runs and passes (remove its entry). Each entry says why the test may skip. CI sets CI=true and
# runs from a checkout, so the tests that read files outside server/ run there. `make test` sets
# no CI and mounts only server/, so those tests skip there and this check stays off.
# tests/browser/conftest.py fails a browser run on any skip.
SKIP_ALLOWLIST = {
    "tests/test_enrichment_jobs_edges.py::"
    "test_proposed_contract_consent_granted_later_queues_the_lookup": (
        "proposed contract, not built: no lookup is queued after a PATCH grants consent "
        "(docs/operations.md limits lookups to capture and extraction)"
    ),
}


def _skip_budget(reporter) -> tuple[list[str], list[str]]:
    """The unlisted skips, and the listed tests that ran and passed."""
    skipped = {r.nodeid for r in reporter.stats.get("skipped", [])}
    passed = {r.nodeid for r in reporter.stats.get("passed", []) if r.when == "call"}
    return sorted(skipped - SKIP_ALLOWLIST.keys()), sorted(passed & SKIP_ALLOWLIST.keys())


def _skip_budget_on(config) -> bool:
    return os.environ.get("CI") == "true" and config.pluginmanager.has_plugin("terminalreporter")


def pytest_sessionfinish(session, exitstatus):
    if not _skip_budget_on(session.config):
        return
    unlisted, stale = _skip_budget(session.config.pluginmanager.get_plugin("terminalreporter"))
    if (unlisted or stale) and session.exitstatus == pytest.ExitCode.OK:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


def pytest_terminal_summary(terminalreporter, exitstatus, config):
    if not _skip_budget_on(config):
        return
    unlisted, stale = _skip_budget(terminalreporter)
    if not (unlisted or stale):
        return
    terminalreporter.section("skip budget (CI=true)", red=True)
    for nodeid in unlisted:
        terminalreporter.line(f"skipped, not in SKIP_ALLOWLIST: {nodeid}", red=True)
    for nodeid in stale:
        terminalreporter.line(f"in SKIP_ALLOWLIST but passed; remove it: {nodeid}", red=True)


@pytest.fixture(autouse=True)
def no_provider_keys(monkeypatch):
    """No test starts with a provider key in its environment, whatever a previous test or the
    container set; a test that needs one passes a fake."""
    for name in _PROVIDER_KEYS:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def fresh_marketo_window(monkeypatch):
    """Every client `get_marketo_client` builds shares the process's 20-second window, so no
    test starts with calls another test made in it."""
    from app.core import marketo_budget  # after the settings rebuild above

    monkeypatch.setattr(marketo_budget, "PROCESS_WINDOW", marketo_budget.Window())


async def _recreate_test_db() -> None:
    admin_test = os.environ["ADMIN_DATABASE_URL"].replace("+asyncpg", "")
    # Connect to the maintenance DB (as the superuser) to drop/recreate scanme_test.
    conn = await asyncpg.connect(_swap_db(admin_test, "postgres"))
    try:
        await conn.execute(
            f"SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            f"WHERE datname = '{_TEST_DB}' AND pid <> pg_backend_pid()"
        )
        await conn.execute(f'DROP DATABASE IF EXISTS "{_TEST_DB}"')
        await conn.execute(f'CREATE DATABASE "{_TEST_DB}"')
    finally:
        await conn.close()
    # Grant the app role access to tables the migration is about to create.
    conn = await asyncpg.connect(admin_test)
    try:
        await conn.execute("GRANT USAGE ON SCHEMA public TO scanme_app")
        await conn.execute(
            "ALTER DEFAULT PRIVILEGES FOR ROLE scanme IN SCHEMA public "
            "GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO scanme_app"
        )
    finally:
        await conn.close()


@pytest.fixture(scope="session", autouse=True)
def setup_database():
    from alembic import command
    from alembic.config import Config

    asyncio.run(_recreate_test_db())
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    command.upgrade(cfg, "head")
    yield


_TABLES = (
    "lead_custom_value, lead, event_consent_notice, consent_notice, event_custom_field, event, "
    "idempotency_key, extraction_job, capture_image, refresh_token, auth_request, "
    "web_session, web_auth_transaction, admin_activity, company_settings, app_user, "
    "marketo_connection, enrichment_quota, marketo_call_usage"
)


@pytest.fixture(autouse=True)
async def clean_tables():
    yield
    # The memory email provider is a process-wide singleton. Without this, a code sent in one
    # test stays readable in the next, so any "no code was sent to this address" assertion
    # passes or fails on test order rather than on behavior.
    from app.core.email import get_email_provider

    provider = get_email_provider()
    if hasattr(provider, "sent"):
        provider.sent.clear()

    # Truncate as the owner/superuser (TRUNCATE isn't a grantable DML the app role holds).
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import NullPool

    admin_engine = create_async_engine(
        os.environ["ADMIN_DATABASE_URL"],
        poolclass=NullPool,
        connect_args={"statement_cache_size": 0},
    )
    async with admin_engine.begin() as conn:
        await conn.execute(text(f"TRUNCATE {_TABLES} RESTART IDENTITY CASCADE"))
    await admin_engine.dispose()


@pytest.fixture
async def client():
    from app.main import app

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


@pytest.fixture
async def db_session():
    """A raw app-role session for tests that call core query functions directly or insert
    rows the API won't create (e.g. a dedup_state='duplicate' lead). Sees data the client
    committed, since both share the same engine/DB."""
    from app.database import SessionLocal

    async with SessionLocal() as session:
        yield session


@pytest.fixture
async def browser(monkeypatch):
    from app.config import settings
    from app.main import app
    from tests.test_web_auth import ORIGIN

    monkeypatch.setattr(settings, "admin_portal_enabled", True)
    monkeypatch.setattr(settings, "admin_base_url", ORIGIN)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as client:
        yield client


@pytest.fixture
def idp(monkeypatch):
    from app.config import settings
    from app.core import oidc
    from tests.test_auth_oidc import CLIENT_ID, ISSUER, FakeIdP

    fake = FakeIdP()
    monkeypatch.setattr(settings, "oidc_issuer", ISSUER)
    monkeypatch.setattr(settings, "oidc_client_id", CLIENT_ID)
    oidc.reset()
    oidc._client = httpx.AsyncClient(transport=httpx.MockTransport(fake.handler))
    yield fake
    oidc.reset()


@pytest.fixture
def browser_idp(monkeypatch):
    from app.config import settings
    from app.core import oidc
    from tests.test_auth_oidc import CLIENT_ID, ISSUER
    from tests.test_web_auth import CALLBACK, WEB_CLIENT, BrowserIdP

    fake = BrowserIdP()
    monkeypatch.setattr(settings, "oidc_issuer", ISSUER)
    monkeypatch.setattr(settings, "oidc_client_id", CLIENT_ID)
    monkeypatch.setattr(settings, "web_oidc_client_id", WEB_CLIENT)
    monkeypatch.setattr(settings, "web_oidc_redirect_uri", CALLBACK)
    oidc.reset()
    oidc._client = httpx.AsyncClient(transport=httpx.MockTransport(fake.handler))
    yield fake
    oidc.reset()
