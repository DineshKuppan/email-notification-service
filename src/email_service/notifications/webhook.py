"""Completion webhook: POST the final campaign status to the client's ``callback_url``.

- Sent at most once per campaign: the sender first sets ``completion_notified_at`` atomically.
  (If the process dies mid-delivery the webhook is not re-sent; the status endpoint and the SSE
  stream remain the source of truth.)
- Retried with exponential backoff on network errors, 5xx, 408 and 429. Other 4xx are final.
- Runs in background tasks so a slow client endpoint never blocks the delivery worker.
- A webhook failure is recorded on the campaign (``webhook_status``) but never changes the
  campaign's own result.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import logging
import random
from collections.abc import Callable
from typing import Any

import httpx

from email_service.clock import Clock
from email_service.config import Settings
from email_service.db import repositories as repo
from email_service.db.models import CampaignStatus
from email_service.db.session import Database
from email_service.services.campaigns import CampaignProgress, get_progress
from email_service.worker.backoff import backoff_delay

logger = logging.getLogger(__name__)

EVENT_NAME = "campaign.finished"
USER_AGENT = "email-notification-service-webhook/0.1"


def build_payload(progress: CampaignProgress, *, api_prefix: str) -> dict[str, Any]:
    # Imported here: the API schema is the public shape of a campaign, reused for the webhook.
    from email_service.api.schemas import CampaignOut

    campaign = CampaignOut.from_progress(progress, api_prefix=api_prefix)
    return {"event": EVENT_NAME, "campaign": campaign.model_dump(mode="json")}


def sign(secret: str, body: bytes) -> str:
    return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def _retryable(status_code: int) -> bool:
    return status_code >= 500 or status_code in (408, 429)


class CompletionNotifier:
    def __init__(
        self,
        *,
        settings: Settings,
        db: Database,
        clock: Clock,
        http: httpx.AsyncClient,
        rand: Callable[[], float] = random.random,
    ) -> None:
        self.settings = settings
        self.db = db
        self.clock = clock
        self.http = http
        self._rand = rand
        self._tasks: set[asyncio.Task[None]] = set()

    async def schedule(self, campaign_id: str, status: CampaignStatus | None = None) -> None:
        """Fire-and-forget hook for the dispatcher and the cancel endpoint."""
        task = asyncio.create_task(self.notify(campaign_id), name=f"webhook-{campaign_id}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def notify(self, campaign_id: str) -> None:
        try:
            await self._notify(campaign_id)
        except Exception:
            logger.exception(
                "completion webhook for campaign %s crashed",
                campaign_id,
                extra={"campaign_id": campaign_id},
            )

    async def _notify(self, campaign_id: str) -> None:
        async with self.db.session() as session:
            if not await repo.claim_completion_notification(
                session, campaign_id, now=self.clock.now()
            ):
                return  # no callback_url, not finished yet, or already sent
            progress = await get_progress(session, campaign_id)
            await session.commit()
        url = progress.campaign.callback_url
        assert url is not None
        payload = build_payload(progress, api_prefix=self.settings.api_prefix)

        error = await self._post_with_retry(url, campaign_id, payload)
        status = "SENT" if error is None else "FAILED"
        async with self.db.session() as session:
            await repo.set_webhook_result(session, campaign_id, status=status, error=error)
            await session.commit()
        if error is None:
            logger.info(
                "completion webhook for campaign %s delivered",
                campaign_id,
                extra={"campaign_id": campaign_id, "webhook_status": status},
            )
        else:
            logger.warning(
                "completion webhook for campaign %s failed: %s",
                campaign_id,
                error,
                extra={"campaign_id": campaign_id, "webhook_status": status},
            )

    async def _post_with_retry(
        self, url: str, campaign_id: str, payload: dict[str, Any]
    ) -> str | None:
        """Returns None on success, else the last error."""
        s = self.settings
        body = json.dumps(payload, separators=(",", ":")).encode()
        headers = {
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
            "X-Event": EVENT_NAME,
            "X-Campaign-Id": campaign_id,
        }
        if s.webhook_secret is not None:
            headers["X-Signature-SHA256"] = sign(s.webhook_secret.get_secret_value(), body)

        error = "not attempted"
        for attempt in range(1, s.webhook_max_attempts + 1):
            try:
                resp = await self.http.post(
                    url, content=body, headers=headers, timeout=s.webhook_timeout_seconds
                )
            except httpx.HTTPError as exc:
                error = f"{type(exc).__name__}: {exc}"
            else:
                if resp.is_success:
                    return None
                error = f"HTTP {resp.status_code}"
                if not _retryable(resp.status_code):
                    return error
            if attempt < s.webhook_max_attempts:
                await self.clock.sleep(
                    backoff_delay(
                        attempt,
                        base=s.webhook_retry_base_delay_seconds,
                        maximum=s.webhook_retry_max_delay_seconds,
                        jitter_ratio=0.2,
                        rand=self._rand,
                    )
                )
        return f"{error} (gave up after {s.webhook_max_attempts} attempts)"

    async def wait_idle(self, grace: float | None = None) -> None:
        """Wait (up to ``grace`` seconds) for in-flight webhook tasks (tests, shutdown)."""
        if self._tasks:
            await asyncio.wait(set(self._tasks), timeout=grace)

    async def aclose(self, grace: float) -> None:
        await self.wait_idle(grace)
        for task in set(self._tasks):
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await self.http.aclose()
