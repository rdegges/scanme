"""The extraction stub answers every photo with the same canned contact, so a hosted deployment
must never run it: the boot checks refuse it, and the stub itself refuses to be built there."""

import pytest

from app.config import Settings, settings
from app.core.extraction import StubExtractionProvider, get_extraction_provider
from app.core.guardrails import (
    check_production_runtime,
    check_worker_runtime,
    integration_violations,
)

MESSAGE = "EXTRACTION_PROVIDER=stub is for tests and local development"


@pytest.mark.parametrize("environment", ["production", "staging"])
@pytest.mark.parametrize("value", ["stub", "STUB", " stub "])
def test_hosted_boot_checks_refuse_the_stub(environment, value):
    s = Settings(_env_file=None, environment=environment, extraction_provider=value)
    assert any(MESSAGE in p for p in integration_violations(s))
    with pytest.raises(RuntimeError, match=MESSAGE):
        check_worker_runtime(s)
    with pytest.raises(RuntimeError, match=MESSAGE):
        check_production_runtime(s)


@pytest.mark.parametrize("environment", ["development", "test"])
def test_local_environments_allow_the_stub(environment):
    s = Settings(_env_file=None, environment=environment, extraction_provider="stub")
    assert not [p for p in integration_violations(s) if "EXTRACTION_PROVIDER" in p]
    check_worker_runtime(s)


@pytest.mark.parametrize("value", ["claude", "disabled"])
def test_hosted_allows_the_real_providers(value):
    s = Settings(_env_file=None, environment="production", extraction_provider=value)
    assert not [p for p in integration_violations(s) if "EXTRACTION_PROVIDER" in p]


@pytest.mark.parametrize("environment", ["production", "staging"])
def test_the_stub_itself_refuses_a_hosted_environment(monkeypatch, environment):
    monkeypatch.setattr(settings, "environment", environment)
    monkeypatch.setattr(settings, "extraction_provider", "stub")
    with pytest.raises(RuntimeError, match="tests and local development"):
        StubExtractionProvider()
    with pytest.raises(RuntimeError, match="tests and local development"):
        get_extraction_provider()


def test_the_stub_builds_in_development(monkeypatch):
    monkeypatch.setattr(settings, "environment", "development")
    monkeypatch.setattr(settings, "extraction_provider", "stub")
    assert get_extraction_provider().name == "stub"
