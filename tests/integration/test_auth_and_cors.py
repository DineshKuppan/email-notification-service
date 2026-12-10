"""API keys, SSE stream tokens and CORS, with authentication switched on."""

from __future__ import annotations

from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from pydantic import SecretStr

from email_service.config import Settings
from email_service.container import Container
from email_service.security import sign_token
from tests.fakes import FakeClock
from tests.helpers import API, drain

KEY_1, KEY_2 = "test-key-1", "test-key-2"
ORIGIN = "https://app.example.com"
AUTH = {"Authorization": f"Bearer {KEY_1}"}


@pytest.fixture
def settings(database_url: str) -> Settings:  # overrides conftest: auth + CORS on
    return Settings(
        _env_file=None,
        app_env="test",
        database_url=database_url,
        worker_enabled=False,
        send_rate_per_second=1_000_000,
        api_keys=[SecretStr(KEY_1), SecretStr(KEY_2)],
        secret_key=SecretStr("t" * 32),
        cors_allowed_origins=[ORIGIN],
    )


async def make_campaign(client: httpx.AsyncClient) -> dict[str, Any]:
    imported = await client.post(
        f"{API}/lists",
        files={"file": ("l.csv", b"email\na@example.com\n", "text/csv")},
        headers=AUTH,
    )
    assert imported.status_code == 201, imported.text
    resp = await client.post(
        f"{API}/campaigns", json={"list_id": imported.json()["id"], "body": "Hi"}, headers=AUTH
    )
    assert resp.status_code == 202, resp.text
    data: dict[str, Any] = resp.json()
    return data


# --- API keys ----------------------------------------------------------------------------------

PROTECTED = [
    ("POST", f"{API}/lists"),
    ("GET", f"{API}/lists/x"),
    ("GET", f"{API}/lists/x/recipients"),
    ("POST", f"{API}/campaigns"),
    ("POST", f"{API}/campaigns:send"),
    ("GET", f"{API}/campaigns/x"),
    ("GET", f"{API}/campaigns/x/deliveries"),
    ("POST", f"{API}/campaigns/x/cancel"),
    ("GET", f"{API}/campaigns/x/events"),
]


@pytest.mark.parametrize(("method", "path"), PROTECTED)
@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer wrong-key"},
        {"Authorization": f"Basic {KEY_1}"},
        {"Authorization": KEY_1},
        {"X-API-Key": KEY_1},
    ],
    ids=["none", "wrong-key", "basic-scheme", "no-scheme", "other-header"],
)
async def test_protected_routes_reject_missing_or_bad_keys(
    client: httpx.AsyncClient, method: str, path: str, headers: dict[str, str]
) -> None:
    resp = await client.request(method, path, headers=headers)
    assert resp.status_code == 401
    assert resp.headers["www-authenticate"] == "Bearer"


@pytest.mark.parametrize("key", [KEY_1, KEY_2], ids=["current", "rotated"])
async def test_any_configured_key_is_accepted(client: httpx.AsyncClient, key: str) -> None:
    resp = await client.get(f"{API}/campaigns/missing", headers={"Authorization": f"Bearer {key}"})
    assert resp.status_code == 404  # past authentication


async def test_full_flow_with_api_key(client: httpx.AsyncClient, container: Container) -> None:
    created = await make_campaign(client)
    await drain(container)
    resp = await client.get(f"{API}/campaigns/{created['id']}", headers=AUTH)
    assert resp.json()["status"] == "COMPLETED"


@pytest.mark.parametrize("path", ["/health", "/ready"])
async def test_probes_are_public(client: httpx.AsyncClient, path: str) -> None:
    assert (await client.get(path)).status_code == 200


async def test_openapi_documents_bearer_auth(client: httpx.AsyncClient) -> None:
    spec = (await client.get("/openapi.json")).json()
    schemes = spec["components"]["securitySchemes"]
    assert any(s.get("scheme") == "bearer" for s in schemes.values())


# --- SSE stream tokens ----------------------------------------------------------------------


def token_from(link: str) -> str:
    return parse_qs(urlparse(link).query)["token"][0]


async def test_events_link_carries_a_working_token(
    client: httpx.AsyncClient, container: Container
) -> None:
    created = await make_campaign(client)
    await drain(container)
    link = created["links"]["events"]
    assert "token=" in link
    resp = await client.get(link)  # no Authorization header, like a browser EventSource
    assert resp.status_code == 200
    assert "event: completed" in resp.text


