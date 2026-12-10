"""Background loop around ``Dispatcher.run_once``."""

from __future__ import annotations

import asyncio
import contextlib
import logging

from email_service.worker.dispatcher import Dispatcher

logger = logging.getLogger(__name__)


class DeliveryWorker:
    def __init__(
        self, dispatcher: Dispatcher, *, poll_interval: float, shutdown_grace: float
    ) -> None:
        self.dispatcher = dispatcher
        self.poll_interval = poll_interval
        self.shutdown_grace = shutdown_grace
        self._stopping = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def start(self) -> None:
        if self.running:
            return
        self._stopping.clear()
        self.dispatcher.resume()
        self._task = asyncio.create_task(self._run(), name="delivery-worker")
        logger.info("delivery worker %s started", self.dispatcher.worker_id)

    async def _run(self) -> None:
        while not self._stopping.is_set():
            try:
                processed = await self.dispatcher.run_once()
            except Exception:
                # e.g. the DB is briefly unavailable: log, back off one poll interval, carry on.
                logger.exception("worker iteration failed")
                processed = 0
            if processed == 0:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._stopping.wait(), timeout=self.poll_interval)

    async def stop(self) -> None:
        """Stop claiming new work; give in-flight sends ``shutdown_grace`` seconds to finish."""
        task = self._task
        if task is None:
            return
        self._stopping.set()
        self.dispatcher.request_stop()
        done, _ = await asyncio.wait({task}, timeout=self.shutdown_grace)
        if not done:
            logger.warning("worker did not finish within %.1fs; cancelling", self.shutdown_grace)
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._task = None
        try:
            await self.dispatcher.release_held()
        except Exception:
            # Not fatal: leases expire and the reaper recovers the rows on the next start.
            logger.exception("could not release held deliveries on shutdown")
        logger.info("delivery worker %s stopped", self.dispatcher.worker_id)
