"""Outbound email with pluggable backends.

* ``console`` logs messages. It is for local development only and is refused in
  any other environment because it would write verification links to logs.
* ``memory`` keeps messages in ``memory_outbox`` for automated tests.
* ``smtp`` delivers through the configured SMTP server (stdlib ``smtplib``).
"""

import logging
import smtplib
from dataclasses import dataclass
from email.message import EmailMessage

from app.core.config import Settings, get_settings

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class OutgoingEmail:
    to: str
    subject: str
    body: str


memory_outbox: list[OutgoingEmail] = []


class EmailConfigurationError(RuntimeError):
    pass


def send_email(to: str, subject: str, body: str, settings: Settings | None = None) -> None:
    settings = settings or get_settings()
    message = OutgoingEmail(to=to, subject=subject, body=body)
    backend = settings.email_backend.lower()
    env = settings.app_env.lower()

    if backend == "memory":
        if env != "test":
            raise EmailConfigurationError("The memory email backend is only allowed when APP_ENV=test")
        memory_outbox.append(message)
    elif backend == "console":
        if env != "development":
            raise EmailConfigurationError("The console email backend is only allowed when APP_ENV=development")
        logger.info("DEV EMAIL to=%s subject=%s\n%s", to, subject, body)
    elif backend == "smtp":
        _send_smtp(message, settings)
    else:
        raise EmailConfigurationError(f"Unknown EMAIL_BACKEND {settings.email_backend!r}")


def _send_smtp(message: OutgoingEmail, settings: Settings) -> None:
    if not settings.smtp_host:
        raise EmailConfigurationError("SMTP_HOST must be configured for the smtp email backend")
    email = EmailMessage()
    email["From"] = settings.email_from
    email["To"] = message.to
    email["Subject"] = message.subject
    email.set_content(message.body)
    with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=15) as client:
        if settings.smtp_starttls:
            client.starttls()
        if settings.smtp_username:
            client.login(settings.smtp_username, settings.smtp_password or "")
        client.send_message(email)
