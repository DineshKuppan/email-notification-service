from __future__ import annotations

import asyncio

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import func, select

from email_service.config import Settings
from email_service.container import Container
from email_service.db.models import Delivery, RecipientList
from email_service.main import create_app
from email_service.providers.base import PermanentProviderError
from tests.fakes import FakeClock, MockSender
from tests.helpers import API, create_campaign, drain, get_campaign, import_list

EMAILS = ["a@example.com", "b@example.com", "c@example.com"]


async def test_campaign_sends_to_every_recipient_once(
    client: httpx.AsyncClient, container: Container, sender: MockSender
) -> None:
    list_id = await import_list(client, EMAILS)
    created = await create_campaign(client, list_id, body="Hi all", subject="News")
    assert created["status"] == "QUEUED"
    assert created["total"] == 3
    assert created["counts"]["pending"] == 3
    assert created["percent_complete"] == 0.0

    assert await drain(container) == 3

    assert sorted(sender.sent_to) == EMAILS
    assert {(e.subject, e.body, e.sender) for e in sender.sent} == {
        ("News", "Hi all", "no-reply@example.com")
    }
    done = await get_campaign(client, created["id"])
    assert done["status"] == "COMPLETED"
    assert done["counts"]["delivered"] == 3
    assert done["processed"] == 3
    assert done["percent_complete"] == 100.0
    assert done["started_at"] is not None
    assert done["completed_at"] is not None


async def test_create_returns_202_with_location(client: httpx.AsyncClient) -> None:
    list_id = await import_list(client, EMAILS)
    resp = await client.post(f"{API}/campaigns", json={"list_id": list_id, "body": "x"})
    assert resp.status_code == 202
    cid = resp.json()["id"]
    assert resp.headers["location"] == f"{API}/campaigns/{cid}"
    assert resp.json()["links"]["events"] == f"{API}/campaigns/{cid}/events"


async def test_default_subject_applied(
    client: httpx.AsyncClient, container: Container, sender: MockSender
) -> None:
    list_id = await import_list(client, ["a@example.com"])
    created = await create_campaign(client, list_id, subject="   ")
    assert created["subject"] == "Notification"
    await drain(container)
    assert sender.sent[0].subject == "Notification"


async def test_idempotency_key_returns_same_campaign(
    client: httpx.AsyncClient, container: Container
) -> None:
    list_id = await import_list(client, EMAILS)
    headers = {"Idempotency-Key": "abc-123"}
    first = await client.post(
        f"{API}/campaigns", json={"list_id": list_id, "body": "x"}, headers=headers
    )
    second = await client.post(
        f"{API}/campaigns", json={"list_id": list_id, "body": "x"}, headers=headers
    )
    assert (first.status_code, second.status_code) == (202, 200)
    assert first.json()["id"] == second.json()["id"]
    async with container.db.session() as s:
        assert await s.scalar(select(func.count()).select_from(Delivery)) == 3


async def test_unknown_list_is_404(client: httpx.AsyncClient) -> None:
    resp = await client.post(f"{API}/campaigns", json={"list_id": "nope", "body": "x"})
    assert resp.status_code == 404


async def test_unknown_campaign_is_404(client: httpx.AsyncClient) -> None:
    assert (await client.get(f"{API}/campaigns/nope")).status_code == 404


@pytest.mark.parametrize(
    "payload",
    [
        {"body": ""},
        {"body": "   \n "},
        {"body": "x", "subject": "Hi\r\nBcc: evil@example.com"},
        {"body": "x", "subject": "s" * 256},
        {"body": "x", "callback_url": "not a url"},
    ],
)
async def test_invalid_payload_is_422(client: httpx.AsyncClient, payload: dict[str, str]) -> None:
    list_id = await import_list(client, EMAILS)
    resp = await client.post(f"{API}/campaigns", json={"list_id": list_id, **payload})
    assert resp.status_code == 422


async def test_body_longer_than_limit_is_422(
    client: httpx.AsyncClient, container: Container
) -> None:
    container.settings.max_body_chars = 10
    list_id = await import_list(client, EMAILS)
    resp = await client.post(f"{API}/campaigns", json={"list_id": list_id, "body": "x" * 11})
    assert resp.status_code == 422
    assert "at most 10" in resp.text


