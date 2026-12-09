"""Thread-safe rate limiters.

* RateLimiter(max_calls, period): at most `max_calls` per `period` seconds.
* MultiWindowRateLimiter([(2, 1.0), (90, 60.0)]): ALL windows at once, e.g.
  at most 2 per second AND at most 90 per minute.

Angel One limits historical-candle requests per second AND per minute. In the
first live session we hit "Access denied because of exceeding access rate"
with a per-second limit only, so the candle fetcher now uses both, with a
safety margin below Angel One's published limits. Clock and sleep can be
swapped in tests.
"""

import threading
import time
from collections import deque
from typing import Callable

_EPSILON = 1e-6  # seconds


class RateLimiter:
    def __init__(
        self,
        max_calls: int = 3,
        period: float = 1.0,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if max_calls < 1 or period <= 0:
            raise ValueError("max_calls must be >= 1 and period > 0")
        self.max_calls = max_calls
        self.period = period
        self._clock = clock
        self._sleep = sleep
        self._calls: deque[float] = deque()
        self._lock = threading.Lock()

    def acquire(self) -> None:
        """Block until another call is allowed, then record it."""
        with self._lock:
            while True:
                now = self._clock()
                while self._calls and now - self._calls[0] >= self.period:
                    self._calls.popleft()
                if len(self._calls) < self.max_calls:
                    self._calls.append(now)
                    return
                # Minimum wait stops float rounding (0.9999999 < 1.0) from
                # causing endless near-zero sleeps.
                self._sleep(max(self.period - (now - self._calls[0]), _EPSILON))


class MultiWindowRateLimiter:
    """Allow a call only when EVERY (max_calls, period) window has room."""

    def __init__(
        self,
        limits: list[tuple[int, float]],
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if not limits or any(n < 1 or p <= 0 for n, p in limits):
            raise ValueError("each limit needs max_calls >= 1 and period > 0")
        self.limits = sorted(limits, key=lambda item: item[1])
        self._longest = self.limits[-1][1]
        self._clock = clock
        self._sleep = sleep
        self._calls: deque[float] = deque()
        self._lock = threading.Lock()

    def wait_needed(self, now: float) -> float:
        """Seconds to wait before the next call is allowed (0 if allowed now)."""
        while self._calls and now - self._calls[0] >= self._longest:
            self._calls.popleft()
        wait = 0.0
        for max_calls, period in self.limits:
            recent = [t for t in self._calls if now - t < period]
            if len(recent) >= max_calls:
                # The oldest call that must drop out of this window first.
                oldest = recent[len(recent) - max_calls]
                wait = max(wait, period - (now - oldest))
        return wait

    def acquire(self) -> None:
        with self._lock:
            while True:
                now = self._clock()
                wait = self.wait_needed(now)
                if wait <= 0:
                    self._calls.append(now)
                    return
                self._sleep(max(wait, _EPSILON))
