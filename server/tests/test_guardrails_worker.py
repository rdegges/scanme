"""The workers' boot check and the Marketo provider guards (spec MKT-1).

The workers get no JWT secret in the production deployment, so they must not run the API's
checks. They run only the integration checks, with the same hosted-environment detection. These
tests start a fresh interpreter with the exact deployed environment of each worker: an in-process
run would inherit the suite's forced test settings and prove nothing about a deploy.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from app.config import Settings
from app.core.guardrails import (
    check_production_runtime,
    check_worker_runtime,
    integration_violations,
    is_hosted,
)

ROOT = Path(__file__).resolve().parents[1]

# deploy/compose.yaml's worker and marketo-worker environments, key for key (the suite's
# container mounts only server/, so the compose file is copied, not read: change both together;
# test_worker_split_deploy.py compares them). Values are placeholders, with hosts that do not
# resolve here. ENVIRONMENT=production alone makes them hosted. Absent: JWT_SECRET,
# EMAIL_PROVIDER, the portal and sign-in settings, and MARKETO_* on the worker.
DEPLOY_WORKER_ENV = {
    "DATABASE_URL": "postgresql+asyncpg://scanme_app:placeholder@scanme-db:5432/scanme",
    "REDIS_URL": "redis://scanme-redis:6379/0",
    "ENVIRONMENT": "production",
    "S3_ENDPOINT_URL": "",
    "S3_PUBLIC_ENDPOINT_URL": "",
    "S3_REGION": "us-east-1",
    "S3_BUCKET": "scanme-uploads",
    "S3_ACCESS_KEY_ID": "placeholder",
    "S3_SECRET_ACCESS_KEY": "placeholder",
    "EXTRACTION_PROVIDER": "claude",
    "ANTHROPIC_API_KEY": "",
    "EXTRACTION_MODEL_ID": "claude-sonnet-4-6",
    "ENRICHMENT_PROVIDER": "disabled",
    "ENRICHMENT_DAILY_CAP": "",
    "ENRICHMENT_MODEL_ID": "claude-opus-5-5",
    "ENRICHMENT_CONFIDENCE_THRESHOLD": "0.90",
    "ENRICHMENT_MAX_TRIES": "3",
    "ENRICHMENT_CONCURRENCY": "2",
    "SUMBLE_API_KEY": "",
    "SUMBLE_BASE_URL": "https://api.sumble.com/v9",
    "ALERT_WEBHOOK_URL": "",
}
DEPLOY_MARKETO_WORKER_ENV = {
    "DATABASE_URL": "postgresql+asyncpg://scanme_app:placeholder@scanme-db:5432/scanme",
    "REDIS_URL": "redis://scanme-redis:6379/0",
    "ENVIRONMENT": "production",
    "MARKETO_PROVIDER": "disabled",
    "MARKETO_BASE_URL": "",
    "MARKETO_CLIENT_ID": "",
    "MARKETO_CLIENT_SECRET": "",
    "MARKETO_FIELD_CONFERENCE_NOTES": "",
    "MARKETO_FIELD_LIST_UPLOAD_OPT_IN": "",
    "MARKETO_CONFERENCE_NOTES_MAX_BYTES": "30000",
    "MARKETO_MAX_TRIES": "5",
    "MARKETO_MAX_BACKOFF_SECONDS": "3600",
    "MARKETO_LEASE_SECONDS": "120",
    "MARKETO_CALLS_PER_20S": "80",
    "MARKETO_DAILY_CALL_BUDGET": "",
    "MARKETO_PROGRAM_FOLDER_IDS": "",
    "MARKETO_SYNC_INTERVAL_SECONDS": "10",
}

_START_WORKER = """
import asyncio, sys
from app import worker

cls = getattr(worker, sys.argv[1])
ctx = {}
asyncio.run(cls.on_startup(ctx))
print("worker started; marketo client:", ctx.get("marketo"))
if getattr(cls, "on_shutdown", None):
    asyncio.run(cls.on_shutdown(ctx))
"""

# Each worker with its own deployed environment.
WORKERS = {
    "WorkerSettings": DEPLOY_WORKER_ENV,
    "MarketoWorkerSettings": DEPLOY_MARKETO_WORKER_ENV,
}

LIVE_CREDENTIALS = {
    "MARKETO_BASE_URL": "https://123-ABC-456.mktorest.com",
    "MARKETO_CLIENT_ID": "client",
    "MARKETO_CLIENT_SECRET": "secret",
}
NEEDS_CREDENTIALS = (
    "MARKETO_PROVIDER=live needs MARKETO_BASE_URL, MARKETO_CLIENT_ID, MARKETO_CLIENT_SECRET"
)

_START_API_CHECK = """
from app.config import settings
from app.core.guardrails import check_production_runtime