async def test_permanent_failure_marks_campaign_completed_with_failures(
    client: httpx.AsyncClient, container: Container, sender: MockSender
) -> None:
    sender.script("b@example.com", PermanentProviderError("550 no such user", suppress=True))
    list_id = await import_list(client, EMAILS)
    created = await create_campaign(client, list_id)
    await drain(container)

    done = await get_campaign(client, created["id"])
    assert done["status"] == "COMPLETED_WITH_FAILURES"
    assert done["counts"]["delivered"] == 2
    assert done["counts"]["failed"] == 1
    assert done["percent_complete"] == 100.0


async def test_unexpected_sender_exception_is_retried_not_fatal(
    client: httpx.AsyncClient, container: Container, sender: MockSender, clock: FakeClock
) -> None:
    container.settings.retry_jitter_ratio = 0
    sender.script("a@example.com", RuntimeError("boom"))
    list_id = await import_list(client, EMAILS)
    created = await create_campaign(client, list_id)
    await drain(container)
    mid = await get_campaign(client, created["id"])
    assert (mid["counts"]["delivered"], mid["counts"]["retrying"]) == (2, 1)

    clock.advance(container.settings.retry_base_delay_seconds)
    await drain(container)
    done = await get_campaign(client, created["id"])
    assert done["status"] == "COMPLETED"
    assert sender.attempts["a@example.com"] == 2


async def test_batches_respect_batch_size(
    client: httpx.AsyncClient, container: Container, sender: MockSender
) -> None:
    container.settings.worker_batch_size = 2
    list_id = await import_list(client, [f"u{i}@example.com" for i in range(5)])
    created = await create_campaign(client, list_id)

    assert await container.dispatcher.run_once() == 2
    mid = await get_campaign(client, created["id"])
    assert mid["status"] == "PROCESSING"
    assert (mid["counts"]["delivered"], mid["counts"]["pending"]) == (2, 3)
    assert mid["percent_complete"] == 40.0

    await drain(container)
    assert len(sender.sent) == 5


# --- One-shot import + send -----------------------------------------------------------------


async def test_one_shot_import_and_send(
    client: httpx.AsyncClient, container: Container, sender: MockSender
) -> None:
    resp = await client.post(
        f"{API}/campaigns:send",
        files={"file": ("l.csv", b"email\na@example.com\nbad\nb@example.com\n", "text/csv")},
        data={"body": "Hello", "subject": "Hi"},
    )
    assert resp.status_code == 202, resp.text
    assert resp.json()["total"] == 2
    await drain(container)
    assert sorted(sender.sent_to) == ["a@example.com", "b@example.com"]


async def test_one_shot_idempotency_does_not_reimport(
    client: httpx.AsyncClient, container: Container
) -> None:
    async def post() -> httpx.Response:
        return await client.post(
            f"{API}/campaigns:send",
            files={"file": ("l.csv", b"a@example.com\n", "text/csv")},
            data={"body": "Hello"},
            headers={"Idempotency-Key": "k1"},
        )

    first, second = await post(), await post()
    assert (first.status_code, second.status_code) == (202, 200)
    assert first.json()["id"] == second.json()["id"]
    async with container.db.session() as s:
        assert await s.scalar(select(func.count()).select_from(RecipientList)) == 1


async def test_one_shot_validates_before_import(
    client: httpx.AsyncClient, container: Container
) -> None:
    resp = await client.post(
        f"{API}/campaigns:send",
        files={"file": ("l.csv", b"a@example.com\n", "text/csv")},
        data={"body": "   "},
    )
    assert resp.status_code == 422


async def test_one_shot_bad_csv_returns_import_error(client: httpx.AsyncClient) -> None:
    resp = await client.post(
        f"{API}/campaigns:send",
        files={"file": ("l.csv", b"email\nnope\n", "text/csv")},
        data={"body": "Hello"},
    )
    assert resp.status_code == 422
    assert resp.json()["rejected_rows"][0]["value"] == "nope"


# --- Background worker via lifespan ----------------------------------------------------------


async def test_background_worker_completes_campaign(settings: Settings, clock: FakeClock) -> None:
    settings.worker_enabled = True
    settings.worker_poll_interval_seconds = 0.01
    sender = MockSender()
    app: FastAPI = create_app(settings, clock=clock, sender=sender)
    transport = httpx.ASGITransport(app=app)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=transport, base_url="http://test") as client,
    ):
        assert app.state.container.worker.running
        list_id = await import_list(client, EMAILS)
        created = await create_campaign(client, list_id)
        for _ in range(200):
            if (await get_campaign(client, created["id"]))["status"] == "COMPLETED":
                break
            await asyncio.sleep(0.01)
        else:
            pytest.fail("campaign did not complete")
    assert not app.state.container.worker.running
    assert sender.closed
    assert sorted(sender.sent_to) == EMAILS
