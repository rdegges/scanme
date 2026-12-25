"""An encrypted SMTP connection must also authenticate the mail server."""

import ssl
from email.message import EmailMessage
from unittest.mock import MagicMock

from app.core.email import SmtpEmailProvider


def test_smtp_verifies_server_certificate_and_hostname(monkeypatch):
    transport = MagicMock()
    monkeypatch.setattr("app.core.email.smtplib.SMTP", transport)
    SmtpEmailProvider._send(EmailMessage())
    server = transport.return_value.__enter__.return_value
    context = server.starttls.call_args.kwargs["context"]
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True
    server.send_message.assert_called_once()


def test_credentials_are_never_sent_before_the_tls_handshake(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "smtp_user", "postmaster@example.com")
    monkeypatch.setattr(settings, "smtp_password", "hunter2")
    transport = MagicMock()
    monkeypatch.setattr("app.core.email.smtplib.SMTP", transport)
    SmtpEmailProvider._send(EmailMessage())
    server = transport.return_value.__enter__.return_value
    order = [call[0] for call in server.method_calls]
    assert order == ["starttls", "login", "send_message"]
    server.login.assert_called_once_with("postmaster@example.com", "hunter2")


def test_a_failed_quit_after_the_message_was_accepted_counts_as_sent(monkeypatch, caplog):
    """The code is stored and throttled like any sent code: the person has it in their inbox."""
    import smtplib

    from app.core.email import log

    monkeypatch.setattr(log, "disabled", False)  # see test_make_otp.py
    transport = MagicMock()
    transport.return_value.__exit__.side_effect = smtplib.SMTPResponseException(451, b"bye")
    monkeypatch.setattr("app.core.email.smtplib.SMTP", transport)
    SmtpEmailProvider._send(EmailMessage())
    transport.return_value.__enter__.return_value.send_message.assert_called_once()
    assert "QUIT failed after the message" in caplog.text
