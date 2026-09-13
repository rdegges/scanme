def pytest_sessionfinish(session, exitstatus):
    """A required browser scenario skipped for missing tooling is not an acceptance pass."""
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    if reporter and reporter.stats.get("skipped"):
        session.exitstatus = 1
