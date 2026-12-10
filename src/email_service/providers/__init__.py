from __future__ import annotations

from email_service.clock import Clock, SystemClock
from email_service.config import Settings
from email_service.providers.base import EmailSender
from email_service.providers.console import ConsoleSender
from email_service.providers.simulated import SimulatedSender
from email_service.providers.smtp import SmtpSender


def build_sender(settings: Settings, clock: Clock | None = None) -> EmailSender:
    if settings.email_provider == "smtp":
        return SmtpSender(settings)
    if settings.email_provider == "simulated":
        return SimulatedSender(
            clock=clock or SystemClock(), slow_seconds=settings.simulated_slow_seconds
        )
    return ConsoleSender()
