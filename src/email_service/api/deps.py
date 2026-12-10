from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from email_service.clock import Clock
from email_service.config import Settings
from email_service.container import Container
from email_service.notifications.webhook import CompletionNotifier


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
