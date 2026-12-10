from __future__ import annotations

import hmac
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Annotated

from fastapi import Depends, HTTPException, Query, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from email_service.clock import Clock
from email_service.config import Settings
from email_service.container import Container
from email_service.notifications.webhook import CompletionNotifier
from email_service.security import TokenError, sign_token, verify_token


def get_container(request: Request) -> Container:
    container: Container = request.app.state.container
    return container


ContainerDep = Annotated[Container, Depends(get_container)]


def get_app_settings(container: ContainerDep) -> Settings:
    return container.settings


def get_clock(container: ContainerDep) -> Clock:
    return container.clock


def get_notifier(container: ContainerDep) -> CompletionNotifier:
    return container.notifier


async def get_session(container: ContainerDep) -> AsyncIterator[AsyncSession]:
    async with container.db.session() as session:
        yield session


SettingsDep = Annotated[Settings, Depends(get_app_settings)]
ClockDep = Annotated[Clock, Depends(get_clock)]
SessionDep = Annotated[AsyncSession, Depends(get_session)]
NotifierDep = Annotated[CompletionNotifier, Depends(get_notifier)]


# --- Authentication -----------------------------------------------------------------------------

EVENTS_TOKEN_PURPOSE = "events"

_bearer = HTTPBearer(
    auto_error=False,
    description="An API key from API_KEYS, sent as `Authorization: Bearer <key>`.",
)
BearerDep = Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)]


def _unauthorized(detail: str = "Missing or invalid API key.") -> HTTPException:
    return HTTPException(
        status.HTTP_401_UNAUTHORIZED, detail, headers={"WWW-Authenticate": "Bearer"}
    )


def _valid_api_key(settings: Settings, credentials: HTTPAuthorizationCredentials | None) -> bool:
    if credentials is None or credentials.scheme.lower() != "bearer":
        return False
    presented = credentials.credentials.encode()
    # Check every key (no early exit) with constant-time comparison.
    matches = [
        hmac.compare_digest(presented, k.get_secret_value().encode()) for k in settings.api_keys
    ]
    return any(matches)


def require_api_key(settings: SettingsDep, credentials: BearerDep) -> None:
    """Guard for /api/v1 routes. A no-op when API_KEYS is empty (local development)."""
    if settings.auth_enabled and not _valid_api_key(settings, credentials):
        raise _unauthorized()


def events_token(settings: Settings, clock: Clock, campaign_id: str) -> str:
    """A short-lived token that lets an EventSource open one campaign's stream."""
    expires_at = clock.now() + timedelta(seconds=settings.events_token_ttl_seconds)
    return sign_token(
        settings.signing_key, EVENTS_TOKEN_PURPOSE, {"c": campaign_id}, expires_at=expires_at
    )


def require_events_access(
    campaign_id: str,
    settings: SettingsDep,
    clock: ClockDep,
    credentials: BearerDep,
    token: Annotated[
        str | None,
        Query(description="Stream token from the campaign's `links.events` (for EventSource)."),
    ] = None,
) -> None:
    """SSE guard: either a normal API key header, or a stream token for this campaign."""
    if not settings.auth_enabled or _valid_api_key(settings, credentials):
        return
    if token is None:
        raise _unauthorized()
    try:
        data = verify_token(settings.signing_key, EVENTS_TOKEN_PURPOSE, token, now=clock.now())
    except TokenError as exc:
        raise _unauthorized(f"Invalid stream token: {exc}.") from exc
    if data.get("c") != campaign_id:
        raise _unauthorized("Stream token is for another campaign.")
