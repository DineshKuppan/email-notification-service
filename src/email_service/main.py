"""FastAPI app factory and lifespan.

Run with: ``uv run uvicorn email_service.main:create_app --factory --reload``
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI

from email_service.api.routes import campaigns, events, health, lists
from email_service.clock import Clock
from email_service.config import Settings, get_settings
from email_service.container import build_container
from email_service.logging_config import configure_logging
from email_service.providers.base import EmailSender

logger = logging.getLogger(__name__)


def create_app(
    settings: Settings | None = None,
    *,
    clock: Clock | None = None,
    sender: EmailSender | None = None,
    webhook_transport: httpx.AsyncBaseTransport | None = None,
) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings)
    container = build_container(
        settings, clock=clock, sender=sender, webhook_transport=webhook_transport
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        logger.info("starting email-notification-service (env=%s)", settings.app_env)
        await container.db.create_all()
        if settings.worker_enabled:
            container.worker.start()
        try:
            yield
        finally:
            await container.worker.stop()
            await container.notifier.aclose(grace=settings.shutdown_grace_seconds)
            await container.sender.close()
            await container.db.dispose()
            logger.info("stopped email-notification-service")

    app = FastAPI(title="Email Notification Service", version="0.1.0", lifespan=lifespan)
    app.state.settings = settings
    app.state.container = container
    app.dependency_overrides[get_settings] = lambda: settings
    app.include_router(health.router)
    app.include_router(lists.router, prefix=settings.api_prefix)
    app.include_router(campaigns.router, prefix=settings.api_prefix)
    app.include_router(events.router, prefix=settings.api_prefix)
    return app
