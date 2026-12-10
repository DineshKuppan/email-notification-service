"""FastAPI app factory and lifespan.

Run with: ``uv run uvicorn email_service.main:create_app --factory --reload``
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from fastapi import Depends, FastAPI, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy.exc import OperationalError

from email_service.api.deps import require_api_key
from email_service.api.routes import campaigns, events, health, lists, unsubscribe
from email_service.clock import Clock
from email_service.config import Settings, get_settings
from email_service.container import build_container
from email_service.db.migrate import migrate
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
        if settings.auto_migrate:
            await migrate(container.db)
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

    @app.exception_handler(OperationalError)
    async def database_unavailable(request: Request, exc: OperationalError) -> JSONResponse:
        # e.g. SQLite "database is locked" past busy_timeout, or Postgres connection loss.
        # Tell the client to retry rather than returning an opaque 500.
        logger.warning("database unavailable during %s %s: %s", request.method, request.url, exc)
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"detail": "The service is temporarily unavailable. Please retry."},
            headers={"Retry-After": "5"},
        )

    if settings.cors_allowed_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.cors_allowed_origins,
            allow_methods=["GET", "POST", "OPTIONS"],
            allow_headers=["Authorization", "Content-Type", "Idempotency-Key"],
            expose_headers=["Location"],
            allow_credentials=False,  # API keys travel in a header, not in cookies
            max_age=600,
        )
    if not settings.auth_enabled:
        logger.warning("API_KEYS is empty: the API is open to anyone who can reach it")

    protected = [Depends(require_api_key)]
    app.include_router(health.router)  # public: liveness / readiness probes
    app.include_router(unsubscribe.router)  # public: the signed token is the credential
    app.include_router(lists.router, prefix=settings.api_prefix, dependencies=protected)
    app.include_router(campaigns.router, prefix=settings.api_prefix, dependencies=protected)
    app.include_router(events.router, prefix=settings.api_prefix)  # key or stream token
    return app
