from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

from email_service.config import Settings, get_settings
from email_service.container import Container
from email_service.main import create_app
from tests.fakes import FakeClock, FakeWebhook, MockSender


@pytest.fixture(autouse=True)
def _clear_settings_cache() -> Iterator[None]:
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    # _env_file=None: tests never pick up a developer's local .env
    return Settings(
        _env_file=None,
        app_env="test",
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'test.db'}",
        worker_enabled=False,
        # Effectively unlimited so the rate limiter never advances the fake clock by itself.
        send_rate_per_second=1_000_000,
    )


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def sender() -> MockSender:
    return MockSender()


@pytest.fixture
def webhook() -> FakeWebhook:
    return FakeWebhook()


@pytest.fixture
def app(settings: Settings, clock: FakeClock, sender: MockSender, webhook: FakeWebhook) -> FastAPI:
    return create_app(settings, clock=clock, sender=sender, webhook_transport=webhook.transport)


@pytest.fixture
def container(app: FastAPI) -> Container:
    c: Container = app.state.container
    return c


@pytest.fixture
async def client(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=app)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=transport, base_url="http://test") as c,
    ):
        yield c
