"""The worker split as deployed: deploy/compose.yaml and docker-compose.yml start each worker with
the settings class it is meant to run, and give the Marketo settings only to the Marketo worker.

test_guardrails_worker.py boots each worker with a hand copy of its deploy/compose.yaml
environment; this file checks that copy against the compose file so the two cannot drift apart.
The suite's container mounts only server/, so the deploy/ checks run where the repository is
checked out (CI), or with SCANME_REPO_ROOT pointing at a mounted checkout.
"""

import os
import re
from pathlib import Path

import pytest
import yaml

from app import worker
from tests.test_guardrails_worker import DEPLOY_MARKETO_WORKER_ENV, DEPLOY_WORKER_ENV

SERVER = Path(__file__).resolve().parents[1]
REPO = Path(os.environ.get("SCANME_REPO_ROOT") or SERVER.parent)
DEPLOY = REPO / "deploy" / "compose.yaml"
WORKERS = ("worker", "marketo-worker")


def _settings_class(command: str):
    program, target = command.split()
    assert program == "arq"
    module, _, name = target.rpartition(".")
    assert module == "app.worker"
    return getattr(worker, name)


def _seconds(duration: str) -> int:
    """A compose duration such as 60s, 1m or 1m30s, in whole seconds."""
    match = re.fullmatch(r"(?:(\d+)m)?(?:(\d+)s)?", duration)
    assert match and duration, f"unexpected duration {duration!r}"
    minutes, seconds = match.groups()
    return int(minutes or 0) * 60 + int(seconds or 0)


@pytest.fixture(scope="module")
def deploy() -> dict[str, dict]:
    if not DEPLOY.is_file():
        pytest.skip(f"{DEPLOY} is not mounted (set SCANME_REPO_ROOT)")
    return yaml.safe_load(DEPLOY.read_text())["services"]


@pytest.fixture(scope="module")
def compose() -> dict[str, dict]:
    return yaml.safe_load((SERVER / "docker-compose.yml").read_text())["services"]


def _keys(service: dict) -> set[str]:
    environment = service.get("environment", {})
    assert isinstance(environment, dict), "write the environment as a mapping"
    return set(environment)


def test_each_deployed_worker_runs_its_own_settings_class(deploy):
    assert _settings_class(deploy["worker"]["command"]) is worker.WorkerSettings
    marketo = deploy["marketo-worker"]
    assert _settings_class(marketo["command"]) is worker.MarketoWorkerSettings
    # Two Marketo workers would race for the same claims and the same call budget.
    assert marketo["deploy"]["replicas"] == 1
    assert "scale" not in marketo
    # The give-back on SIGTERM needs time before Docker kills the process.
    assert _seconds(marketo["stop_grace_period"]) >= 30


def test_the_boot_tests_copy_of_each_worker_env_matches_the_compose_file(deploy):
    assert _keys(deploy["worker"]) == set(DEPLOY_WORKER_ENV)
    assert _keys(deploy["marketo-worker"]) == set(DEPLOY_MARKETO_WORKER_ENV)


def test_only_the_marketo_worker_gets_marketo_settings_and_no_worker_gets_the_jwt(deploy):
    assert not {k for k in _keys(deploy["worker"]) if k.startswith("MARKETO_")}
    assert {k for k in _keys(deploy["marketo-worker"]) if k.startswith("MARKETO_")}
    for name in WORKERS:
        assert "JWT_SECRET" not in _keys(deploy[name])


def test_every_app_service_is_production_and_only_caddy_publishes_ports(deploy):
    built = [name for name, service in deploy.items() if "build" in service]
    assert set(built) == {"migrate", "api", *WORKERS}
    for name in built:
        assert deploy[name]["environment"]["ENVIRONMENT"] == "production", name
    assert [name for name, service in deploy.items() if service.get("ports")] == ["caddy"]


def test_compose_runs_the_same_split(compose):
    assert _settings_class(compose["worker"]["command"]) is worker.WorkerSettings
    assert _settings_class(compose["marketo-worker"]["command"]) is worker.MarketoWorkerSettings
    assert not [k for k in compose["worker"]["environment"] if k.startswith("MARKETO_")]
    marketo_env = compose["marketo-worker"]["environment"]
    assert set(DEPLOY_MARKETO_WORKER_ENV) <= set(marketo_env)
    # The Marketo worker's startup waits for the api's migrations.
    assert compose["marketo-worker"]["depends_on"]["api"]["condition"] == "service_healthy"
