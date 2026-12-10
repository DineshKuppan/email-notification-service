from __future__ import annotations

import httpx
from fastapi import FastAPI

from email_service.config import Settings, get_settings


async def test_health_ok(client: httpx.AsyncClient) -> None:
    resp = await client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


def test_app_uses_injected_settings(app: FastAPI, settings: Settings) -> None:
    assert app.state.settings is settings
    assert app.dependency_overrides[get_settings]() is settings
