"""Exponential backoff with jitter for delivery retries."""

from __future__ import annotations

import random
from collections.abc import Callable

# 2**62 seconds is far beyond any sane max delay; capping the exponent avoids float overflow
# for absurd attempt counts.
_MAX_EXPONENT = 62


def backoff_delay(
    attempt: int,
    *,
    base: float,
    maximum: float,
    jitter_ratio: float = 0.0,
    rand: Callable[[], float] = random.random,
) -> float:
    """Seconds to wait before the next try, after ``attempt`` failed attempts (1-based).

    ``delay = min(base * 2**(attempt-1), maximum) * (1 ± jitter_ratio)``

    Jitter spreads retries out so a burst of failures (e.g. a provider blip) does not come back
    as a synchronised burst of retries.
    """
    if attempt < 1:
        raise ValueError("attempt must be >= 1")
    delay = min(base * 2.0 ** min(attempt - 1, _MAX_EXPONENT), maximum)
    if jitter_ratio:
        delay *= 1 + jitter_ratio * (2 * rand() - 1)
    return max(0.0, delay)
