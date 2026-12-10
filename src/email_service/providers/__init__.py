from __future__ import annotations

from email_service.config import Settings
from email_service.providers.base import EmailSender
from email_service.providers.console import ConsoleSender
from email_service.providers.smtp import SmtpSender


def build_sender(settings: Settings) -> EmailSender:
    if settings.email_provider == "smtp":
        return SmtpSender(settings)
    return ConsoleSender()
