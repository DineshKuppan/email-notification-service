"""Wires the long-lived application objects together.

The container is stored on ``app.state.container``; routes reach it through ``api/deps.py``.
Tests build it through ``create_app(..., clock=..., sender=...)`` to swap in fakes.
"""

from __future__ import annotations

from dataclasses import dataclass

from email_service.clock import Clock, SystemClock
from email_service.config import Settings
from email_service.db.session import Database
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
    dispatcher: Dispatcher
    worker: DeliveryWorker


def build_container(
    settings: Settings,
    *,
    clock: Clock | None = None,
    sender: EmailSender | None = None,
) -> Container:
    clock = clock or SystemClock()
    db = Database(settings.database_url)
    sender = sender or build_sender(settings)
    dispatcher = Dispatcher(settings=settings, db=db, sender=sender, clock=clock)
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
        dispatcher=dispatcher,
        worker=worker,
    )