check_production_runtime(settings)
print("api check passed")
"""


def _run(
    script: str, tmp_path: Path, worker: str = "WorkerSettings", **extra: str
) -> subprocess.CompletedProcess:
    # Only the deployed env reaches the child: no suite settings, and a working directory with
    # no .env file for pydantic-settings to read.
    env = {
        "PATH": os.environ.get("PATH", ""),
        "PYTHONPATH": str(ROOT),
        **WORKERS[worker],
        **extra,
    }
    return subprocess.run(
        [sys.executable, "-c", script, worker],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


@pytest.mark.parametrize("worker", WORKERS)
def test_the_worker_starts_under_the_deployed_worker_env(tmp_path, worker):
    """The database in this env is unreachable, so the start also proves that neither worker
    touches it with Marketo disabled: no migration wait, no connection registry write."""
    result = _run(_START_WORKER, tmp_path, worker)
    assert result.returncode == 0, result.stderr
    assert "worker started; marketo client: None" in result.stdout


@pytest.mark.parametrize("worker", WORKERS)
def test_the_worker_starts_with_an_empty_marketo_provider(tmp_path, worker):
    """An empty value is disabled."""
    result = _run(_START_WORKER, tmp_path, worker, MARKETO_PROVIDER="")
    assert result.returncode == 0, result.stderr
    assert "worker started; marketo client: None" in result.stdout


def test_the_api_check_would_refuse_the_same_env(tmp_path):
    """The control for the test above: the env really lacks what the API needs, so a worker
    that ran the API's checks would crash-loop in the deployment."""
    result = _run(_START_API_CHECK, tmp_path)
    assert result.returncode != 0
    assert "JWT_SECRET" in result.stderr


@pytest.mark.parametrize("worker", WORKERS)
@pytest.mark.parametrize(
    ("provider", "needle"),
    [("stub", "MARKETO_PROVIDER=stub"), ("live", NEEDS_CREDENTIALS)],
)
def test_the_worker_refuses_marketo_stub_and_live_without_credentials_when_deployed(
    tmp_path, worker, provider, needle
):
    result = _run(_START_WORKER, tmp_path, worker, MARKETO_PROVIDER=provider)
    assert result.returncode != 0
    assert needle in result.stderr
    assert "worker started" not in result.stdout


def test_the_marketo_worker_starts_live_with_credentials_when_deployed(tmp_path):
    """Startup waits for the migrations (the suite's database is at head), builds the live
    client and sends nothing: the token is fetched on first use. It records the connection
    (spec MKT-3), so this start gets the suite's database."""
    result = _run(
        _START_WORKER,
        tmp_path,
        "MarketoWorkerSettings",
        MARKETO_PROVIDER="live",
        DATABASE_URL=os.environ["DATABASE_URL"],
        **LIVE_CREDENTIALS,
    )
    assert result.returncode == 0, result.stderr
    assert "worker started; marketo client: <app.core.marketo.LiveMarketoClient" in result.stdout
    count = subprocess.run(
        [sys.executable, "-c", _COUNT_CONNECTIONS], env=os.environ, capture_output=True,
        text=True, timeout=60,
    )
    assert count.stdout.strip() == "1", count.stderr


_COUNT_CONNECTIONS = """
import asyncio
from sqlalchemy import text
from app.database import SessionLocal

async def main():
    async with SessionLocal() as db:
        print((await db.execute(text("SELECT count(*) FROM marketo_connection"))).scalar_one())

asyncio.run(main())
"""


def test_the_extraction_worker_starts_live_with_credentials_and_holds_no_client(tmp_path):
    """The extraction worker no longer pushes to Marketo: it neither builds a client nor reads the
    database at startup, whatever the Marketo settings."""
    result = _run(_START_WORKER, tmp_path, MARKETO_PROVIDER="live", **LIVE_CREDENTIALS)
    assert result.returncode == 0, result.stderr
    assert "worker started; marketo client: None" in result.stdout


@pytest.mark.parametrize("name", WORKERS)
def test_arq_is_given_the_startup_and_shutdown_hooks(name):
    """Wiring only; test_marketo_hardening.py runs the hooks and checks the client lifecycle."""
    from arq.worker import create_worker

    from app import worker as module

    cls = getattr(module, name)
    worker = create_worker(cls)
    assert worker.on_startup is cls.on_startup
    assert worker.on_shutdown is getattr(cls, "on_shutdown", None)


# --- the provider matrix, in process --------------------------------------------------------- #


def _settings(environment: str, provider: str) -> Settings:
    return Settings(_env_file=None, environment=environment, marketo_provider=provider)


