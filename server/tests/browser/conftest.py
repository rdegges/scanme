import pytest
from playwright.async_api import async_playwright

from tests.browser.harness import synthetic_portal


def pytest_sessionfinish(session, exitstatus):
    """A required browser scenario skipped for missing tooling is not an acceptance pass."""
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    if reporter and reporter.stats.get("skipped"):
        session.exitstatus = 1


@pytest.fixture
def portal(monkeypatch):
    with synthetic_portal(monkeypatch) as url:
        yield url


@pytest.fixture
def javascript_enabled():
    return True


@pytest.fixture
async def browser_page(javascript_enabled):
    # Missing Playwright/browser installation must fail, never silently skip this suite.
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(
            viewport={"width": 1280, "height": 900}, java_script_enabled=javascript_enabled
        )
        yield page
        await browser.close()
