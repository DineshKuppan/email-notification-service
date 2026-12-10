from __future__ import annotations

from datetime import timedelta

import httpx
import pytest
from sqlalchemy import select

from email_service.container import Container
from email_service.db.models import (
    AttemptOutcome,
    Delivery,
    DeliveryAttempt,
    DeliveryStatus,
    Suppression,
    SuppressionReason,
)
from email_service.providers.base import PermanentProviderError, TransientProviderError
from tests.fakes import FakeClock, MockSender
from tests.helpers import create_campaign, drain, get_campaign, import_list


@pytest.fixture(autouse=True)
def _deterministic_backoff(container: Container) -> None:
    s = container.settings
    s.retry_jitter_ratio = 0
    s.retry_base_delay_seconds = 2
    s.retry_max_delay_seconds = 300
    s.retry_max_attempts = 5


async def delivery_for(container: Container, campaign_id: str, email: str) -> Delivery:
    async with container.db.session() as s:
        row = await s.scalar(
            select(Delivery).where(Delivery.campaign_id == campaign_id, Delivery.email == email)
        )
    assert row is not None
    return row


async def attempts_for(container: Container, delivery_id: int) -> list[DeliveryAttempt]:
    async with container.db.session() as s:
        rows = await s.scalars(
            select(DeliveryAttempt)
            .where(DeliveryAttempt.delivery_id == delivery_id)
            .order_by(DeliveryAttempt.attempt_no)
        )
        return list(rows)


# --- Retries with exponential backoff --------------------------------------------------------


async def test_transient_errors_retry_with_backoff_then_deliver(
    client: httpx.AsyncClient, container: Container, sender: MockSender, clock: FakeClock
) -> None:
    sender.script("a@example.com", TransientProviderError("421 busy"), TransientProviderError("x"))
    cid = (await create_campaign(client, await import_list(client, ["a@example.com"])))["id"]
    start = clock.now()

    await container.dispatcher.run_once()
    d = await delivery_for(container, cid, "a@example.com")
    assert (d.status, d.attempts) == (DeliveryStatus.RETRYING, 1)
    assert d.next_attempt_at == start + timedelta(seconds=2)
    assert d.last_error is not None and "421 busy" in d.last_error
    assert d.lease_expires_at is None and d.locked_by is None
    assert (await get_campaign(client, cid))["counts"]["retrying"] == 1

    # Not due yet: nothing is claimed.
    clock.advance(1.9)
    assert await container.dispatcher.run_once() == 0

    clock.advance(0.1)
    await container.dispatcher.run_once()
    d = await delivery_for(container, cid, "a@example.com")
    assert (d.status, d.attempts) == (DeliveryStatus.RETRYING, 2)
    assert d.next_attempt_at == clock.now() + timedelta(seconds=4)

    clock.advance(4)
    await container.dispatcher.run_once()
    d = await delivery_for(container, cid, "a@example.com")
    assert (d.status, d.attempts, d.last_error) == (DeliveryStatus.DELIVERED, 3, None)
    assert d.sent_at == clock.now()

    outcomes = [a.outcome for a in await attempts_for(container, d.id)]
    assert outcomes == [
        AttemptOutcome.TRANSIENT_ERROR,
        AttemptOutcome.TRANSIENT_ERROR,
        AttemptOutcome.DELIVERED,
    ]
    assert (await get_campaign(client, cid))["status"] == "COMPLETED"


async def test_gives_up_after_max_attempts(
    client: httpx.AsyncClient, container: Container, sender: MockSender, clock: FakeClock
) -> None:
    container.settings.retry_max_attempts = 3
    sender.script("a@example.com", *[TransientProviderError("timeout")] * 10)
    cid = (await create_campaign(client, await import_list(client, ["a@example.com"])))["id"]

    for _ in range(3):
        await drain(container)
        clock.advance(300)

    d = await delivery_for(container, cid, "a@example.com")
    assert (d.status, d.attempts) == (DeliveryStatus.FAILED, 3)
    assert d.last_error is not None and "gave up after 3 attempts" in d.last_error
    assert sender.attempts["a@example.com"] == 3
    assert (await get_campaign(client, cid))["status"] == "COMPLETED_WITH_FAILURES"


# --- Permanent failures and the suppression list ----------------------------------------------


async def test_permanent_failure_suppresses_address_for_future_campaigns(
    client: httpx.AsyncClient, container: Container, sender: MockSender
) -> None:
    sender.script("bad@example.com", PermanentProviderError("550 no such user", suppress=True))
    list_id = await import_list(client, ["bad@example.com", "ok@example.com"])
    first = (await create_campaign(client, list_id))["id"]
    await drain(container)

    d = await delivery_for(container, first, "bad@example.com")
    assert (d.status, d.attempts) == (DeliveryStatus.FAILED, 1)
    async with container.db.session() as s:
        sup = await s.get(Suppression, "bad@example.com")
    assert sup is not None and sup.reason is SuppressionReason.PERMANENT_FAILURE

    container.settings.suppression_window_seconds = 0  # isolate the list from the window rule
    second = (await create_campaign(client, list_id))["id"]
    await drain(container)
    d2 = await delivery_for(container, second, "bad@example.com")
    assert d2.status is DeliveryStatus.SUPPRESSED
    assert d2.attempts == 0
    assert sender.attempts["bad@example.com"] == 1
    progress = await get_campaign(client, second)
    assert progress["status"] == "COMPLETED"
    assert (progress["counts"]["suppressed"], progress["counts"]["delivered"]) == (1, 1)


