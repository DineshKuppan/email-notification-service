"""Apply database migrations and exit: ``python -m email_service.migrate``.

Use it as a one-off step before starting the API and workers when AUTO_MIGRATE=false
(for example the ``migrate`` service in docker-compose.yml).
"""

from __future__ import annotations

import asyncio
import logging

from email_service.config import get_settings
from email_service.db.migrate import migrate
from email_service.db.session import Database
from email_service.logging_config import configure_logging

logger = logging.getLogger("email_service.migrate")


async def _main() -> None:
    settings = get_settings()
    configure_logging(settings)
    db = Database(settings.database_url)
    try:
        await migrate(db)
        logger.info("migrations applied")
    finally:
        await db.dispose()


def main() -> None:
    asyncio.run(_main())


if __name__ == "__main__":
    main()
