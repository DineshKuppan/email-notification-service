"""Delivery-failure flows driven through POST /api/v1/campaigns with the simulated provider.

Each recipient's address picks its outcome (see providers/simulated.py), so these tests exercise
the same code path a real client and a misbehaving provider would.
"""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from email_service.container import Container
from email_service.db.models import AttemptOutcome, Delivery, DeliveryAttempt, Suppression
from email_service.providers.simulated import SimulatedSender
from email_service.worker.circuit_breaker import CircuitBreaker, CircuitState
from tests.fakes import FakeClock, FakeWebhook
from tests.helpers import API, create_campaign, drain, get_campaign, import_list

HOOK = "https://client.example.com/hooks/email"


@pytest.fixture
def sender(clock: FakeClock) -> SimulatedSender:  # overrides the MockSender fixture
    return SimulatedSender(clock=clock, slow_seconds=1.0)


@pytest.fixture(autouse=True)
def _tune(container: Container, clock: FakeClock) -> None:
    s = container.settings
    s.retry_jitter_ratio = 0
    s.retry_base_delay_seconds = 2
    s.retry_max_delay_seconds = 60
    s.retry_max_attempts = 5
    # High threshold: these flows look at per-recipient outcomes, not the breaker.
    container.dispatcher.breaker = CircuitBreaker(
        failure_threshold=1000, reset_timeout=30, clock=clock
    )


async def settle(container: Container, clock: FakeClock, rounds: int = 10) -> None:
    """Run the worker, letting backoff delays elapse, until every retry has played out."""
    for _ in range(rounds):
        await drain(container)
        clock.advance(container.settings.retry_max_delay_seconds)
    await container.notifier.wait_idle()


async def outcomes(container: Container, campaign_id: str) -> dict[str, tuple[str, int]]:
    async with container.db.session() as s:
        rows = await s.scalars(select(Delivery).where(Delivery.campaign_id == campaign_id))
        return {d.email: (d.status.value, d.attempts) for d in rows}


async def deliveries(client: httpx.AsyncClient, cid: str, status: str) -> list[dict[str, Any]]:
    resp = await client.get(f"{API}/campaigns/{cid}/deliveries", params={"status": status})
    assert resp.status_code == 200
    items: list[dict[str, Any]] = resp.json()["items"]
    return items


# --- Every failure mode in one campaign ---------------------------------------------------------


async def test_mixed_failures_in_one_campaign(
    client: httpx.AsyncClient, container: Container, clock: FakeClock, webhook: FakeWebhook
) -> None:
    emails = [
        "ok@example.com",
        "a+bounce@example.com",
        "b+reject@example.com",
        "c+flaky2@example.com",
        "d+down@example.com",
        "e+crash@example.com",
    ]
    created = await create_campaign(
        client, await import_list(client, emails), body="Hi", callback_url=HOOK
    )
    assert created["status"] == "QUEUED"
    cid = created["id"]

    await settle(container, clock)

    assert await outcomes(container, cid) == {
        "ok@example.com": ("DELIVERED", 1),
        "a+bounce@example.com": ("FAILED", 1),  # permanent: no retry
        "b+reject@example.com": ("FAILED", 1),  # permanent: no retry
        "c+flaky2@example.com": ("DELIVERED", 3),  # two transient failures, then success
        "d+down@example.com": ("FAILED", 5),  # retries exhausted
        "e+crash@example.com": ("FAILED", 5),  # unexpected error treated as transient
    }

    progress = await get_campaign(client, cid)
    assert progress["status"] == "COMPLETED_WITH_FAILURES"
    assert progress["counts"]["delivered"] == 2
    assert progress["counts"]["failed"] == 4
    assert progress["percent_complete"] == 100.0

    errors = {d["email"]: d["last_error"] for d in await deliveries(client, cid, "FAILED")}
    assert "550 5.1.1" in errors["a+bounce@example.com"]
    assert "554 5.7.1" in errors["b+reject@example.com"]
    assert "gave up after 5 attempts" in errors["d+down@example.com"]
    assert "SimulatedCrash" in errors["e+crash@example.com"]

    async with container.db.session() as s:
        suppressed = set(await s.scalars(select(Suppression.email)))
        flaky_attempts = list(
            await s.scalars(
                select(DeliveryAttempt.outcome)
                .join(Delivery, Delivery.id == DeliveryAttempt.delivery_id)
                .where(Delivery.email == "c+flaky2@example.com")
                .order_by(DeliveryAttempt.attempt_no)
            )
        )
    assert suppressed == {"a+bounce@example.com"}  # only the bounce, not the reject
    assert flaky_attempts == [
        AttemptOutcome.TRANSIENT_ERROR,
        AttemptOutcome.TRANSIENT_ERROR,
        AttemptOutcome.DELIVERED,
    ]

    assert len(webhook.requests) == 1
    payload = webhook.json()["campaign"]
    assert payload["status"] == "COMPLETED_WITH_FAILURES"
    assert payload["counts"]["failed"] == 4


