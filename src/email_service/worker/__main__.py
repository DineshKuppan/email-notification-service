"""Standalone delivery worker: ``python -m email_service.worker``.

Run the API with ``WORKER_ENABLED=false`` and as many of these as you need against the same
database. Claims are atomic (``SKIP LOCKED`` on Postgres), so workers never send the same
delivery twice. On SIGTERM/SIGINT the worker stops claiming, lets in-flight sends finish for up
to SHUTDOWN_GRACE_SECONDS, returns anything it still holds to the queue, and exits 0.

With SQLite, prefer the single-process mode (worker inside the API): SQLite allows one writer
at a time.
"""

from __future__ import annotations

import asyncio
import logging
import signal

from email_service.config import get_settings
from email_service.container import build_container
from email_service.db.migrate import migrate
from email_service.logging_config import configure_logging

logger = logging.getLogger("email_service.worker")


async def run() -> None:
    settings = get_settings()
    configure_logging(settings)
    container = build_container(settings)
    stop = asyncio.Event()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)

    try:
        if settings.auto_migrate:
            await migrate(container.db)
        container.worker.start()
        logger.info(
            "standalone worker %s running (provider=%s)",
            container.dispatcher.worker_id,
            settings.email_provider,
        )
        await stop.wait()
        logger.info("shutdown signal received")
    finally:
        await container.worker.stop()
        await container.notifier.aclose(grace=settings.shutdown_grace_seconds)
        await container.sender.close()
        await container.db.dispose()


def main() -> None:
    asyncio.run(run())


if __name__ == "__main__":
    main()
