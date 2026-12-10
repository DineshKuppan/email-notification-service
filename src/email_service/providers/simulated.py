"""Failure-simulation provider for demos, manual QA and end-to-end tests.

Nothing is sent. The outcome of each send is chosen by a *scenario tag* in the recipient's
address (plus-addressing, so the addresses stay valid and unique)::

    ada@example.com               delivered
    ada+bounce@example.com        permanent failure, 550 mailbox unknown -> address suppressed
    ada+reject@example.com        permanent failure, 554 content rejected -> NOT suppressed
    ada+flaky@example.com         transient failure once, then delivered
    ada+flaky3@example.com        transient failure 3 times, then delivered
    ada+down@example.com          transient failure every time -> retries exhausted -> FAILED
                                  (enough of these in a row also open the circuit breaker)
    ada+crash@example.com         unexpected exception -> handled like a transient failure
    ada+slow@example.com          delivered after SIMULATED_SLOW_SECONDS

Tags are case-insensitive and may be combined with other plus-parts (``ada+news+bounce@…``).
``flaky`` counts attempts per address in memory, so a restart resets the count.

Enable with ``EMAIL_PROVIDER=simulated``. It is refused when ``APP_ENV=prod``.
"""

from __future__ import annotations

import logging
import re
import uuid
from collections import Counter

from email_service.clock import Clock
from email_service.providers.base import (
    OutgoingEmail,
    PermanentProviderError,
    SendResult,
    TransientProviderError,
)

logger = logging.getLogger(__name__)

_TAG = re.compile(r"\+(bounce|reject|flaky(\d*)|down|crash|slow)(?=\+|$)", re.IGNORECASE)


class SimulatedCrash(RuntimeError):
    """Stands in for an unexpected bug or library error inside a provider."""


class SimulatedSender:
    name = "simulated"

    def __init__(self, *, clock: Clock, slow_seconds: float = 1.0) -> None:
        self._clock = clock
        self._slow_seconds = slow_seconds
        self.attempts: Counter[str] = Counter()

    @staticmethod
    def scenario(address: str) -> tuple[str | None, int]:
        """Return ``(tag, n)`` for an address; ``(None, 0)`` means deliver normally."""
        local = address.rsplit("@", 1)[0]
        match = _TAG.search(local)
        if match is None:
            return None, 0
        tag = match.group(1).lower()
        if tag.startswith("flaky"):
            return "flaky", int(match.group(2) or 1)
        return tag, 0

    async def send(self, email: OutgoingEmail) -> SendResult:
        address = email.to.lower()
        self.attempts[address] += 1
        attempt = self.attempts[address]
        tag, n = self.scenario(address)

        if tag == "bounce":
            raise PermanentProviderError(
                f"550 5.1.1 <{email.to}>: mailbox does not exist (simulated)", suppress=True
            )
        if tag == "reject":
            raise PermanentProviderError("554 5.7.1 message content rejected (simulated)")
        if tag == "down":
            raise TransientProviderError("421 4.3.2 service not available (simulated)")
        if tag == "crash":
            raise SimulatedCrash("provider raised an unexpected error (simulated)")
        if tag == "flaky" and attempt <= n:
            raise TransientProviderError(
                f"451 4.4.1 temporary failure, attempt {attempt} of {n} (simulated)"
            )
        if tag == "slow":
            await self._clock.sleep(self._slow_seconds)

        logger.info("simulated email delivered to=%s subject=%r", email.to, email.subject)
        return SendResult(provider_message_id=f"simulated-{uuid.uuid4()}")

    async def close(self) -> None:
        return None