async def test_backoff_spacing_between_retries(
    client: httpx.AsyncClient, container: Container, clock: FakeClock
) -> None:
    cid = (await create_campaign(client, await import_list(client, ["d+down@example.com"])))["id"]
    start = clock.now()
    seen: list[float] = []
    for _ in range(5):
        await drain(container)
        async with container.db.session() as s:
            d = await s.scalar(select(Delivery).where(Delivery.campaign_id == cid))
        assert d is not None
        if d.status.value == "FAILED":
            break
        seen.append((d.next_attempt_at - start).total_seconds())
        clock.advance((d.next_attempt_at - clock.now()).total_seconds())
    # attempt n waits 2 * 2**(n-1) seconds after it failed: 2, 4, 8, 16
    assert [b - a for a, b in zip([0.0, *seen], seen, strict=False)] == [2, 4, 8, 16]


# --- Every recipient fails --------------------------------------------------------------------


async def test_all_recipients_bounce_then_next_campaign_is_fully_suppressed(
    client: httpx.AsyncClient, container: Container, clock: FakeClock, sender: SimulatedSender
) -> None:
    list_id = await import_list(client, [f"u{i}+bounce@example.com" for i in range(3)])

    first = (await create_campaign(client, list_id))["id"]
    await settle(container, clock)
    p1 = await get_campaign(client, first)
    assert p1["status"] == "COMPLETED_WITH_FAILURES"
    assert (p1["counts"]["delivered"], p1["counts"]["failed"]) == (0, 3)

    second = (await create_campaign(client, list_id))["id"]
    await settle(container, clock)
    p2 = await get_campaign(client, second)
    # Nothing failed this time: every address was skipped, so the campaign is COMPLETED.
    assert p2["status"] == "COMPLETED"
    assert p2["counts"]["suppressed"] == 3
    assert sum(sender.attempts.values()) == 3  # the bounced addresses were never retried

    events = (await client.get(f"{API}/campaigns/{second}/events")).text
    assert "event: completed" in events


async def test_reject_does_not_suppress_future_campaigns(
    client: httpx.AsyncClient, container: Container, clock: FakeClock
) -> None:
    list_id = await import_list(client, ["b+reject@example.com"])
    await create_campaign(client, list_id)
    await settle(container, clock)
    second = (await create_campaign(client, list_id))["id"]
    await settle(container, clock)
    assert await outcomes(container, second) == {"b+reject@example.com": ("FAILED", 1)}


# --- Retry budget edge cases -------------------------------------------------------------------


async def test_retry_budget_of_one_fails_on_first_transient_error(
    client: httpx.AsyncClient, container: Container, clock: FakeClock
) -> None:
    container.settings.retry_max_attempts = 1
    cid = (await create_campaign(client, await import_list(client, ["c+flaky@example.com"])))["id"]
    await settle(container, clock)
    assert await outcomes(container, cid) == {"c+flaky@example.com": ("FAILED", 1)}


async def test_flaky_recovers_on_last_allowed_attempt(
    client: httpx.AsyncClient, container: Container, clock: FakeClock
) -> None:
    container.settings.retry_max_attempts = 3
    emails = ["c+flaky2@example.com", "f+flaky3@example.com"]
    cid = (await create_campaign(client, await import_list(client, emails)))["id"]
    await settle(container, clock)
    assert await outcomes(container, cid) == {
        "c+flaky2@example.com": ("DELIVERED", 3),  # succeeds on attempt 3 of 3
        "f+flaky3@example.com": ("FAILED", 3),  # would need a 4th attempt
    }


# --- Provider outage --------------------------------------------------------------------------


