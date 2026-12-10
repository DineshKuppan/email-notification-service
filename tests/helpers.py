from __future__ import annotations

from typing import Any

import httpx

from email_service.container import Container

API = "/api/v1"


async def import_list(client: httpx.AsyncClient, emails: list[str], name: str = "test") -> str:
    text = "email\n" + "\n".join(emails) + "\n"
    resp = await client.post(
        f"{API}/lists", files={"file": ("list.csv", text.encode(), "text/csv")}, data={"name": name}
    )
    assert resp.status_code == 201, resp.text
    list_id: str = resp.json()["id"]
    return list_id


async def create_campaign(
    client: httpx.AsyncClient,
    list_id: str,
    body: str = "Hello there",
    headers: dict[str, str] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    resp = await client.post(
        f"{API}/campaigns", json={"list_id": list_id, "body": body, **extra}, headers=headers
    )
    assert resp.status_code in (200, 202), resp.text
    data: dict[str, Any] = resp.json()
    return data


async def get_campaign(client: httpx.AsyncClient, campaign_id: str) -> dict[str, Any]:
    resp = await client.get(f"{API}/campaigns/{campaign_id}")
    assert resp.status_code == 200, resp.text
    data: dict[str, Any] = resp.json()
    return data


async def drain(container: Container, max_batches: int = 100) -> int:
    """Run the dispatcher until no delivery is due right now. Returns deliveries processed."""
    total = 0
    for _ in range(max_batches):
        n = await container.dispatcher.run_once()
        if n == 0:
            return total
        total += n
    raise AssertionError("dispatcher did not drain")


FOOTER_MARKER = "\n\n--\nTo stop receiving these emails"


def campaign_text(body: str) -> str:
    """The campaign's own text, without the unsubscribe footer added to every message."""
    return body.split(FOOTER_MARKER, 1)[0]