HOSTED = ["production", "staging"]
LOCAL = ["development", "test"]


def test_disabled_is_the_default(monkeypatch):
    monkeypatch.delenv("MARKETO_PROVIDER", raising=False)
    assert Settings(_env_file=None).marketo_provider == "disabled"
    assert Settings(_env_file=None).marketo_lease_seconds == 120


@pytest.mark.parametrize("field", ["marketo_max_tries", "marketo_lease_seconds"])
def test_marketo_bounds_must_be_positive(field):
    with pytest.raises(ValueError, match=field.upper()):
        Settings(_env_file=None, **{field: 0})


def test_an_unknown_provider_is_rejected():
    with pytest.raises(ValueError, match="MARKETO_PROVIDER"):
        Settings(_env_file=None, marketo_provider="sandbox")


@pytest.mark.parametrize("environment", HOSTED + LOCAL)
def test_disabled_passes_everywhere(environment):
    s = _settings(environment, "disabled")
    assert integration_violations(s) == []
    check_worker_runtime(s)  # does not raise


@pytest.mark.parametrize("environment", HOSTED)
def test_stub_is_refused_in_every_hosted_environment(environment):
    s = _settings(environment, "stub")
    assert is_hosted(s)
    assert any("MARKETO_PROVIDER=stub" in p for p in integration_violations(s))
    with pytest.raises(RuntimeError, match="MARKETO_PROVIDER=stub"):
        check_worker_runtime(s)


@pytest.mark.parametrize("environment", LOCAL)
def test_stub_is_allowed_locally(environment):
    s = _settings(environment, "stub")
    assert not is_hosted(s)
    assert integration_violations(s) == []
    check_worker_runtime(s)


def _live(s: Settings, **over: str) -> Settings:
    values = {k.lower(): v for k, v in LIVE_CREDENTIALS.items()}
    return s.model_copy(update={**values, **over})


@pytest.mark.parametrize("environment", HOSTED + LOCAL)
def test_live_with_credentials_passes_everywhere(environment):
    s = _live(_settings(environment, "live"))
    assert integration_violations(s) == []
    check_worker_runtime(s)


@pytest.mark.parametrize("environment", HOSTED + LOCAL)
@pytest.mark.parametrize(
    "missing", ["marketo_base_url", "marketo_client_id", "marketo_client_secret"]
)
def test_live_without_each_credential_is_refused_everywhere(environment, missing):
    s = _live(_settings(environment, "live"), **{missing: "  "})
    (problem,) = integration_violations(s)
    assert problem == f"MARKETO_PROVIDER=live needs {missing.upper()}"
    with pytest.raises(RuntimeError, match=missing.upper()):
        check_worker_runtime(s)
    with pytest.raises(RuntimeError, match=missing.upper()):
        check_production_runtime(s)


def test_live_needs_an_https_base_url():
    s = _live(_settings("development", "live"), marketo_base_url="http://x.example")
    assert integration_violations(s) == [
        "MARKETO_BASE_URL must be an https:// URL with a host and no credentials, query or "
        "fragment"
    ]


def _prod(**over) -> Settings:
    base = {
        "environment": "production",
        "jwt_secret": "x" * 40,
        "email_provider": "smtp",
        "smtp_host": "smtp.example.com",
        "allowed_email_domains": "example.com",
        "admin_portal_enabled": False,
    }
    base.update(over)
    return Settings(_env_file=None, **base)


def test_the_api_check_includes_the_integration_checks():
    check_production_runtime(_prod())  # the control: a sound production config starts
    with pytest.raises(RuntimeError, match="MARKETO_PROVIDER=stub"):
        check_production_runtime(_prod(marketo_provider="stub"))
    with pytest.raises(RuntimeError, match="MARKETO_PROVIDER=live needs"):
        check_production_runtime(_prod(marketo_provider="live"))
    check_production_runtime(_live(_prod(marketo_provider="live")))


def test_the_api_refuses_live_without_credentials_in_development_too():
    s = Settings(_env_file=None, environment="development", marketo_provider="live")
    with pytest.raises(RuntimeError, match="MARKETO_PROVIDER=live needs"):
        check_production_runtime(s)


def test_the_worker_check_skips_the_api_only_checks():
    """No JWT secret, a console email provider, and a localhost portal URL are API problems; the
    worker check must not see them."""
    s = Settings(
        _env_file=None,
        environment="production",
        jwt_secret="dev-secret-change-me",
        email_provider="console",
        admin_portal_enabled=True,
    )
    with pytest.raises(RuntimeError):
        check_production_runtime(s)
    check_worker_runtime(s)  # does not raise
