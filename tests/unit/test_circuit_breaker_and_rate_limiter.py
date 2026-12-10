from __future__ import annotations

import asyncio

import pytest
from pydantic import ValidationError

from email_service.config import Settings
from email_service.worker.circuit_breaker import CircuitBreaker, CircuitState
from email_service.worker.rate_limiter import TokenBucket
from tests.fakes import FakeClock


def breaker(clock: FakeClock, threshold: int = 3, reset: float = 30) -> CircuitBreaker:
    return CircuitBreaker(failure_threshold=threshold, reset_timeout=reset, clock=clock)


# --- Circuit breaker -------------------------------------------------------------------------


def test_opens_after_consecutive_failures() -> None:
    clock = FakeClock()
    cb = breaker(clock)
    for _ in range(2):
        cb.record_failure()
        assert cb.state is CircuitState.CLOSED and cb.allow()
    cb.record_failure()
    assert cb.state is CircuitState.OPEN
    assert not cb.allow()


def test_success_resets_failure_count() -> None:
    cb = breaker(FakeClock())
    cb.record_failure()
    cb.record_failure()
    cb.record_success()
    cb.record_failure()
    cb.record_failure()
    assert cb.state is CircuitState.CLOSED
    assert cb.consecutive_failures == 2


def test_half_open_allows_a_single_probe() -> None:
    clock = FakeClock()
    cb = breaker(clock, threshold=1, reset=30)
    cb.record_failure()
    clock.advance(29.9)
    assert cb.state is CircuitState.OPEN
    clock.advance(0.1)
    assert cb.state is CircuitState.HALF_OPEN
    assert cb.allow() is True
    assert cb.allow() is False  # probe already in flight


def test_probe_success_closes() -> None:
    clock = FakeClock()
    cb = breaker(clock, threshold=1)
    cb.record_failure()
    clock.advance(30)
    assert cb.allow()
    cb.record_success()
    assert cb.state is CircuitState.CLOSED
    assert cb.allow() and cb.allow()


def test_probe_failure_reopens_for_full_timeout() -> None:
    clock = FakeClock()
    cb = breaker(clock, threshold=1, reset=30)
    cb.record_failure()
    clock.advance(30)
    assert cb.allow()
    cb.record_failure()
    assert cb.state is CircuitState.OPEN
    clock.advance(29)
    assert cb.state is CircuitState.OPEN
    clock.advance(1)
    assert cb.state is CircuitState.HALF_OPEN


def test_failures_while_open_do_not_extend_timeout() -> None:
    clock = FakeClock()
    cb = breaker(clock, threshold=1, reset=30)
    cb.record_failure()
    clock.advance(20)
    cb.record_failure()  # a straggler from the same batch
    clock.advance(10)
    assert cb.state is CircuitState.HALF_OPEN


# --- Token bucket ------------------------------------------------------------------------------


async def test_bucket_allows_burst_then_throttles() -> None:
    clock = FakeClock()
    bucket = TokenBucket(rate=5, clock=clock)
    for _ in range(5):
        await bucket.acquire()
    assert clock.sleeps == []
    for _ in range(5):
        await bucket.acquire()
    assert sum(clock.sleeps) == pytest.approx(1.0)


async def test_bucket_refills_over_time() -> None:
    clock = FakeClock()
    bucket = TokenBucket(rate=2, capacity=2, clock=clock)
    await bucket.acquire()
    await bucket.acquire()
    clock.advance(1.0)
    await bucket.acquire()
    await bucket.acquire()
    assert clock.sleeps == []


async def test_bucket_concurrent_waiters_respect_rate() -> None:
    clock = FakeClock()
    bucket = TokenBucket(rate=10, capacity=1, clock=clock)
    await asyncio.gather(*(bucket.acquire() for _ in range(11)))
    assert sum(clock.sleeps) == pytest.approx(1.0)


def test_bucket_rejects_non_positive_rate() -> None:
    with pytest.raises(ValueError):
        TokenBucket(rate=0, clock=FakeClock())


# --- Config guard ------------------------------------------------------------------------------


def test_lease_must_exceed_provider_timeout() -> None:
    with pytest.raises(ValidationError, match="SENDING_LEASE_SECONDS"):
        Settings(_env_file=None, sending_lease_seconds=10, provider_timeout_seconds=10)
