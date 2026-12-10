"""Several dispatchers (as in several worker processes) sharing one queue.

On Postgres this exercises FOR UPDATE SKIP LOCKED in the claim query; on SQLite, writer
serialisation. Either way no delivery may be claimed, or sent, twice.
"""

from __future__ import annotations

import asyncio
from collections import Counter

import httpx
from sqlalchemy import select

from email_service.container import Container
from email_service.db.models import Delivery, DeliveryAttempt
from email_service.db.session import Database
from email_service.worker.dispatcher import Dispatcher
from tests.fakes import FakeClock, MockSender
from tests.helpers import create_campaign, get_campaign, import_list

RECIPIENTS = 120
WORKERS = 4


class SlowishSender(MockSender):
    """Yields to the event loop while "sending", so the dispatchers genuinely interleave."""

    async def send(self, email):  # type: ignore[no-untyped-def]
        await asyncio.sleep(0.001)
        return await super().send(email)


async def test_concurrent_dispatchers_never_double_send(
    client: httpx.AsyncClient, container: Container, clock: FakeClock
) -> None:
    s = container.settings
    s.worker_batch_size = 7
    s.suppression_window_seconds = 0
    list_id = await import_list(client, [f"user{i}@example.com" for i in range(RECIPIENTS)])
    cid = (await create_campaign(client, list_id))["id"]

    sender = SlowishSender()
    # Each dispatcher gets its own engine/connection pool, like a separate process would.
    dbs = [Database(s.database_url) for _ in range(WORKERS)]
    dispatchers = [
        Dispatcher(settings=s, db=db, sender=sender, clock=clock, worker_id=f"worker-{i}")
        for i, db in enumerate(dbs)
    ]
    claimed_by: Counter[str] = Counter()

    async def run(d: Dispatcher) -> None:
        while (n := await d.run_once()) > 0:
            claimed_by[d.worker_id] += n

    try:
        await asyncio.gather(*(run(d) for d in dispatchers))
    finally:
        for db in dbs:
            await db.dispose()

    assert sum(claimed_by.values()) == RECIPIENTS
    assert len(claimed_by) > 1, "work should have been spread over several workers"
    assert len(sender.sent) == RECIPIENTS
    assert max(sender.attempts.values()) == 1  # nobody received the message twice

    async with container.db.session() as session:
        attempts = list(await session.scalars(select(DeliveryAttempt.delivery_id)))
        statuses = set(await session.scalars(select(Delivery.status)))
    assert len(attempts) == len(set(attempts)) == RECIPIENTS
    assert {st.value for st in statuses} == {"DELIVERED"}
    assert (await get_campaign(client, cid))["status"] == "COMPLETED"
