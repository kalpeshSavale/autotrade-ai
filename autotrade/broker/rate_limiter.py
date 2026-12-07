"""Simple thread-safe rate limiter: at most `max_calls` per `period` seconds.

Angel One allows 3 historical-candle requests per second, so the candle
fetcher uses RateLimiter(3, 1.0). Clock and sleep can be swapped in tests.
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
