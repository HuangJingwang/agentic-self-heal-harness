"""Deterministic token-bucket rate limiter."""

from __future__ import annotations

import time
from typing import Callable


class TokenBucketRateLimiter:
    """Simple monotonic-clock token bucket suitable for API quota enforcement."""

    def __init__(
        self,
        capacity: float,
        refill_per_sec: float,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if capacity <= 0:
            raise ValueError("capacity must be positive")
        if refill_per_sec < 0:
            raise ValueError("refill_per_sec must be non-negative")
        self.capacity = float(capacity)
        self.refill_per_sec = float(refill_per_sec)
        self._clock = clock
        self.tokens = float(capacity)
        self._last_ts = float(self._clock())

    def _refill(self) -> None:
        now = float(self._clock())
        elapsed = max(0.0, now - self._last_ts)
        self._last_ts = now
        self.tokens = min(self.capacity, self.tokens + elapsed * self.refill_per_sec)

    def allow(self, cost: float = 1.0) -> bool:
        if cost <= 0:
            raise ValueError("cost must be positive")
        self._refill()
        if self.tokens >= cost:
            self.tokens -= cost
            return True
        return False

    def remaining(self) -> float:
        self._refill()
        return round(self.tokens, 4)
