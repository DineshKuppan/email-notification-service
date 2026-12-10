"""Delivery dispatcher: claim a batch of due deliveries, send them, record the outcomes.

``run_once()`` is a single, deterministic step so tests can drive the worker without a
background task. ``worker/runner.py`` calls it in a loop.
"""

from __future__ import annotations

import asyncio
import logging
import random
import socket
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import timedelta

from email_service.clock import Clock
from email_service.config import Settings
from email_service.db import repositories as repo
from email_service.db.models import (
    AttemptOutcome,
    Campaign,
    CampaignStatus,
    DeliveryStatus,
    SuppressionReason,
)
from email_service.db.repositories import ClaimedDelivery
from email_service.db.session import Database
from email_service.providers.base import (
    EmailSender,
    OutgoingEmail,
    PermanentProviderError,
    ProviderError,
)
from email_service.services.unsubscribe import unsubscribe_headers, unsubscribe_url, with_footer
from email_service.worker.backoff import backoff_delay
from email_service.worker.circuit_breaker import CircuitBreaker, CircuitState
from email_service.worker.rate_limiter import TokenBucket

logger = logging.getLogger(__name__)

CampaignFinishedHook = Callable[[str, CampaignStatus], Awaitable[None]]

SUPPRESSED_LIST_REASON = "address is on the suppression list"
SUPPRESSED_WINDOW_REASON = "address already received a message within the suppression window"


