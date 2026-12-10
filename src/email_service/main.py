"""FastAPI app factory and lifespan.

Run with: ``uv run uvicorn email_service.main:app --reload``
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from email_service.api.routes import health
from email_service.config import Settings, get_settings
from email_service.logging_config import configure_logging

logger = logging.getLogger(__name__)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # Phase 1+: initialise DB engine; Phase 2+: start/stop the delivery worker here.
        logger.info("starting email-notification-service (env=%s)", settings.app_env)
        yield
        logger.info("stopped email-notification-service")

    app = FastAPI(title="Email Notification Service", version="0.1.0", lifespan=lifespan)
    app.state.settings = settings
    app.dependency_overrides[get_settings] = lambda: settings
    app.include_router(health.router)
    return app


app = create_app()
