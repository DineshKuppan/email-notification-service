"""Circuit breaker around the email provider.

CLOSED     normal operation; consecutive transient failures are counted.
OPEN       after ``failure_threshold`` consecutive failures: the worker stops claiming and
           sending, so queued deliveries wait (without consuming retry attempts) instead of
           burning through them against a provider that is down.
HALF_OPEN  after ``reset_timeout`` seconds: exactly one probe send is allowed. Success closes
           the circuit; failure re-opens it for another ``reset_timeout``.

A permanent error (e.g. 550 unknown user) proves the provider is up, so it counts as success.
"""

from __future__ import annotations

import logging
from enum import StrEnum

from email_service.clock import Clock

logger = logging.getLogger(__name__)


class CircuitState(StrEnum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class CircuitBreaker:
    def __init__(self, *, failure_threshold: int, reset_timeout: float, clock: Clock) -> None:
        self.failure_threshold = failure_threshold
        self.reset_timeout = reset_timeout
        self._clock = clock
        self._failures = 0
        self._opened_at: float | None = None
        self._probe_in_flight = False

    @property
    def state(self) -> CircuitState:
        if self._opened_at is None:
            return CircuitState.CLOSED
        if self._clock.monotonic() - self._opened_at >= self.reset_timeout:
            return CircuitState.HALF_OPEN
        return CircuitState.OPEN

    @property
    def consecutive_failures(self) -> int:
        return self._failures

    def allow(self) -> bool:
        """May a send start now? In HALF_OPEN, only one caller gets True (the probe)."""
        state = self.state
        if state is CircuitState.CLOSED:
            return True
        if state is CircuitState.HALF_OPEN and not self._probe_in_flight:
            self._probe_in_flight = True
            return True
        return False

    def record_success(self) -> None:
        if self._opened_at is not None:
            logger.info("circuit breaker closed: provider recovered")
        self._failures = 0
        self._opened_at = None
        self._probe_in_flight = False

    def record_failure(self) -> None:
        self._failures += 1
        was_half_open = self.state is CircuitState.HALF_OPEN
        self._probe_in_flight = False
        if was_half_open or (self._opened_at is None and self._failures >= self.failure_threshold):
            self._opened_at = self._clock.monotonic()
            logger.warning(
                "circuit breaker OPEN after %d consecutive failures; pausing sends for %.0fs",
                self._failures,
                self.reset_timeout,
            )
