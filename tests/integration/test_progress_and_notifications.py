from __future__ import annotations

import asyncio
import hashlib
import hmac
import itertools
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from email_service.container import Container
from email_service.providers.base import PermanentProviderError, TransientProviderError
from tests.fakes import FakeClock, FakeWebhook, MockSender
from tests.helpers import API, create_campaign, drain, get_campaign, import_list

EMAILS = ["a@example.com", "b@example.com", "c@example.com"]
HOOK = "https://client.example.com/hooks/email"


def parse_sse(text: str) -> list[tuple[str, dict[str, Any] | None]]:
    import json

    events: list[tuple[str, dict[str, Any] | None]] = []
    for block in text.strip().split("\n\n"):
        fields = dict(
            line.split(": ", 1) for line in block.splitlines() if not line.startswith(":")
        )
        if "event" in fields:
            events.append((fields["event"], json.loads(fields["data"])))
    return events


# --- Delivery listing ------------------------------------------------------------------------


async def test_deliveries_listing_with_filter_and_paging(
    client: httpx.AsyncClient, container: Container, sender: MockSender
) -> None:
    sender.script("b@example.com", PermanentProviderError("550 nope", suppress=True))
    cid = (await create_campaign(client, await import_list(client, EMAILS)))["id"]
    await drain(container)

    failed = (await client.get(f"{API}/campaigns/{cid}/deliveries?status=FAILED")).json()
    assert [d["email"] for d in failed["items"]] == ["b@example.com"]
    assert failed["items"][0]["attempts"] == 1
    assert "550 nope" in failed["items"][0]["last_error"]

    page1 = (await client.get(f"{API}/campaigns/{cid}/deliveries?limit=2")).json()
    page2 = (
        await client.get(f"{API}/campaigns/{cid}/deliveries?limit=2&cursor={page1['next_cursor']}")
    ).json()
    assert [d["email"] for d in page1["items"] + page2["items"]] == EMAILS
    assert page2["next_cursor"] is None


async def test_deliveries_unknown_campaign_and_bad_status(client: httpx.AsyncClient) -> None:
    assert (await client.get(f"{API}/campaigns/nope/deliveries")).status_code == 404
    cid = (await create_campaign(client, await import_list(client, EMAILS)))["id"]
    assert (await client.get(f"{API}/campaigns/{cid}/deliveries?status=BOGUS")).status_code == 422


# --- SSE ----------------------------------------------------------------------------------------


async def test_sse_for_finished_campaign_sends_progress_then_completed(
    client: httpx.AsyncClient, container: Container
) -> None:
    cid = (await create_campaign(client, await import_list(client, EMAILS)))["id"]
    await drain(container)

    resp = await client.get(f"{API}/campaigns/{cid}/events")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    assert resp.headers["cache-control"] == "no-cache"
    assert resp.text.startswith("retry: ")
    events = parse_sse(resp.text)
    assert [name for name, _ in events] == ["progress", "completed"]
    assert events[-1][1] is not None and events[-1][1]["status"] == "COMPLETED"


async def test_sse_streams_progress_while_worker_runs(
    client: httpx.AsyncClient, container: Container
) -> None:
    container.settings.sse_interval_seconds = 0.005
    container.settings.worker_batch_size = 1
    cid = (await create_campaign(client, await import_list(client, EMAILS)))["id"]

    async def run_worker() -> None:
        for _ in range(len(EMAILS)):
            await asyncio.sleep(0.02)
            await container.dispatcher.run_once()

    worker = asyncio.create_task(run_worker())
    resp = await asyncio.wait_for(client.get(f"{API}/campaigns/{cid}/events"), timeout=5)
    await worker

    events = parse_sse(resp.text)
    names = [name for name, _ in events]
    assert names[-1] == "completed"
    assert names.count("completed") == 1
    progress = [data for name, data in events if name == "progress" and data]
    delivered = [p["counts"]["delivered"] for p in progress]
    assert delivered == sorted(delivered)  # monotonic
    assert delivered[0] == 0 and delivered[-1] == 3
    assert len(progress) > 2  # intermediate updates were streamed, not just start and end
    # an event is only emitted when the snapshot changed
    assert all(a != b for a, b in itertools.pairwise(progress))


async def test_sse_unknown_campaign_404(client: httpx.AsyncClient) -> None:
    assert (await client.get(f"{API}/campaigns/nope/events")).status_code == 404


# --- Completion webhook -----------------------------------------------------------------------


async def test_webhook_called_once_on_completion(
    client: httpx.AsyncClient, container: Container, webhook: FakeWebhook
) -> None:
    cid = (await create_campaign(client, await import_list(client, EMAILS), callback_url=HOOK))[
        "id"
    ]
    await drain(container)
    await container.notifier.wait_idle()

    assert len(webhook.requests) == 1
    req = webhook.requests[0]
    assert str(req.url) == HOOK
    assert req.headers["x-campaign-id"] == cid
    assert req.headers["x-event"] == "campaign.finished"
    assert "x-signature-sha256" not in req.headers
    body = webhook.json()
    assert body["event"] == "campaign.finished"
    assert body["campaign"]["id"] == cid
    assert body["campaign"]["status"] == "COMPLETED"
    assert body["campaign"]["counts"]["delivered"] == 3

    progress = await get_campaign(client, cid)
    assert progress["webhook_status"] == "SENT"

    # Re-triggering finalisation/notification does not send again.
    await container.notifier.notify(cid)
    assert len(webhook.requests) == 1