@dataclass
class _Screened:
    to_send: list[ClaimedDelivery] = field(default_factory=list)
    on_list: list[int] = field(default_factory=list)
    in_window: list[int] = field(default_factory=list)
    deferred: list[int] = field(default_factory=list)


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
        breaker: CircuitBreaker | None = None,
        rate_limiter: TokenBucket | None = None,
        rand: Callable[[], float] = random.random,
    ) -> None:
        self.settings = settings
        self.db = db
        self.sender = sender
        self.clock = clock
        self.worker_id = worker_id or default_worker_id()
        self.on_campaign_finished = on_campaign_finished
        self.breaker = breaker or CircuitBreaker(
            failure_threshold=settings.circuit_breaker_failure_threshold,
            reset_timeout=settings.circuit_breaker_reset_seconds,
            clock=clock,
        )
        self.rate_limiter = rate_limiter or TokenBucket(
            rate=settings.send_rate_per_second, clock=clock
        )
        self._rand = rand
        self._semaphore = asyncio.Semaphore(settings.worker_concurrency)
        self._stopping = False

    # --- lifecycle ---------------------------------------------------------------------------

    def request_stop(self) -> None:
        """Stop starting new sends. Sends already in progress finish; the rest are released."""
        self._stopping = True

    def resume(self) -> None:
        self._stopping = False

    async def release_held(self) -> int:
        """Return every row this worker still holds to the queue (shutdown, after cancellation)."""
        async with self.db.session() as session:
            n = await repo.release_deliveries(
                session, worker_id=self.worker_id, now=self.clock.now()
            )
            await session.commit()
        if n:
            logger.info(
                "released %d claimed deliveries back to the queue",
                n,
                extra={"worker_id": self.worker_id},
            )
        return n

    def batch_limit(self) -> int:
        """How many rows to claim now.

        Zero while the circuit is open, one probe when half-open. Otherwise WORKER_BATCH_SIZE,
        capped so that the rate limiter lets the whole batch start within half the lease;
        otherwise leases could expire on rows that are merely waiting for a token.
        """
        state = self.breaker.state
        if state is CircuitState.OPEN or self._stopping:
            return 0
        if state is CircuitState.HALF_OPEN:
            return 1
        s = self.settings
        lease_budget = int(s.send_rate_per_second * s.sending_lease_seconds / 2)
        return max(1, min(s.worker_batch_size, lease_budget))

    async def run_once(self) -> int:
        """Claim and process one batch. Returns the number of deliveries claimed."""
        await self._reap_expired_leases()
        limit = self.batch_limit()
        if limit == 0:
            return 0
        claimed = await self._claim(limit)
        if not claimed:
            return 0
        campaign_ids = {d.campaign_id for d in claimed}
        screened = await self._screen(claimed)
        async with self.db.session() as session:
            campaigns = await repo.get_campaigns(session, campaign_ids)

        await asyncio.gather(
            *(self._process(d, campaigns[d.campaign_id]) for d in screened.to_send)
        )
        await self._finalize(campaign_ids)
        return len(claimed)

    async def _screen(self, claimed: list[ClaimedDelivery]) -> _Screened:
        """Apply suppression rules to a freshly claimed batch, before anything is sent.

        - on the suppression list -> SUPPRESSED
        - delivered to within SUPPRESSION_WINDOW_SECONDS (any campaign) -> SUPPRESSED
        - same address twice in one batch -> the later rows are released, untouched, so they
          are re-checked once the first send has a result (it might fail and need retrying).
        """
        now = self.clock.now()
        emails = {d.email for d in claimed}
        window = self.settings.suppression_window_seconds
        out = _Screened()
        async with self.db.session() as session:
            on_list = await repo.suppressed_emails(session, emails)
            recent: set[str] = set()
            if window > 0:
                recent = await repo.recently_delivered_emails(
                    session, emails - on_list, since=now - timedelta(seconds=window)
                )
            seen: set[str] = set()
            for d in claimed:
                if d.email in on_list:
                    out.on_list.append(d.id)
                elif d.email in recent:
                    out.in_window.append(d.id)
                elif window > 0 and d.email in seen:
                    out.deferred.append(d.id)
                else:
                    seen.add(d.email)
                    out.to_send.append(d)

            for ids, reason in (
                (out.on_list, SUPPRESSED_LIST_REASON),
                (out.in_window, SUPPRESSED_WINDOW_REASON),
            ):
                await repo.mark_suppressed(
                    session, ids, worker_id=self.worker_id, reason=reason, now=now
                )
            await repo.release_deliveries(
                session, worker_id=self.worker_id, now=now, delivery_ids=out.deferred
            )
            await session.commit()
        return out

    async def _reap_expired_leases(self) -> None:
        async with self.db.session() as session:
            campaign_ids = await repo.reclaim_expired_leases(
                session,
                now=self.clock.now(),
                max_attempts=self.settings.retry_max_attempts,
            )
            await session.commit()
        if campaign_ids:
            logger.warning(
                "reclaimed expired leases in campaigns %s",
                sorted(campaign_ids),
                extra={"worker_id": self.worker_id},
            )
            await self._finalize(campaign_ids)

    async def _claim(self, limit: int) -> list[ClaimedDelivery]:
        now = self.clock.now()
        async with self.db.session() as session:
            claimed = await repo.claim_due_deliveries(
                session,
                now=now,
                limit=limit,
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
            if not self._stopping:
                await self.rate_limiter.acquire()
            # Re-check after waiting: the circuit may have opened, or shutdown begun, meanwhile.
            if self._stopping or not self.breaker.allow():
                await self._release(delivery)
                return
            await self._send(delivery, campaign)

    async def _release(self, delivery: ClaimedDelivery) -> None:
        async with self.db.session() as session:
            await repo.release_deliveries(
                session,
                worker_id=self.worker_id,
                now=self.clock.now(),
                delivery_ids=[delivery.id],
            )
            await session.commit()

    async def _send(self, delivery: ClaimedDelivery, campaign: Campaign) -> None:
        attempt_no = delivery.attempts + 1
        email = self._compose(delivery, campaign)
        started = self.clock.monotonic()
        try:
            result = await self.sender.send(email)
        except PermanentProviderError as exc:
            self.breaker.record_success()  # the provider answered: it is up
            await self._on_permanent_failure(delivery, attempt_no, exc, self._elapsed_ms(started))
            return
        except Exception as exc:
            # TransientProviderError, and anything unexpected: an unknown error is safer to retry
            # (bounded by RETRY_MAX_ATTEMPTS) than to fail outright, and must not kill the loop.
            if not isinstance(exc, ProviderError):
                logger.exception(
                    "unexpected error sending delivery %s", delivery.id, extra=self._ctx(delivery)
                )
            self.breaker.record_failure()
            await self._on_transient_failure(delivery, attempt_no, exc, self._elapsed_ms(started))
            return

        self.breaker.record_success()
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

    async def _on_permanent_failure(
        self,
        delivery: ClaimedDelivery,
        attempt_no: int,
        exc: PermanentProviderError,
        duration_ms: int,
    ) -> None:
        error = _describe(exc)
        now = self.clock.now()
        logger.warning(
            "delivery %s to %s failed permanently: %s",
            delivery.id,
            delivery.email,
            error,
            extra=self._ctx(delivery, attempt=attempt_no, outcome="permanent_error"),
        )
        async with self.db.session() as session:
            await repo.record_attempt(
                session,
                delivery_id=delivery.id,
                worker_id=self.worker_id,
                attempt_no=attempt_no,
                outcome=AttemptOutcome.PERMANENT_ERROR,
                new_status=DeliveryStatus.FAILED,
                now=now,
                duration_ms=duration_ms,
                error=error,
            )
            if exc.suppress:
                await repo.add_suppression(
                    session,
                    delivery.email,
                    reason=SuppressionReason.PERMANENT_FAILURE,
                    detail=error,
                    now=now,
                )
            await session.commit()

    async def _on_transient_failure(
        self, delivery: ClaimedDelivery, attempt_no: int, exc: Exception, duration_ms: int
    ) -> None:
        s = self.settings
        error = _describe(exc)
        now = self.clock.now()
        next_attempt_at = None
        if attempt_no >= s.retry_max_attempts:
            new_status = DeliveryStatus.FAILED
            error = f"{error} (gave up after {attempt_no} attempts)"
            logger.warning(
                "delivery %s to %s failed: %s",
                delivery.id,
                delivery.email,
                error,
                extra=self._ctx(delivery, attempt=attempt_no, outcome="gave_up"),
            )
        else:
            new_status = DeliveryStatus.RETRYING
            delay = backoff_delay(
                attempt_no,
                base=s.retry_base_delay_seconds,
                maximum=s.retry_max_delay_seconds,
                jitter_ratio=s.retry_jitter_ratio,
                rand=self._rand,
            )
            next_attempt_at = now + timedelta(seconds=delay)
            logger.info(
                "delivery %s to %s attempt %d failed (%s); retrying in %.1fs",
                delivery.id,
                delivery.email,
                attempt_no,
                error,
                delay,
                extra=self._ctx(
                    delivery, attempt=attempt_no, outcome="retrying", retry_in_s=round(delay, 3)
                ),
            )
        async with self.db.session() as session:
            await repo.record_attempt(
                session,
                delivery_id=delivery.id,
                worker_id=self.worker_id,
                attempt_no=attempt_no,
                outcome=AttemptOutcome.TRANSIENT_ERROR,
                new_status=new_status,
                now=now,
                duration_ms=duration_ms,
                error=error,
                next_attempt_at=next_attempt_at,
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
                logger.info(
                    "campaign %s finished: %s",
                    campaign_id,
                    status,
                    extra={"campaign_id": campaign_id, "campaign_status": str(status)},
                )
                if self.on_campaign_finished is not None:
                    await self.on_campaign_finished(campaign_id, status)

    def _compose(self, delivery: ClaimedDelivery, campaign: Campaign) -> OutgoingEmail:
        """The message for one recipient, with its own one-click unsubscribe link."""
        url = unsubscribe_url(self.settings, email=delivery.email, campaign_id=campaign.id)
        body = (
            with_footer(campaign.body, url) if self.settings.unsubscribe_footer else campaign.body
        )
        return OutgoingEmail(
            to=delivery.email,
            sender=str(self.settings.email_from),
            subject=campaign.subject,
            body=body,
            headers=unsubscribe_headers(url),
        )

    def _ctx(self, delivery: ClaimedDelivery, **fields: object) -> dict[str, object]:
        """Structured-log fields for one delivery (top-level keys with LOG_FORMAT=json)."""
        return {
            "campaign_id": delivery.campaign_id,
            "delivery_id": delivery.id,
            "worker_id": self.worker_id,
            **fields,
        }

    def _elapsed_ms(self, started: float) -> int:
        return max(0, int((self.clock.monotonic() - started) * 1000))


def _describe(exc: Exception) -> str:
    return f"{type(exc).__name__}: {exc}"[:2000]
