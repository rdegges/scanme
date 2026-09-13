"""`make otp` prints the newest console sign-in code. Pin its sed script against a log line the
console email provider really produces, formatted the way the app really configures logging."""

import asyncio
import logging
import re
import subprocess
from pathlib import Path

import pytest

from app.core.email import ConsoleEmailProvider


@pytest.mark.parametrize("prefix", ["api-1  | ", "scanme-api-1    | "])
def test_make_otp_reads_a_real_console_email_line(prefix):
    """`make otp` parses the api log with a sed script. Pin that script against a log line the
    console provider really produces, formatted the way the app really configures logging."""
    root = Path(__file__).resolve().parents[1]
    records = []
    handler = logging.Handler()
    handler.emit = records.append
    logger = logging.getLogger("scanme.email")
    logger.addHandler(handler)
    # Alembic's fileConfig (conftest migrations) disables loggers that already exist.
    previous = (logger.level, logger.disabled)
    logger.setLevel(logging.INFO)
    logger.disabled = False
    try:
        asyncio.run(ConsoleEmailProvider().send_otp("owner@example.com", "428913"))
    finally:
        logger.setLevel(previous[0])
        logger.disabled = previous[1]
        logger.removeHandler(handler)
    (record,) = records
    # The live root logger belongs to pytest here, so take the format the app really configures.
    app_format = re.search(r'format="([^"]+)"', (root / "app" / "main.py").read_text()).group(1)
    line = prefix + logging.Formatter(app_format).format(record)

    makefile = (root / "Makefile").read_text()
    recipe = makefile.split("\notp:", 1)[1].split("\n\n", 1)[0]
    script = re.search(r"sed -E '(.+)'", recipe).group(1).replace("$$", "$")
    result = subprocess.run(
        ["sed", "-E", script], input=line, capture_output=True, text=True, check=True
    )
    assert "[console-email]" not in result.stdout, f"sed did not match: {line!r}"
    assert "428913" in result.stdout and "owner@example.com" in result.stdout