async def test_outage_opens_circuit_while_api_keeps_accepting_campaigns(
    client: httpx.AsyncClient, container: Container, clock: FakeClock
) -> None:
    container.dispatcher.breaker = CircuitBreaker(
        failure_threshold=3, reset_timeout=30, clock=clock
    )
    container.dispatcher._semaphore = asyncio.Semaphore(1)
    cid = (
        await create_campaign(
            client, await import_list(client, [f"u{i}+down@example.com" for i in range(5)])
        )
    )["id"]

    await container.dispatcher.run_once()
    assert container.dispatcher.breaker.state is CircuitState.OPEN
    rows = sorted((await outcomes(container, cid)).values())
    assert rows == [("PENDING", 0)] * 2 + [("RETRYING", 1)] * 3  # untried rows kept their budget

    ready = (await client.get("/ready")).json()
    assert (ready["status"], ready["checks"]["email_provider"]) == ("degraded", "open")

    # The API does not depend on the provider: new campaigns are still accepted and queued.
    resp = await client.post(
        f"{API}/campaigns",
        json={"list_id": await import_list(client, ["ok@example.com"]), "body": "x"},
    )
    assert resp.status_code == 202
    assert await container.dispatcher.run_once() == 0  # nothing is claimed while open


# --- Crash, slow, cancel, idempotency ----------------------------------------------------------


async def test_crash_is_retried_then_failed_with_error_recorded(
    client: httpx.AsyncClient, container: Container, clock: FakeClock
) -> None:
    container.settings.retry_max_attempts = 2
    cid = (await create_campaign(client, await import_list(client, ["e+crash@example.com"])))["id"]
    await settle(container, clock)
    (failed,) = await deliveries(client, cid, "FAILED")
    assert failed["attempts"] == 2
    assert "SimulatedCrash" in failed["last_error"]
    assert "gave up after 2 attempts" in failed["last_error"]


async def test_slow_delivery_is_recorded_with_its_duration(
    client: httpx.AsyncClient, container: Container, clock: FakeClock
) -> None:
    cid = (await create_campaign(client, await import_list(client, ["s+slow@example.com"])))["id"]
    await drain(container)
    assert await outcomes(container, cid) == {"s+slow@example.com": ("DELIVERED", 1)}
    async with container.db.session() as s:
        (attempt,) = (await s.scalars(select(DeliveryAttempt))).all()
    assert attempt.duration_ms == 1000


async def test_cancel_while_deliveries_are_waiting_to_retry(
    client: httpx.AsyncClient,
    container: Container,
    clock: FakeClock,
    sender: SimulatedSender,
    webhook: FakeWebhook,
) -> None:
    emails = ["ok@example.com", "c+flaky3@example.com"]
    cid = (await create_campaign(client, await import_list(client, emails), callback_url=HOOK))[
        "id"
    ]
    await drain(container)
    assert await outcomes(container, cid) == {
        "ok@example.com": ("DELIVERED", 1),
        "c+flaky3@example.com": ("RETRYING", 1),
    }

    resp = await client.post(f"{API}/campaigns/{cid}/cancel")
    assert resp.status_code == 200
    assert resp.json()["status"] == "CANCELLED"
    assert (resp.json()["counts"]["delivered"], resp.json()["counts"]["cancelled"]) == (1, 1)

    await settle(container, clock)
    assert sender.attempts["c+flaky3@example.com"] == 1  # the retry never happened
    assert webhook.json()["campaign"]["status"] == "CANCELLED"
    assert (await client.post(f"{API}/campaigns/{cid}/cancel")).status_code == 409


async def test_idempotent_replay_after_failures_does_not_resend(
    client: httpx.AsyncClient, container: Container, clock: FakeClock, sender: SimulatedSender
) -> None:
    list_id = await import_list(client, ["ok@example.com", "a+bounce@example.com"])
    headers = {"Idempotency-Key": "retry-safe-1"}
    first = await create_campaign(client, list_id, headers=headers)
    await settle(container, clock)

    replay = await client.post(
        f"{API}/campaigns", json={"list_id": list_id, "body": "Hello there"}, headers=headers
    )
    assert replay.status_code == 200
    assert replay.json()["id"] == first["id"]
    assert replay.json()["status"] == "COMPLETED_WITH_FAILURES"
    await settle(container, clock)
    assert sum(sender.attempts.values()) == 2
