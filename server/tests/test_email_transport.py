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
