"""Wires the long-lived application objects together.

The container is stored on ``app.state.container``; routes reach it through ``api/deps.py``.
Tests build it through ``create_app(..., clock=..., sender=...)`` to swap in fakes.
"""

from __future__ import annotations

from dataclasses import dataclass

import httpx

from email_service.clock import Clock, SystemClock
from email_service.config import Settings
from email_service.db.session import Database
from email_service.notifications.webhook import CompletionNotifier
from email_service.providers import build_sender
from email_service.providers.base import EmailSender
from email_service.worker.dispatcher import Dispatcher
from email_service.worker.runner import DeliveryWorker


@dataclass
class Container:
    settings: Settings
    clock: Clock
    db: Database
    sender: EmailSender
    notifier: CompletionNotifier
    dispatcher: Dispatcher
    worker: DeliveryWorker


def build_container(
    settings: Settings,
    *,
    clock: Clock | None = None,
    sender: EmailSender | None = None,
    webhook_transport: httpx.AsyncBaseTransport | None = None,
) -> Container:
    clock = clock or SystemClock()
    db = Database(settings.database_url)
    sender = sender or build_sender(settings, clock)
    notifier = CompletionNotifier(
        settings=settings,
        db=db,
        clock=clock,
        http=httpx.AsyncClient(transport=webhook_transport, follow_redirects=False),
    )
    dispatcher = Dispatcher(
        settings=settings,
        db=db,
        sender=sender,
        clock=clock,
        on_campaign_finished=notifier.schedule,
    )
    worker = DeliveryWorker(
        dispatcher,
        poll_interval=settings.worker_poll_interval_seconds,
        shutdown_grace=settings.shutdown_grace_seconds,
    )
    return Container(
        settings=settings,
        clock=clock,
        db=db,
        sender=sender,
        notifier=notifier,
        dispatcher=dispatcher,
        worker=worker,
    )
