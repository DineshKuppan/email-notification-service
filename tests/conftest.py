from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from email_service.config import Settings, get_settings
from email_service.container import Container
from email_service.main import create_app
from tests.fakes import FakeClock, FakeWebhook, MockSender


@pytest.fixture(autouse=True)
def _clear_settings_cache() -> Iterator[None]:
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


# Set TEST_DATABASE_URL=postgresql+asyncpg://... to run the whole suite against Postgres.
# The database's public schema is dropped and recreated before every test.
TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")


def _reset_postgres(url: str) -> None:
    async def reset() -> None:
        engine = create_async_engine(url, poolclass=NullPool)
        async with engine.begin() as conn:
            await conn.execute(text("DROP SCHEMA public CASCADE"))
            await conn.execute(text("CREATE SCHEMA public"))
        await engine.dispose()

    asyncio.run(reset())


@pytest.fixture
def database_url(tmp_path: Path) -> str:
    """A fresh, empty database for this test (SQLite file, or a reset Postgres schema)."""
    if TEST_DATABASE_URL:
        _reset_postgres(TEST_DATABASE_URL)
        return TEST_DATABASE_URL
    return f"sqlite+aiosqlite:///{tmp_path / 'test.db'}"


@pytest.fixture
def settings(database_url: str) -> Settings:
    # _env_file=None: tests never pick up a developer's local .env
    return Settings(
        _env_file=None,
        app_env="test",
        database_url=database_url,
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