async def test_events_accept_the_api_key_header(
    client: httpx.AsyncClient, container: Container
) -> None:
    created = await make_campaign(client)
    await drain(container)
    resp = await client.get(f"{API}/campaigns/{created['id']}/events", headers=AUTH)
    assert resp.status_code == 200


async def test_events_token_for_another_campaign_is_rejected(client: httpx.AsyncClient) -> None:
    first, second = await make_campaign(client), await make_campaign(client)
    token = token_from(first["links"]["events"])
    resp = await client.get(f"{API}/campaigns/{second['id']}/events", params={"token": token})
    assert resp.status_code == 401
    assert "another campaign" in resp.json()["detail"]


async def test_events_token_expires(
    client: httpx.AsyncClient, container: Container, clock: FakeClock
) -> None:
    created = await make_campaign(client)
    clock.advance(container.settings.events_token_ttl_seconds)
    resp = await client.get(created["links"]["events"])
    assert resp.status_code == 401
    assert "expired" in resp.json()["detail"]

    # A fresh GET of the campaign hands out a fresh, working link.
    fresh = (await client.get(f"{API}/campaigns/{created['id']}", headers=AUTH)).json()
    await drain(container)
    assert (await client.get(fresh["links"]["events"])).status_code == 200


@pytest.mark.parametrize("bad", ["not-a-token", "abc.def"])
async def test_events_garbage_token_is_rejected(client: httpx.AsyncClient, bad: str) -> None:
    created = await make_campaign(client)
    resp = await client.get(f"{API}/campaigns/{created['id']}/events", params={"token": bad})
    assert resp.status_code == 401


async def test_events_token_with_wrong_purpose_is_rejected(
    client: httpx.AsyncClient, container: Container
) -> None:
    created = await make_campaign(client)
    forged = sign_token(container.settings.signing_key, "unsubscribe", {"c": created["id"]})
    resp = await client.get(f"{API}/campaigns/{created['id']}/events", params={"token": forged})
    assert resp.status_code == 401


async def test_events_token_cannot_be_used_on_other_endpoints(client: httpx.AsyncClient) -> None:
    created = await make_campaign(client)
    token = token_from(created["links"]["events"])
    resp = await client.get(f"{API}/campaigns/{created['id']}", params={"token": token})
    assert resp.status_code == 401


# --- CORS ---------------------------------------------------------------------------------------


async def test_cors_preflight_from_allowed_origin(client: httpx.AsyncClient) -> None:
    resp = await client.options(
        f"{API}/campaigns",
        headers={
            "Origin": ORIGIN,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "authorization, content-type, idempotency-key",
        },
    )
    assert resp.status_code == 200
    assert resp.headers["access-control-allow-origin"] == ORIGIN
    allowed = resp.headers["access-control-allow-headers"].lower()
    for header in ("authorization", "content-type", "idempotency-key"):
        assert header in allowed
    assert "access-control-allow-credentials" not in resp.headers


async def test_cors_preflight_from_unknown_origin_is_refused(client: httpx.AsyncClient) -> None:
    resp = await client.options(
        f"{API}/campaigns",
        headers={"Origin": "https://evil.example.com", "Access-Control-Request-Method": "POST"},
    )
    assert resp.status_code == 400
    assert "access-control-allow-origin" not in resp.headers


async def test_cors_actual_request_exposes_location(client: httpx.AsyncClient) -> None:
    imported = await client.post(
        f"{API}/lists",
        files={"file": ("l.csv", b"a@example.com\n", "text/csv")},
        headers=AUTH | {"Origin": ORIGIN},
    )
    resp = await client.post(
        f"{API}/campaigns",
        json={"list_id": imported.json()["id"], "body": "x"},
        headers=AUTH | {"Origin": ORIGIN},
    )
    assert resp.status_code == 202
    assert resp.headers["access-control-allow-origin"] == ORIGIN
    assert "location" in resp.headers["access-control-expose-headers"].lower()


async def test_cors_headers_on_401_so_the_browser_can_read_it(client: httpx.AsyncClient) -> None:
    resp = await client.get(f"{API}/campaigns/x", headers={"Origin": ORIGIN})
    assert resp.status_code == 401
    assert resp.headers["access-control-allow-origin"] == ORIGIN