async def test_permanent_failure_without_suppress_flag_does_not_suppress(
    client: httpx.AsyncClient, container: Container, sender: MockSender
) -> None:
    sender.script("a@example.com", PermanentProviderError("554 content rejected"))
    await create_campaign(client, await import_list(client, ["a@example.com"]))
    await drain(container)
    async with container.db.session() as s:
        assert await s.get(Suppression, "a@example.com") is None


async def test_suppression_insert_is_idempotent(
    client: httpx.AsyncClient, container: Container, sender: MockSender
) -> None:
    container.settings.suppression_window_seconds = 0
    sender.script("a@example.com", PermanentProviderError("550", suppress=True))
    list_id = await import_list(client, ["a@example.com"])
    await create_campaign(client, list_id)
    await create_campaign(client, list_id)
    await drain(container)  # second delivery is deferred, then suppressed: no duplicate insert
    async with container.db.session() as s:
        assert len(list(await s.scalars(select(Suppression)))) == 1


# --- Suppression window --------------------------------------------------------------------------


async def test_window_suppresses_recently_delivered_address(
    client: httpx.AsyncClient, container: Container, sender: MockSender, clock: FakeClock
) -> None:
    container.settings.suppression_window_seconds = 3600
    first = await create_campaign(
        client, await import_list(client, ["a@example.com", "b@example.com"])
    )
    await drain(container)
    assert (await get_campaign(client, first["id"]))["status"] == "COMPLETED"

    clock.advance(3599)
    second = await create_campaign(
        client, await import_list(client, ["a@example.com", "c@example.com"])
    )
    await drain(container)

    d = await delivery_for(container, second["id"], "a@example.com")
    assert d.status is DeliveryStatus.SUPPRESSED
    assert d.last_error is not None and "suppression window" in d.last_error
    assert sorted(sender.sent_to) == ["a@example.com", "b@example.com", "c@example.com"]
    assert (await get_campaign(client, second["id"]))["status"] == "COMPLETED"


async def test_window_expires(
    client: httpx.AsyncClient, container: Container, sender: MockSender, clock: FakeClock
) -> None:
    container.settings.suppression_window_seconds = 3600
    list_id = await import_list(client, ["a@example.com"])
    await create_campaign(client, list_id)
    await drain(container)
    clock.advance(3601)
    await create_campaign(client, list_id)
    await drain(container)
    assert sender.sent_to == ["a@example.com", "a@example.com"]


async def test_window_zero_disables_suppression(
    client: httpx.AsyncClient, container: Container, sender: MockSender
) -> None:
    container.settings.suppression_window_seconds = 0
    list_id = await import_list(client, ["a@example.com"])
    await create_campaign(client, list_id)
    await create_campaign(client, list_id)
    await drain(container)
    assert sender.sent_to == ["a@example.com", "a@example.com"]


async def test_failed_send_does_not_start_window(
    client: httpx.AsyncClient, container: Container, sender: MockSender
) -> None:
    container.settings.suppression_window_seconds = 3600
    sender.script("a@example.com", PermanentProviderError("554 content rejected"))
    list_id = await import_list(client, ["a@example.com"])
    await create_campaign(client, list_id)
    await drain(container)
    second = (await create_campaign(client, list_id))["id"]
    await drain(container)
    assert (await delivery_for(container, second, "a@example.com")).status is (
        DeliveryStatus.DELIVERED
    )


async def test_same_address_in_concurrent_campaigns_is_sent_once(
    client: httpx.AsyncClient, container: Container, sender: MockSender
) -> None:
    container.settings.suppression_window_seconds = 3600
    list_id = await import_list(client, ["a@example.com", "b@example.com"])
    c1 = (await create_campaign(client, list_id))["id"]
    c2 = (await create_campaign(client, list_id))["id"]
    await drain(container)

    assert sorted(sender.sent_to) == ["a@example.com", "b@example.com"]
    for cid, expected in ((c1, "delivered"), (c2, "suppressed")):
        progress = await get_campaign(client, cid)
        assert progress["status"] == "COMPLETED"
        assert progress["counts"][expected] == 2


async def test_deferred_duplicate_is_sent_if_first_attempt_fails(
    client: httpx.AsyncClient, container: Container, sender: MockSender, clock: FakeClock
) -> None:
    container.settings.suppression_window_seconds = 3600
    sender.script("a@example.com", TransientProviderError("busy"))
    list_id = await import_list(client, ["a@example.com"])
    c1 = (await create_campaign(client, list_id))["id"]
    c2 = (await create_campaign(client, list_id))["id"]

    await drain(container)  # c1 fails transiently; c2 deferred, then sent on the next batch
    assert sender.sent_to == ["a@example.com"]
    assert (await delivery_for(container, c2, "a@example.com")).status is DeliveryStatus.DELIVERED

    clock.advance(2)
    await drain(container)  # c1 retry now falls inside the window -> suppressed
    d1 = await delivery_for(container, c1, "a@example.com")
    assert d1.status is DeliveryStatus.SUPPRESSED
    assert sender.sent_to == ["a@example.com"]
