from __future__ import annotations

import logging
import uuid

from email_service.providers.base import OutgoingEmail, SendResult

logger = logging.getLogger(__name__)


class ConsoleSender:
    """Development sender: logs the message instead of sending it."""

    name = "console"

    async def send(self, email: OutgoingEmail) -> SendResult:
        logger.info(
            "console email to=%s subject=%r body_chars=%d", email.to, email.subject, len(email.body)
        )
        return SendResult(provider_message_id=f"console-{uuid.uuid4()}")

    async def close(self) -> None:
        return None
