"""Token bucket limiting how fast the worker hands messages to the provider."""

from __future__ import annotations

import asyncio

from email_service.clock import Clock

_EPSILON = 1e-9
_MIN_SLEEP = 0.001


class TokenBucket:
    """``rate`` tokens per second, bursts of up to ``capacity``. Waiters are served FIFO."""

    def __init__(self, *, rate: float, clock: Clock, capacity: float | None = None) -> None:
        if rate <= 0:
            raise ValueError("rate must be > 0")
        self.rate = rate
        self.capacity = capacity if capacity is not None else max(1.0, rate)
        self._clock = clock
        self._tokens = self.capacity
        self._updated = clock.monotonic()
        self._lock = asyncio.Lock()

    def _refill(self) -> None:
        now = self._clock.monotonic()
        self._tokens = min(self.capacity, self._tokens + (now - self._updated) * self.rate)
        self._updated = now

    async def acquire(self) -> None:
        async with self._lock:
            while True:
                self._refill()
                # Tolerate float rounding (0.2 * 5 can be 0.999...); without it the wait below can
                # shrink to a value too small to move the clock and the loop never ends.
                if self._tokens >= 1 - _EPSILON:
                    self._tokens = max(0.0, self._tokens - 1)
                    return
                await self._clock.sleep(max(_MIN_SLEEP, (1 - self._tokens) / self.rate))
