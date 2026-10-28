"""The workers' boot check and the Marketo provider guards (spec MKT-1).

The workers get no JWT secret on Render, so they must not run the API's checks. They run only
the integration checks, with the same hosted-environment detection. These tests start a fresh
interpreter with the exact Render environment of each worker: an in-process run would inherit
the suite's forced test settings and prove nothing about a deploy.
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

# render.yaml's scanme-worker and scanme-marketo-worker envVars, key for key (the suite's
# container mounts only server/, so the blueprint is copied, not read: change both together).
# Values are placeholders; Render also sets RENDER=true on every service. Absent: JWT_SECRET,
# EMAIL_PROVIDER, the portal and sign-in settings, and MARKETO_* on scanme-worker.
RENDER_WORKER_ENV = {
    "DATABASE_URL": "postgresql://scanme:placeholder@scanme-db:5432/scanme",
    "REDIS_URL": "redis://scanme-redis:6379",
    "ENVIRONMENT": "production",
    "ANTHROPIC_API_KEY": "",
    "EXTRACTION_MODEL_ID": "claude-sonnet-4-6",
    "S3_REGION": "us-east-1",
    "S3_BUCKET": "scanme-uploads",
    "S3_ACCESS_KEY_ID": "placeholder",
    "S3_SECRET_ACCESS_KEY": "placeholder",
    "ALERT_WEBHOOK_URL": "",
}
RENDER_MARKETO_WORKER_ENV = {
    "DATABASE_URL": "postgresql://scanme:placeholder@scanme-db:5432/scanme",
    "REDIS_URL": "redis://scanme-redis:6379",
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

# Each worker with its own Render environment.
WORKERS = {
    "WorkerSettings": RENDER_WORKER_ENV,
    "MarketoWorkerSettings": RENDER_MARKETO_WORKER_ENV,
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
    # Only the Render env reaches the child: no suite settings, and a working directory with
    # no .env file for pydantic-settings to read.
    env = {
        "PATH": os.environ.get("PATH", ""),
        "PYTHONPATH": str(ROOT),
        "RENDER": "true",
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
def test_the_worker_starts_under_the_render_worker_env(tmp_path, worker):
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
    that ran the API's checks would crash-loop on Render."""
    result = _run(_START_API_CHECK, tmp_path)
    assert result.returncode != 0
    assert "JWT_SECRET" in result.stderr


@pytest.mark.parametrize("worker", WORKERS)
@pytest.mark.parametrize(
    ("provider", "needle"),
    [("stub", "MARKETO_PROVIDER=stub"), ("live", NEEDS_CREDENTIALS)],
)
def test_the_worker_refuses_marketo_stub_and_live_without_credentials_on_render(
    tmp_path, worker, provider, needle
):
    result = _run(_START_WORKER, tmp_path, worker, MARKETO_PROVIDER=provider)
    assert result.returncode != 0
    assert needle in result.stderr
    assert "worker started" not in result.stdout


def test_the_marketo_worker_starts_live_with_credentials_on_render(tmp_path):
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
    """scanme-worker no longer pushes to Marketo: it neither builds a client nor reads the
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


def _settings(monkeypatch, environment: str, provider: str, render: bool = False) -> Settings:
    if render:
        monkeypatch.setenv("RENDER", "true")
    else:
        monkeypatch.delenv("RENDER", raising=False)
    return Settings(_env_file=None, environment=environment, marketo_provider=provider)


HOSTED = [("production", False), ("staging", False), ("development", True), ("test", True)]
LOCAL = [("development", False), ("test", False)]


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


@pytest.mark.parametrize(("environment", "render"), HOSTED + LOCAL)
def test_disabled_passes_everywhere(monkeypatch, environment, render):
    s = _settings(monkeypatch, environment, "disabled", render)
    assert integration_violations(s) == []
    check_worker_runtime(s)  # does not raise


@pytest.mark.parametrize(("environment", "render"), HOSTED)
def test_stub_is_refused_in_every_hosted_environment(monkeypatch, environment, render):
    s = _settings(monkeypatch, environment, "stub", render)
    assert is_hosted(s)
    assert any("MARKETO_PROVIDER=stub" in p for p in integration_violations(s))
    with pytest.raises(RuntimeError, match="MARKETO_PROVIDER=stub"):
        check_worker_runtime(s)


@pytest.mark.parametrize(("environment", "render"), LOCAL)
def test_stub_is_allowed_locally(monkeypatch, environment, render):
    s = _settings(monkeypatch, environment, "stub", render)
    assert not is_hosted(s)
    assert integration_violations(s) == []
    check_worker_runtime(s)


def _live(s: Settings, **over: str) -> Settings:
    values = {k.lower(): v for k, v in LIVE_CREDENTIALS.items()}
    return s.model_copy(update={**values, **over})


@pytest.mark.parametrize(("environment", "render"), HOSTED + LOCAL)
def test_live_with_credentials_passes_everywhere(monkeypatch, environment, render):
    s = _live(_settings(monkeypatch, environment, "live", render))
    assert integration_violations(s) == []
    check_worker_runtime(s)


@pytest.mark.parametrize(("environment", "render"), HOSTED + LOCAL)
@pytest.mark.parametrize(
    "missing", ["marketo_base_url", "marketo_client_id", "marketo_client_secret"]
)
def test_live_without_each_credential_is_refused_everywhere(
    monkeypatch, environment, render, missing
):
    s = _live(_settings(monkeypatch, environment, "live", render), **{missing: "  "})
    (problem,) = integration_violations(s)
    assert problem == f"MARKETO_PROVIDER=live needs {missing.upper()}"
    with pytest.raises(RuntimeError, match=missing.upper()):
        check_worker_runtime(s)
    with pytest.raises(RuntimeError, match=missing.upper()):
        check_production_runtime(s)


def test_live_needs_an_https_base_url(monkeypatch):
    s = _live(_settings(monkeypatch, "development", "live"), marketo_base_url="http://x.example")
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


def test_the_worker_check_skips_the_api_only_checks(monkeypatch):
    """No JWT secret, a console email provider, and a localhost portal URL are API problems; the
    worker check must not see them."""
    monkeypatch.setenv("RENDER", "true")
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
