from __future__ import annotations

import asyncio
from datetime import timedelta

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from email_service.config import Settings
from email_service.container import Container
from email_service.db import repositories as repo
from email_service.db.models import Delivery, DeliveryStatus
from email_service.main import create_app
from email_service.providers.base import (
    OutgoingEmail,
    PermanentProviderError,
    SendResult,
    TransientProviderError,
)
from email_service.worker.circuit_breaker import CircuitBreaker, CircuitState
from email_service.worker.rate_limiter import TokenBucket
from tests.fakes import FakeClock, MockSender
from tests.helpers import API, create_campaign, drain, get_campaign, import_list

EMAILS = [f"u{i}@example.com" for i in range(5)]


@pytest.fixture(autouse=True)
def _tune(container: Container, clock: FakeClock) -> None:
    s = container.settings
    s.retry_jitter_ratio = 0
    s.retry_base_delay_seconds = 2
    s.worker_concurrency = 1  # sequential sends make breaker behaviour deterministic
    container.dispatcher._semaphore = asyncio.Semaphore(1)
    container.dispatcher.breaker = CircuitBreaker(
        failure_threshold=3, reset_timeout=30, clock=clock
    )


async def statuses(container: Container, campaign_id: str) -> list[tuple[str, str, int]]:
    async with container.db.session() as s:
        rows = await s.scalars(
            select(Delivery).where(Delivery.campaign_id == campaign_id).order_by(Delivery.id)
        )
        return [(d.email, d.status.value, d.attempts) for d in rows]


# --- Circuit breaker ------------------------------------------------------------------------


async def test_outage_opens_circuit_and_preserves_attempts(
    client: httpx.AsyncClient, container: Container, sender: MockSender, clock: FakeClock
) -> None:
    sender.fail_all(TransientProviderError("connection refused"))
    cid = (await create_campaign(client, await import_list(client, EMAILS)))["id"]

    assert await container.dispatcher.run_once() == 5
    rows = await statuses(container, cid)
    # Three sends failed and opened the circuit; the other two were handed back untouched.
    assert [r[1:] for r in rows] == [("RETRYING", 1)] * 3 + [("PENDING", 0)] * 2
    assert container.dispatcher.breaker.state is CircuitState.OPEN

    # While open, nothing is claimed even once retries are due.
    clock.advance(10)
    assert await container.dispatcher.run_once() == 0
    assert sum(sender.attempts.values()) == 3

    ready = (await client.get("/ready")).json()
    assert ready["status"] == "degraded"
    assert ready["checks"]["email_provider"] == "open"

    # Provider recovers; after the reset timeout one probe goes out, then normal service.
    sender.fail_all(None)
    clock.advance(20)
    assert container.dispatcher.breaker.state is CircuitState.HALF_OPEN
    assert await container.dispatcher.run_once() == 1
    assert container.dispatcher.breaker.state is CircuitState.CLOSED
    await drain(container)

    rows = await statuses(container, cid)
    assert {r[1] for r in rows} == {"DELIVERED"}
    assert max(r[2] for r in rows) == 2  # the outage cost at most one attempt per row
    assert (await get_campaign(client, cid))["status"] == "COMPLETED"
    assert (await client.get("/ready")).json()["status"] == "ok"


async def test_failed_probe_reopens_circuit(
    client: httpx.AsyncClient, container: Container, sender: MockSender, clock: FakeClock
) -> None:
    sender.fail_all(TransientProviderError("down"))
    await create_campaign(client, await import_list(client, EMAILS))
    await container.dispatcher.run_once()
    clock.advance(30)

    assert await container.dispatcher.run_once() == 1  # the probe
    assert container.dispatcher.breaker.state is CircuitState.OPEN
    assert await container.dispatcher.run_once() == 0
    assert sum(sender.attempts.values()) == 4


async def test_permanent_errors_do_not_open_circuit(
    client: httpx.AsyncClient, container: Container, sender: MockSender
) -> None:
    for email in EMAILS:
        sender.script(email, PermanentProviderError("550 unknown user", suppress=True))
    cid = (await create_campaign(client, await import_list(client, EMAILS)))["id"]
    await drain(container)
    assert container.dispatcher.breaker.state is CircuitState.CLOSED
    assert {r[1] for r in await statuses(container, cid)} == {"FAILED"}


# --- Rate limiting -----------------------------------------------------------------------------


async def test_sends_are_rate_limited(
    client: httpx.AsyncClient, container: Container, clock: FakeClock
) -> None:
    container.dispatcher.rate_limiter = TokenBucket(rate=2, capacity=2, clock=clock)
    container.dispatcher._semaphore = asyncio.Semaphore(10)
    await create_campaign(
        client, await import_list(client, [f"r{i}@example.com" for i in range(6)])
    )
    await drain(container)
    # 2 sent immediately (burst), 4 more at 2/s -> 2 seconds of waiting.
    assert sum(clock.sleeps) == pytest.approx(2.0)


def test_batch_limit_respects_lease_and_rate(container: Container) -> None:
    s = container.settings
    s.worker_batch_size = 50
    s.send_rate_per_second = 1
    s.sending_lease_seconds = 20
    assert container.dispatcher.batch_limit() == 10
    s.send_rate_per_second = 1000
    assert container.dispatcher.batch_limit() == 50


# --- Lease expiry (crashed worker) -------------------------------------------------------------


async def claim_as_dead_worker(container: Container, clock: FakeClock) -> None:
    async with container.db.session() as s:
        now = clock.now()
        await repo.claim_due_deliveries(
            s, now=now, limit=100, lease_until=now + timedelta(seconds=60), worker_id="dead"
        )
        await s.commit()


