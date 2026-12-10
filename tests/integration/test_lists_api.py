from __future__ import annotations

import httpx
import pytest
from sqlalchemy import func, select

from email_service.container import Container
from email_service.db.models import Recipient

LISTS = "/api/v1/lists"


def csv_file(text: str, name: str = "people.csv") -> dict[str, tuple[str, bytes, str]]:
    return {"file": (name, text.encode(), "text/csv")}


async def test_import_stores_recipients(client: httpx.AsyncClient, container: Container) -> None:
    resp = await client.post(
        LISTS,
        files=csv_file("email,name\na@example.com,Ada\nbad\nA@example.com,dup\nb@example.com,\n"),
        data={"name": "Newsletter"},
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["name"] == "Newsletter"
    assert body["source_filename"] == "people.csv"
    assert (body["total_rows"], body["valid_count"], body["invalid_count"]) == (4, 2, 1)
    assert body["duplicate_count"] == 1
    assert body["rejected_rows"] == [
        {"row": 3, "value": "bad", "reason": body["rejected_rows"][0]["reason"]}
    ]

    async with container.db.session() as s:
        count = await s.scalar(
            select(func.count()).select_from(Recipient).where(Recipient.list_id == body["id"])
        )
    assert count == 2


async def test_list_name_defaults_to_filename(client: httpx.AsyncClient) -> None:
    resp = await client.post(LISTS, files=csv_file("a@example.com\n", name="q3.csv"))
    assert resp.json()["name"] == "q3.csv"


async def test_get_list_and_paginate_recipients(client: httpx.AsyncClient) -> None:
    text = "email\n" + "\n".join(f"user{i}@example.com" for i in range(5))
    list_id = (await client.post(LISTS, files=csv_file(text))).json()["id"]

    meta = await client.get(f"{LISTS}/{list_id}")
    assert meta.status_code == 200
    assert meta.json()["valid_count"] == 5

    seen: list[str] = []
    cursor = None
    while True:
        params = {"limit": 2} | ({"cursor": cursor} if cursor is not None else {})
        page = (await client.get(f"{LISTS}/{list_id}/recipients", params=params)).json()
        seen += [r["email"] for r in page["items"]]
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert seen == [f"user{i}@example.com" for i in range(5)]


@pytest.mark.parametrize("path", ["/missing", "/missing/recipients"])
async def test_unknown_list_404(client: httpx.AsyncClient, path: str) -> None:
    assert (await client.get(LISTS + path)).status_code == 404


async def test_no_valid_rows_returns_422_with_rejections(client: httpx.AsyncClient) -> None:
    resp = await client.post(LISTS, files=csv_file("email\nnope\n"))
    assert resp.status_code == 422
    assert resp.json()["rejected_rows"][0]["value"] == "nope"


async def test_no_email_column_returns_422(client: httpx.AsyncClient) -> None:
    resp = await client.post(LISTS, files=csv_file("name\nAda\n"))
    assert resp.status_code == 422
    assert "email column" in resp.json()["detail"]


async def test_file_too_large_returns_413(client: httpx.AsyncClient, container: Container) -> None:
    container.settings.max_csv_bytes = 50
    resp = await client.post(LISTS, files=csv_file("email\n" + "a@example.com\n" * 10))
    assert resp.status_code == 413


async def test_too_many_recipients_returns_413(
    client: httpx.AsyncClient, container: Container
) -> None:
    container.settings.max_recipients_per_list = 2
    text = "email\na@example.com\nb@example.com\nc@example.com\n"
    resp = await client.post(LISTS, files=csv_file(text))
    assert resp.status_code == 413
    async with container.db.session() as s:
        assert await s.scalar(select(func.count()).select_from(Recipient)) == 0


async def test_missing_file_field_returns_422(client: httpx.AsyncClient) -> None:
    assert (await client.post(LISTS, data={"name": "x"})).status_code == 422