async def test_no_webhook_without_callback_url(
    client: httpx.AsyncClient, container: Container, webhook: FakeWebhook
) -> None:
    cid = (await create_campaign(client, await import_list(client, EMAILS)))["id"]
    await drain(container)
    await container.notifier.wait_idle()
    assert webhook.requests == []
    assert (await get_campaign(client, cid))["webhook_status"] is None


async def test_no_webhook_until_campaign_finished(
    client: httpx.AsyncClient,
    container: Container,
    webhook: FakeWebhook,
    sender: MockSender,
) -> None:
    sender.script("a@example.com", TransientProviderError("busy"))
    cid = (await create_campaign(client, await import_list(client, EMAILS), callback_url=HOOK))[
        "id"
    ]
    await drain(container)
    await container.notifier.notify(cid)  # explicit call: still not final
    await container.notifier.wait_idle()
    assert webhook.requests == []
    assert (await get_campaign(client, cid))["status"] == "PROCESSING"


async def test_webhook_retries_then_succeeds(
    client: httpx.AsyncClient, container: Container, clock: FakeClock
) -> None:
    hook = FakeWebhook(503, httpx.ConnectError("refused"), 200)
    container.notifier.http = httpx.AsyncClient(transport=hook.transport)
    cid = (await create_campaign(client, await import_list(client, EMAILS), callback_url=HOOK))[
        "id"
    ]
    await drain(container)
    await container.notifier.wait_idle()

    assert len(hook.requests) == 3
    assert len(clock.sleeps) == 2 and clock.sleeps[1] > clock.sleeps[0] * 1.2
    assert (await get_campaign(client, cid))["webhook_status"] == "SENT"


async def test_webhook_failure_does_not_change_campaign_result(
    client: httpx.AsyncClient, container: Container
) -> None:
    container.settings.webhook_max_attempts = 3
    hook = FakeWebhook(500, 500, 500, 500)
    container.notifier.http = httpx.AsyncClient(transport=hook.transport)
    cid = (await create_campaign(client, await import_list(client, EMAILS), callback_url=HOOK))[
        "id"
    ]
    await drain(container)
    await container.notifier.wait_idle()

    assert len(hook.requests) == 3
    progress = await get_campaign(client, cid)
    assert progress["status"] == "COMPLETED"
    assert progress["webhook_status"] == "FAILED"


@pytest.mark.parametrize("code", [400, 404, 410])
async def test_webhook_client_errors_are_not_retried(
    client: httpx.AsyncClient, container: Container, code: int
) -> None:
    hook = FakeWebhook(code)
    container.notifier.http = httpx.AsyncClient(transport=hook.transport)
    cid = (await create_campaign(client, await import_list(client, EMAILS), callback_url=HOOK))[
        "id"
    ]
    await drain(container)
    await container.notifier.wait_idle()
    assert len(hook.requests) == 1
    assert (await get_campaign(client, cid))["webhook_status"] == "FAILED"


async def test_webhook_signature(
    client: httpx.AsyncClient, container: Container, webhook: FakeWebhook
) -> None:
    container.settings.webhook_secret = SecretStr("s3cret")
    await create_campaign(client, await import_list(client, EMAILS), callback_url=HOOK)
    await drain(container)
    await container.notifier.wait_idle()
    req = webhook.requests[0]
    expected = hmac.new(b"s3cret", req.content, hashlib.sha256).hexdigest()
    assert req.headers["x-signature-sha256"] == expected


# --- Cancellation ------------------------------------------------------------------------------


async def test_cancel_stops_remaining_deliveries_and_notifies(
    client: httpx.AsyncClient,
    container: Container,
    sender: MockSender,
    webhook: FakeWebhook,
) -> None:
    container.settings.worker_batch_size = 1
    cid = (await create_campaign(client, await import_list(client, EMAILS), callback_url=HOOK))[
        "id"
    ]
    await container.dispatcher.run_once()

    resp = await client.post(f"{API}/campaigns/{cid}/cancel")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "CANCELLED"
    assert (body["counts"]["delivered"], body["counts"]["cancelled"]) == (1, 2)
    assert body["percent_complete"] == 100.0

    assert await drain(container) == 0
    assert len(sender.sent) == 1
    await container.notifier.wait_idle()
    assert webhook.json()["campaign"]["status"] == "CANCELLED"

    sse = parse_sse((await client.get(f"{API}/campaigns/{cid}/events")).text)
    assert sse[-1][0] == "completed"


async def test_cancel_finished_campaign_is_409(
    client: httpx.AsyncClient, container: Container
) -> None:
    cid = (await create_campaign(client, await import_list(client, EMAILS)))["id"]
    await drain(container)
    assert (await client.post(f"{API}/campaigns/{cid}/cancel")).status_code == 409
    assert (await client.post(f"{API}/campaigns/nope/cancel")).status_code == 404