async def test_expired_lease_is_reclaimed_and_sent(
    client: httpx.AsyncClient, container: Container, sender: MockSender, clock: FakeClock
) -> None:
    cid = (await create_campaign(client, await import_list(client, ["a@example.com"])))["id"]
    await claim_as_dead_worker(container, clock)

    assert await container.dispatcher.run_once() == 0  # lease still valid: hands off
    clock.advance(61)
    assert await container.dispatcher.run_once() == 1

    assert await statuses(container, cid) == [("a@example.com", "DELIVERED", 2)]
    assert sender.sent_to == ["a@example.com"]


async def test_expired_lease_on_last_attempt_fails(
    client: httpx.AsyncClient, container: Container, clock: FakeClock
) -> None:
    container.settings.retry_max_attempts = 1
    cid = (await create_campaign(client, await import_list(client, ["a@example.com"])))["id"]
    await claim_as_dead_worker(container, clock)
    clock.advance(61)
    await container.dispatcher.run_once()
    assert await statuses(container, cid) == [("a@example.com", "FAILED", 1)]
    assert (await get_campaign(client, cid))["status"] == "COMPLETED_WITH_FAILURES"


async def test_stale_worker_cannot_overwrite_reclaimed_row(
    client: httpx.AsyncClient, container: Container, clock: FakeClock
) -> None:
    cid = (await create_campaign(client, await import_list(client, ["a@example.com"])))["id"]
    await claim_as_dead_worker(container, clock)
    clock.advance(61)
    await container.dispatcher.run_once()  # reclaimed and delivered by the live worker

    from email_service.db.models import AttemptOutcome

    async with container.db.session() as s:
        (delivery,) = (await s.scalars(select(Delivery))).all()
        applied = await repo.record_attempt(
            s,
            delivery_id=delivery.id,
            worker_id="dead",
            attempt_no=1,
            outcome=AttemptOutcome.TRANSIENT_ERROR,
            new_status=DeliveryStatus.RETRYING,
            now=clock.now(),
            duration_ms=1,
            error="late result",
        )
        await s.commit()
    assert applied is False
    assert await statuses(container, cid) == [("a@example.com", "DELIVERED", 2)]


# --- Graceful shutdown --------------------------------------------------------------------------


class BlockingSender(MockSender):
    """First send blocks until released, so we can shut down mid-batch."""

    def __init__(self) -> None:
        super().__init__()
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def send(self, email: OutgoingEmail) -> SendResult:
        self.started.set()
        await self.release.wait()
        return await super().send(email)


async def run_shutdown_scenario(
    settings: Settings, clock: FakeClock, *, finish_in_flight: bool
) -> tuple[FastAPI, BlockingSender, str]:
    settings.worker_enabled = True
    settings.worker_concurrency = 1
    settings.worker_poll_interval_seconds = 0.01
    settings.shutdown_grace_seconds = 0.2
    sender = BlockingSender()
    app = create_app(settings, clock=clock, sender=sender)
    transport = httpx.ASGITransport(app=app)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            cid = (await create_campaign(client, await import_list(client, EMAILS[:3])))["id"]
        await asyncio.wait_for(sender.started.wait(), timeout=2)
        if finish_in_flight:
            asyncio.get_running_loop().call_later(0.05, sender.release.set)
        # leaving the lifespan context runs shutdown
    return app, sender, cid


async def test_shutdown_finishes_in_flight_and_releases_the_rest(
    settings: Settings, clock: FakeClock
) -> None:
    app, sender, cid = await run_shutdown_scenario(settings, clock, finish_in_flight=True)
    container: Container = app.state.container
    await container.db.create_all()
    rows = await statuses(container, cid)
    assert sender.sent_to == [rows[0][0]]
    assert [r[1:] for r in rows] == [("DELIVERED", 1), ("PENDING", 0), ("PENDING", 0)]
    await container.db.dispose()


async def test_shutdown_after_grace_cancels_and_releases_everything(
    settings: Settings, clock: FakeClock
) -> None:
    app, sender, cid = await run_shutdown_scenario(settings, clock, finish_in_flight=False)
    container: Container = app.state.container
    rows = await statuses(container, cid)
    assert sender.sent == []
    assert {r[1] for r in rows} == {"PENDING"}  # nothing left stuck in SENDING
    assert all(r[2] == 0 for r in rows)
    await container.db.dispose()


# --- Readiness and DB errors -------------------------------------------------------------------


async def test_ready_ok_and_worker_disabled(client: httpx.AsyncClient) -> None:
    resp = await client.get("/ready")
    assert resp.status_code == 200
    assert resp.json() == {
        "status": "ok",
        "checks": {
            "database": "ok",
            "worker": "disabled",
            "email_provider": "closed",
            "provider_consecutive_failures": 0,
        },
    }


async def test_ready_reports_database_unavailable(
    client: httpx.AsyncClient, container: Container, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken_ping() -> None:
        raise OperationalError("SELECT 1", {}, Exception("unable to open database file"))

    monkeypatch.setattr(container.db, "ping", broken_ping)
    resp = await client.get("/ready")
    assert resp.status_code == 503
    assert resp.json()["status"] == "unavailable"


async def test_database_errors_return_503_with_retry_after(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def locked(*_: object, **__: object) -> None:
        raise OperationalError("SELECT", {}, Exception("database is locked"))

    monkeypatch.setattr(repo, "get_recipient_list", locked)
    resp = await client.get(f"{API}/lists/abc")
    assert resp.status_code == 503
    assert resp.headers["retry-after"] == "5"
