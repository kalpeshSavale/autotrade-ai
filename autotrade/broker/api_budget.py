"""ONE request budget for every Angel One API call the trader makes.

Before (11 Dec 2026), every part of the trader limited itself separately: the
candle fetcher had its own limiter, and the options tracks' index-LTP fallback
had none. Several callers together still went over Angel One's limits
("Access denied because of exceeding access rate", 73 times that day).

Now ReadOnlyGateway asks this budget before EVERY network call:
* per endpoint (candles, LTP, market data, login, ...), and
* in total for the whole program,
calls are spaced out so no window is exceeded. A call that would have to wait
longer than `max_wait` seconds fails with ApiBudgetExceeded instead (callers
already treat that like any other temporary error).

It also COUNTS every call per endpoint and per caller ("who is using the
budget"). The counts are written to the log every 15 minutes and at the end:
    Angel One API usage (since start): candles: 212 [warmup-retry 120, main 92] ...

The trader installs one budget at start-up (install_budget). Without one (tests,
setup scripts) the gateway works as before.
"""

from __future__ import annotations

import contextlib
import contextvars
import logging
import threading
import time
from collections import Counter, deque
from typing import Callable, Iterator

logger = logging.getLogger(__name__)

# SDK method -> endpoint name used in the budget and the counts.
ENDPOINTS: dict[str, str] = {
    "generateSession": "login", "getCandleData": "candles", "ltpData": "ltp",
    "getMarketData": "market_data", "searchScrip": "search", "terminateSession": "logout",
}
# (max calls, seconds) windows, below Angel One's published limits.
ENDPOINT_LIMITS: dict[str, list[tuple[int, float]]] = {
    "candles": [(2, 1.0), (90, 60.0)],  # replaced by the HISTORY_REQUESTS_* settings
    "ltp": [(5, 1.0), (200, 60.0)],
    "market_data": [(1, 1.0), (50, 60.0)],
    "login": [(1, 1.0), (5, 60.0)],
    "search": [(1, 1.0), (30, 60.0)],
    "logout": [(1, 1.0)],
}
TOTAL_LIMITS: list[tuple[int, float]] = [(6, 1.0), (250, 60.0)]
DEFAULT_MAX_WAIT = 30.0
LOG_EVERY = 15 * 60.0

_caller: contextvars.ContextVar[str | None] = contextvars.ContextVar("api_caller", default=None)


class ApiBudgetExceeded(RuntimeError):
    """The shared Angel One request budget had no room within the allowed wait."""


@contextlib.contextmanager
def calling_as(name: str) -> Iterator[None]:
    """Name the caller of the API calls made inside this block (for the counts)."""
    token = _caller.set(name)
    try:
        yield
    finally:
        _caller.reset(token)


def current_caller() -> str:
    name = _caller.get()
    if name:
        return name
    thread = threading.current_thread().name
    return "main" if thread == "MainThread" else thread


class _Windows:
    def __init__(self, limits: list[tuple[int, float]]) -> None:
        self.limits = sorted(limits, key=lambda item: item[1])
        self.calls: deque[float] = deque()

    def wait_needed(self, now: float) -> float:
        longest = self.limits[-1][1]
        while self.calls and now - self.calls[0] >= longest:
            self.calls.popleft()
        wait = 0.0
        for max_calls, period in self.limits:
            recent = [t for t in self.calls if now - t < period]
            if len(recent) >= max_calls:
                wait = max(wait, period - (now - recent[len(recent) - max_calls]))
        return wait


class ApiBudget:
    def __init__(
        self,
        endpoint_limits: dict[str, list[tuple[int, float]]] | None = None,
        total_limits: list[tuple[int, float]] | None = None,
        max_wait: float = DEFAULT_MAX_WAIT,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        log_every: float = LOG_EVERY,
    ) -> None:
        limits = {**ENDPOINT_LIMITS, **(endpoint_limits or {})}
        self._endpoints = {name: _Windows(windows) for name, windows in limits.items()}
        self._total = _Windows(total_limits or TOTAL_LIMITS)
        self.max_wait = max_wait
        self.clock = clock
        self.sleep = sleep
        self.log_every = log_every
        self.counts: Counter[tuple[str, str]] = Counter()
        self.waited: Counter[str] = Counter()  # calls that had to wait, per endpoint
        self.refused: Counter[str] = Counter()  # calls refused (no room within max_wait)
        self._lock = threading.Lock()
        self._last_log = clock()

    @classmethod
    def from_settings(cls, settings: object) -> "ApiBudget":
        per_second = int(getattr(settings, "history_requests_per_second", 2))
        per_minute = int(getattr(settings, "history_requests_per_minute", 90))
        return cls({"candles": [(per_second, 1.0), (per_minute, 60.0)]})

    def acquire(self, sdk_method: str, caller: str | None = None) -> None:
        """Wait (at most max_wait seconds) until the call fits every window, then count it."""
        endpoint = ENDPOINTS.get(sdk_method, sdk_method)
        caller = caller or current_caller()
        windows = self._endpoints.get(endpoint)
        started = self.clock()
        waited = False
        while True:
            with self._lock:
                now = self.clock()
                wait = max(self._total.wait_needed(now), windows.wait_needed(now) if windows else 0.0)
                if wait <= 0:
                    self._total.calls.append(now)
                    if windows is not None:
                        windows.calls.append(now)
                    self.counts[(endpoint, caller)] += 1
                    if waited:
                        self.waited[endpoint] += 1
                    break
                if now - started + wait > self.max_wait:
                    self.refused[endpoint] += 1
                    raise ApiBudgetExceeded(f"Angel One request budget full for {endpoint} "
                                            f"(caller {caller}); try again later")
            waited = True
            self.sleep(min(wait, 0.25))
        self._maybe_log()

    # ------------------------------------------------------------ reporting

    def by_endpoint(self) -> dict[str, Counter[str]]:
        with self._lock:
            result: dict[str, Counter[str]] = {}
            for (endpoint, caller), n in self.counts.items():
                result.setdefault(endpoint, Counter())[caller] += n
            return result

    def summary(self) -> str:
        parts = []
        for endpoint, callers in sorted(self.by_endpoint().items(), key=lambda kv: -sum(kv[1].values())):
            top = ", ".join(f"{c} {n}" for c, n in callers.most_common())
            extra = ""
            if self.waited[endpoint] or self.refused[endpoint]:
                extra = f" (waited {self.waited[endpoint]}, refused {self.refused[endpoint]})"
            parts.append(f"{endpoint}: {sum(callers.values())} [{top}]{extra}")
        return "Angel One API usage (since start): " + ("; ".join(parts) if parts else "no calls")

    def log_summary(self) -> None:
        logger.info("%s", self.summary())

    def _maybe_log(self) -> None:
        now = self.clock()
        if now - self._last_log >= self.log_every:
            self._last_log = now
            self.log_summary()


_installed: ApiBudget | None = None


def install_budget(budget: ApiBudget | None) -> None:
    """Make `budget` THE budget for every ReadOnlyGateway in this program (None: none)."""
    global _installed
    _installed = budget


def installed_budget() -> ApiBudget | None:
    return _installed
