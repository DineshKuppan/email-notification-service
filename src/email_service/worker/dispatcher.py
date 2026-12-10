"""Delivery dispatcher: claim a batch of due deliveries, send them, record the outcomes.

``run_once()`` is a single, deterministic step so tests can drive the worker without a
background task. ``worker/runner.py`` calls it in a loop.
"""

from __future__ import annotations

import asyncio
import logging
import socket
import uuid
from collections.abc import Awaitable, Callable
from datetime import timedelta

from email_service.clock import Clock
from email_service.config import Settings
from email_service.db import repositories as repo
from email_service.db.models import AttemptOutcome, Campaign, CampaignStatus, DeliveryStatus
from email_service.db.repositories import ClaimedDelivery
from email_service.db.session import Database
from email_service.providers.base import EmailSender, OutgoingEmail, ProviderError

logger = logging.getLogger(__name__)

CampaignFinishedHook = Callable[[str, CampaignStatus], Awaitable[None]]


def default_worker_id() -> str:
    return f"{socket.gethostname()}-{uuid.uuid4().hex[:8]}"


class Dispatcher:
    def __init__(
        self,
        *,
        settings: Settings,
        db: Database,
        sender: EmailSender,
        clock: Clock,
        worker_id: str | None = None,
        on_campaign_finished: CampaignFinishedHook | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.sender = sender
        self.clock = clock
        self.worker_id = worker_id or default_worker_id()
        self.on_campaign_finished = on_campaign_finished
        self._semaphore = asyncio.Semaphore(settings.worker_concurrency)

    async def run_once(self) -> int:
        """Claim and process one batch. Returns the number of deliveries claimed."""
        claimed = await self._claim()
        if not claimed:
            return 0
        campaign_ids = {d.campaign_id for d in claimed}
        async with self.db.session() as session:
            campaigns = await repo.get_campaigns(session, campaign_ids)

        await asyncio.gather(*(self._process(d, campaigns[d.campaign_id]) for d in claimed))
        await self._finalize(campaign_ids)
        return len(claimed)

    async def _claim(self) -> list[ClaimedDelivery]:
        now = self.clock.now()
        async with self.db.session() as session:
            claimed = await repo.claim_due_deliveries(
                session,
                now=now,
                limit=self.settings.worker_batch_size,
                lease_until=now + timedelta(seconds=self.settings.sending_lease_seconds),
                worker_id=self.worker_id,
            )
            if claimed:
                await repo.mark_campaigns_processing(
                    session, {d.campaign_id for d in claimed}, now=now
                )
            await session.commit()
        return claimed

    async def _process(self, delivery: ClaimedDelivery, campaign: Campaign) -> None:
        async with self._semaphore:
            await self._send(delivery, campaign)

    async def _send(self, delivery: ClaimedDelivery, campaign: Campaign) -> None:
        attempt_no = delivery.attempts + 1
        email = OutgoingEmail(
            to=delivery.email,
            sender=str(self.settings.email_from),
            subject=campaign.subject,
            body=campaign.body,
        )
        started = self.clock.monotonic()
        try:
            result = await self.sender.send(email)
        except ProviderError as exc:
            await self._on_failure(delivery, attempt_no, exc, self._elapsed_ms(started))
            return
        except Exception as exc:
            # A bug or an unexpected library error must not kill the worker loop.
            logger.exception("unexpected error sending delivery %s", delivery.id)
            await self._on_failure(delivery, attempt_no, exc, self._elapsed_ms(started))
            return

        async with self.db.session() as session:
            await repo.record_attempt(
                session,
                delivery_id=delivery.id,
                worker_id=self.worker_id,
                attempt_no=attempt_no,
                outcome=AttemptOutcome.DELIVERED,
                new_status=DeliveryStatus.DELIVERED,
                now=self.clock.now(),
                duration_ms=self._elapsed_ms(started),
                provider_message_id=result.provider_message_id,
            )
            await session.commit()

    async def _on_failure(
        self, delivery: ClaimedDelivery, attempt_no: int, exc: Exception, duration_ms: int
    ) -> None:
        error = f"{type(exc).__name__}: {exc}"[:2000]
        logger.warning("delivery %s to %s failed: %s", delivery.id, delivery.email, error)
        async with self.db.session() as session:
            await repo.record_attempt(
                session,
                delivery_id=delivery.id,
                worker_id=self.worker_id,
                attempt_no=attempt_no,
                outcome=AttemptOutcome.PERMANENT_ERROR,
                new_status=DeliveryStatus.FAILED,
                now=self.clock.now(),
                duration_ms=duration_ms,
                error=error,
            )
            await session.commit()

    async def _finalize(self, campaign_ids: set[str]) -> None:
        for campaign_id in sorted(campaign_ids):
            async with self.db.session() as session:
                status = await repo.finalize_campaign_if_done(
                    session, campaign_id, now=self.clock.now()
                )
                await session.commit()
            if status is not None:
                logger.info("campaign %s finished: %s", campaign_id, status)
                if self.on_campaign_finished is not None:
                    await self.on_campaign_finished(campaign_id, status)

    def _elapsed_ms(self, started: float) -> int:
        return max(0, int((self.clock.monotonic() - started) * 1000))
