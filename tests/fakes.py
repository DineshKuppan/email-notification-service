"""Test doubles shared across unit and integration tests."""

from __future__ import annotations

import json
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from email_service.providers.base import OutgoingEmail, SendResult


class FakeClock:
    """Deterministic clock. ``sleep`` advances time instead of waiting."""

    def __init__(self, start: datetime | None = None) -> None:
        self._now = start or datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
        self._mono = 1_000.0
        self.sleeps: list[float] = []

    def now(self) -> datetime:
        return self._now

    def monotonic(self) -> float:
        return self._mono

    def advance(self, seconds: float) -> None:
        self._now += timedelta(seconds=seconds)
        self._mono += seconds

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.advance(seconds)


class MockSender:
    """Records sent mail. Per-address outcomes can be scripted; ``fail_all`` simulates an outage.

    ``script("a@x.com", TransientProviderError("busy"), None)`` makes the first send to that
    address fail and the second succeed (``None`` means success). After the script runs out,
    sends succeed.
    """

    name = "mock"

    def __init__(self) -> None:
        self.sent: list[OutgoingEmail] = []
        self.attempts: Counter[str] = Counter()
        self.outage: Exception | None = None
        self.closed = False
        self._script: dict[str, list[Exception | None]] = {}

    def script(self, address: str, *outcomes: Exception | None) -> None:
        self._script[address] = list(outcomes)

    def fail_all(self, exc: Exception | None) -> None:
        self.outage = exc

    @property
    def sent_to(self) -> list[str]:
        return [e.to for e in self.sent]

    async def send(self, email: OutgoingEmail) -> SendResult:
        self.attempts[email.to] += 1
        if self.outage is not None:
            raise self.outage
        queue = self._script.get(email.to)
        if queue:
            outcome = queue.pop(0)
            if outcome is not None:
                raise outcome
        self.sent.append(email)
        return SendResult(provider_message_id=f"mock-{len(self.sent)}")

    async def close(self) -> None:
        self.closed = True


class FakeWebhook:
    """httpx transport standing in for the client's webhook endpoint.

    ``responses`` is consumed in order: an int is an HTTP status, an exception is raised as a
    network error. When exhausted, every call returns 200.
    """

    def __init__(self, *responses: int | Exception) -> None:
        self.requests: list[httpx.Request] = []
        self._responses = list(responses)
        self.transport = httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        outcome = self._responses.pop(0) if self._responses else 200
        if isinstance(outcome, Exception):
            raise outcome
        return httpx.Response(outcome)

    def json(self, index: int = -1) -> Any:
        return json.loads(self.requests[index].content)
