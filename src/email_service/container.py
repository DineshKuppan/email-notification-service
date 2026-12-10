"""Wires the long-lived application objects together.

The container is stored on ``app.state.container``; routes reach it through ``api/deps.py``.
Tests build it through ``create_app(..., clock=..., sender=...)`` to swap in fakes.
"""

from __future__ import annotations

from dataclasses import dataclass

from email_service.clock import Clock, SystemClock
from email_service.config import Settings
from email_service.db.session import Database


@dataclass
class Container:
    settings: Settings
    clock: Clock
    db: Database


def build_container(settings: Settings, *, clock: Clock | None = None) -> Container:
    return Container(
        settings=settings,
        clock=clock or SystemClock(),
        db=Database(settings.database_url),
    )
