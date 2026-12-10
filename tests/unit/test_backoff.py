from __future__ import annotations

import pytest

from email_service.worker.backoff import backoff_delay


@pytest.mark.parametrize(
    ("attempt", "expected"),
    [(1, 2), (2, 4), (3, 8), (4, 16), (8, 256), (9, 300), (20, 300), (10_000, 300)],
)
def test_doubles_then_caps(attempt: int, expected: float) -> None:
    assert backoff_delay(attempt, base=2, maximum=300) == expected


@pytest.mark.parametrize(("rand", "expected"), [(0.0, 8.0), (0.5, 10.0), (1.0, 12.0)])
def test_jitter_bounds(rand: float, expected: float) -> None:
    # attempt 3 -> 10s nominal; jitter 20% -> [8, 12]
    delay = backoff_delay(3, base=2.5, maximum=300, jitter_ratio=0.2, rand=lambda: rand)
    assert delay == pytest.approx(expected)


def test_jitter_applies_after_cap() -> None:
    delay = backoff_delay(50, base=2, maximum=100, jitter_ratio=0.1, rand=lambda: 1.0)
    assert delay == pytest.approx(110)


def test_full_jitter_never_negative() -> None:
    assert backoff_delay(1, base=1, maximum=10, jitter_ratio=1.0, rand=lambda: 0.0) == 0.0


def test_attempt_must_be_positive() -> None:
    with pytest.raises(ValueError):
        backoff_delay(0, base=1, maximum=10)
