import asyncio
import logging
import smtplib
import ssl
from email.message import EmailMessage
from functools import lru_cache

from app.config import settings

log = logging.getLogger("scanme.email")


class EmailDeliveryError(Exception):
    """The mail server did not accept the message: no connection, a failed TLS handshake (an
    untrusted certificate, for example), refused credentials, or a refused message."""


class EmailProvider:
    async def send_otp(self, email: str, code: str) -> None:
        raise NotImplementedError


class ConsoleEmailProvider(EmailProvider):
    """Dev default: logs the code. Never enabled in production."""

    async def send_otp(self, email: str, code: str) -> None:
        log.info("[console-email] OTP for %s -> %s", email, code)


class MemoryEmailProvider(EmailProvider):
    """Used by the test suite to read back the last code sent to an address."""

    def __init__(self) -> None:
        self.sent: dict[str, str] = {}

    async def send_otp(self, email: str, code: str) -> None:
        self.sent[email] = code


class SmtpEmailProvider(EmailProvider):
    async def send_otp(self, email: str, code: str) -> None:
        if not settings.smtp_host:
            raise RuntimeError("EMAIL_PROVIDER=smtp but SMTP_HOST is not configured")
        msg = EmailMessage()
        msg["From"] = settings.email_from
        msg["To"] = email
        msg["Subject"] = "Your scanme verification code"
        msg.set_content(f"Your scanme verification code is {code}\nIt expires in 10 minutes.")
        await asyncio.to_thread(self._send, msg)

    @staticmethod
    def _send(msg: EmailMessage) -> None:
        # The log names the server, the step, and the error for the operator. It never has the
        # message, the code, or the SMTP password; only the recipient's domain.
        step = "connect"
        try:
            with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=15) as server:
                step = "starttls"
                server.starttls(context=ssl.create_default_context())
                if settings.smtp_user:
                    step = "login"
                    server.login(settings.smtp_user, settings.smtp_password)
                step = "send"
                server.send_message(msg)
                step = "quit"
        except (smtplib.SMTPException, OSError) as exc:  # ssl.SSLError is an OSError
            where = f"{settings.smtp_host}:{settings.smtp_port}"
            domain = str(msg["To"]).rsplit("@", 1)[-1]
            detail = str(exc)
            if isinstance(exc, smtplib.SMTPRecipientsRefused):  # its text has the full address
                detail = "; ".join(f"{c} {m!r}" for c, m in exc.recipients.values())
            if step == "quit":
                # The server accepted the message; only the goodbye failed. It is sent.
                log.warning("SMTP %s: QUIT failed after the message to @%s was accepted (%s: %s)",
                            where, domain, type(exc).__name__, detail)
                return
            log.error("SMTP %s: the sign-in email to @%s was not sent; %s failed (%s: %s)",
                      where, domain, step, type(exc).__name__, detail)
            raise EmailDeliveryError(step) from exc


class DisabledEmailProvider(EmailProvider):
    """EMAIL_PROVIDER=disabled: the OTP routes 404 before reaching this, so a send is a bug."""

    async def send_otp(self, email: str, code: str) -> None:
        raise RuntimeError("email sign-in is disabled (EMAIL_PROVIDER=disabled)")


@lru_cache
def get_email_provider() -> EmailProvider:
    provider = settings.email_provider.lower()
    if provider == "disabled":
        return DisabledEmailProvider()
    if provider == "memory":
        return MemoryEmailProvider()
    if provider == "smtp":
        return SmtpEmailProvider()
    return ConsoleEmailProvider()
