"""The worker split as deployed: render.yaml and docker-compose.yml start each worker with the
settings class it is meant to run, and give the Marketo settings only to the Marketo worker.

test_guardrails_worker.py boots each worker with a hand copy of its render.yaml envVars; this
file checks that copy against the blueprint so the two cannot drift apart. The suite's
container mounts only server/, so the blueprint checks run where the repository is checked
out (CI), or with SCANME_REPO_ROOT pointing at a mounted checkout.
"""

import os
from pathlib import Path

import pytest
import yaml

from app import worker
from tests.test_guardrails_worker import RENDER_MARKETO_WORKER_ENV, RENDER_WORKER_ENV

SERVER = Path(__file__).resolve().parents[1]
REPO = Path(os.environ.get("SCANME_REPO_ROOT") or SERVER.parent)
BLUEPRINT = REPO / "render.yaml"


def _settings_class(command: str):
    program, target = command.split()
    assert program == "arq"
    module, _, name = target.rpartition(".")
    assert module == "app.worker"
    return getattr(worker, name)


@pytest.fixture(scope="module")
def services() -> dict[str, dict]:
    if not BLUEPRINT.is_file():
        pytest.skip(f"{BLUEPRINT} is not mounted (set SCANME_REPO_ROOT)")
    blueprint = yaml.safe_load(BLUEPRINT.read_text())
    return {service["name"]: service for service in blueprint["services"]}


@pytest.fixture(scope="module")
def compose() -> dict[str, dict]:
    return yaml.safe_load((SERVER / "docker-compose.yml").read_text())["services"]


def _keys(service: dict) -> set[str]:
    return {item["key"] for item in service.get("envVars", [])}


def test_each_render_worker_runs_its_own_settings_class(services):
    assert _settings_class(services["scanme-worker"]["dockerCommand"]) is worker.WorkerSettings
    marketo = services["scanme-marketo-worker"]
    assert _settings_class(marketo["dockerCommand"]) is worker.MarketoWorkerSettings
    assert marketo["type"] == "worker"
    # Two Marketo workers would race for the same claims and the same call budget.
    assert marketo["numInstances"] == 1
    # The give-back on SIGTERM needs time before Render kills the process.
    assert marketo["maxShutdownDelaySeconds"] >= 30


def test_the_boot_tests_copy_of_each_worker_env_matches_the_blueprint(services):
    assert _keys(services["scanme-worker"]) == set(RENDER_WORKER_ENV)
    assert _keys(services["scanme-marketo-worker"]) == set(RENDER_MARKETO_WORKER_ENV)


def test_only_the_marketo_worker_gets_marketo_settings_and_no_worker_gets_the_jwt(services):
    assert not {k for k in _keys(services["scanme-worker"]) if k.startswith("MARKETO_")}
    assert {k for k in _keys(services["scanme-marketo-worker"]) if k.startswith("MARKETO_")}
    for name in ("scanme-worker", "scanme-marketo-worker"):
        assert "JWT_SECRET" not in _keys(services[name])


def test_compose_runs_the_same_split(compose):
    assert _settings_class(compose["worker"]["command"]) is worker.WorkerSettings
    assert _settings_class(compose["marketo-worker"]["command"]) is worker.MarketoWorkerSettings
    assert not [k for k in compose["worker"]["environment"] if k.startswith("MARKETO_")]
    marketo_env = compose["marketo-worker"]["environment"]
    assert set(RENDER_MARKETO_WORKER_ENV) <= set(marketo_env)
    # The Marketo worker's startup waits for the api's migrations.
    assert compose["marketo-worker"]["depends_on"]["api"]["condition"] == "service_healthy"
