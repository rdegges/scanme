"""A sign-in code that the mail server does not take is a 503 with a stable body, not a 500.

The failed start stores no code, so the next start for the address is not throttled, and the
log tells the operator which server and which step failed, without the code."""

import smtplib
import ssl
from unittest.mock import MagicMock

import pytest

from app.config import settings
from app.core import auth as identity
from app.core.auth import EMAIL_NOT_SENT
from app.core.email import SmtpEmailProvider
from app.core.email import log as email_log
from app.models import AuthRequest
from tests.test_web_auth_hardening import count, form_page, raw_post

CODE = "424242"
UNTRUSTED = ssl.SSLCertVerificationError(
    1, "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: self-signed certificate"
)


@pytest.fixture
def smtp(monkeypatch):
    """The real SMTP provider over a fake smtplib.SMTP. Returns the mock; a test sets a failure
    on it, and clears it to let the next send through."""
    monkeypatch.setattr(settings, "smtp_host", "mail.example.com")
    monkeypatch.setattr(settings, "smtp_port", 587)
    monkeypatch.setattr(identity, "get_email_provider", lambda: SmtpEmailProvider())
    monkeypatch.setattr(identity.security, "generate_otp", lambda: CODE)
    transport = MagicMock()
    monkeypatch.setattr("app.core.email.smtplib.SMTP", transport)
    # The migrations' logging config disables loggers that exist before it runs (as in
    # test_make_otp.py).
    monkeypatch.setattr(email_log, "disabled", False)
    return transport


def _server(transport):
    return transport.return_value.__enter__.return_value


def _fail(transport, step, monkeypatch):
    server = _server(transport)
    if step == "connect":
        transport.side_effect = ConnectionRefusedError(111, "Connection refused")
    elif step == "starttls":
        server.starttls.side_effect = UNTRUSTED
    elif step == "login":
        monkeypatch.setattr(settings, "smtp_user", "postmaster@example.com")
        monkeypatch.setattr(settings, "smtp_password", "hunter2")
        server.login.side_effect = smtplib.SMTPAuthenticationError(535, b"5.7.8 bad credentials")
    elif step == "send":
        server.send_message.side_effect = smtplib.SMTPRecipientsRefused(
            {"alice@example.com": (550, b"5.1.1 mailbox unavailable")}
        )


async def _start(client, email="alice@example.com"):
    return await client.post("/v1/auth/email/start", json={"email": email})


@pytest.mark.parametrize("step", ["connect", "starttls", "login", "send"])
async def test_a_send_the_server_refuses_is_a_503_and_logs_the_step(
    client, smtp, step, caplog, monkeypatch
):
    _fail(smtp, step, monkeypatch)
    r = await _start(client)
    assert r.status_code == 503, r.text
    assert r.json() == {"detail": EMAIL_NOT_SENT}
    assert r.headers["cache-control"] == "no-store"
    assert await count(AuthRequest) == 0
    lines = [rec.getMessage() for rec in caplog.records if rec.name == "scanme.email"]
    assert len(lines) == 1, lines
    # The operator gets the server, the step, and the domain; never the code, the address, or
    # the password.
    server, rest = lines[0].split(": ", 1)
    assert server == "SMTP mail.example.com:587"
    assert rest.startswith(f"the sign-in email to @example.com was not sent; {step} failed (")
    for secret in (CODE, "alice@example.com", "hunter2"):
        assert secret not in caplog.text


async def test_the_untrusted_certificate_reason_is_in_the_log(client, smtp, caplog, monkeypatch):
    _fail(smtp, "starttls", monkeypatch)
    assert (await _start(client)).status_code == 503
    assert "CERTIFICATE_VERIFY_FAILED" in caplog.text
    assert "SSLCertVerificationError" in caplog.text


async def test_a_failed_send_is_not_throttled_and_a_delivered_one_is(client, smtp, monkeypatch):
    _fail(smtp, "starttls", monkeypatch)
    assert (await _start(client)).status_code == 503
    # Nothing reached the inbox, so a retry is not a 429.
    assert (await _start(client)).status_code == 503
    _server(smtp).starttls.side_effect = None
    r = await _start(client)
    assert r.status_code == 200, r.text
    assert await count(AuthRequest) == 1
    assert (await _start(client)).status_code == 429


async def test_a_timeout_is_a_503(client, smtp):
    _server(smtp).send_message.side_effect = TimeoutError("timed out")
    assert (await _start(client)).status_code == 503


async def test_portal_shows_the_mail_message_and_stores_no_code(browser, smtp, monkeypatch):
    _fail(smtp, "starttls", monkeypatch)
    for _ in range(2):  # a second try is the same message, not the throttle
        token = await form_page(browser)
        body = f"csrf_token={token}&email=alice@example.com".encode()
        page = await raw_post(browser, "/admin/auth/email/start", body)
        assert page.status_code == 503
        assert "We could not send the sign-in code" in page.text
        assert "alice@example.com" not in page.text
        assert await count(AuthRequest) == 0
