"""Circuit breaker for Angel One's history (candle) API rate limit.

What happened on 10 Dec 2026: Angel One answered "Access denied because of
exceeding access rate" (and "AB1021: Too many requests"). Every symbol was then
retried 4 times with 5 s, 10 s and 20 s waits, so we kept knocking while the
block was on. Each restart did the same again, and the block lasted most of the
afternoon.

Now, the FIRST rate-limit answer trips this breaker:

  OPEN       ALL history requests (warm-up, catch-up, background retries, the
             options futures) are refused at once for HISTORY_RATE_LIMIT_PAUSE_SECONDS
             (default 3 minutes) without contacting Angel One. Callers get
             RateLimitPaused immediately (nobody waits, the main loop never blocks).
             More rate-limit answers while it is open do NOT extend the pause.
  RESUMING   after the pause, for HISTORY_RESUME_WINDOW_SECONDS, at most one
             request every HISTORY_RESUME_INTERVAL_SECONDS (slow start). A
             rate-limit answer now trips the breaker again (a new pause).
  CLOSED     normal (the usual per-second/per-minute limiter still applies).

The pause end is also written to a small file, so a restart during the pause
does not start knocking again. Live prices (websocket) and LTP are not affected.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path
from typing import Callable

logger = logging.getLogger(__name__)

DEFAULT_PAUSE_SECONDS = 180.0
DEFAULT_RESUME_INTERVAL = 3.0
DEFAULT_RESUME_WINDOW = 120.0


class RateLimitPaused(RuntimeError):
    """History requests are paused because Angel One said we were too fast."""


def is_rate_limit_error(exc: BaseException | str) -> bool:
    text = str(exc).lower()
    return ("access rate" in text or "rate limit" in text or "too many requests" in text
            or "ab1021" in text or isinstance(exc, RateLimitPaused))


class RateLimitBreaker:
    def __init__(
        self,
        pause_seconds: float = DEFAULT_PAUSE_SECONDS,
        resume_interval: float = DEFAULT_RESUME_INTERVAL,
        resume_window: float = DEFAULT_RESUME_WINDOW,
        state_file: Path | None = None,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.pause_seconds = pause_seconds
        self.resume_interval = resume_interval
        self.resume_window = resume_window
        self.state_file = state_file
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self.blocked_until = 0.0  # wall-clock seconds (time.time())
        self._last_request = 0.0
        self.trips = 0
        self.refused = 0  # requests refused while open
        self._load()

    # ------------------------------------------------------------ state

    def is_open(self) -> bool:
        return self._clock() < self.blocked_until

    def seconds_left(self) -> float:
        return max(self.blocked_until - self._clock(), 0.0)

    def _resuming(self, now: float) -> bool:
        return self.blocked_until > 0 and now < self.blocked_until + self.resume_window

    def trip(self, reason: str = "") -> bool:
        """Angel One said "too fast". Returns True if this started a NEW pause
        (False if a pause was already running: it is never extended)."""
        with self._lock:
            now = self._clock()
            if now < self.blocked_until:
                return False
            self.blocked_until = now + self.pause_seconds
            self.trips += 1
            self._save()
        logger.warning("Angel One history rate limit hit (%s): ALL history requests paused for %ds, "
                       "then resumed slowly", reason[:120] or "rate limit", int(self.pause_seconds))
        return True

    def before_request(self) -> None:
        """Call before every history request. Raises RateLimitPaused while open;
        spaces requests out while resuming."""
        with self._lock:
            now = self._clock()
            if now < self.blocked_until:
                self.refused += 1
                raise RateLimitPaused(f"history requests paused for another {int(self.blocked_until - now)}s "
                                      f"(Angel One rate limit)")
            if self._resuming(now) and self.resume_interval > 0:
                wait = self._last_request + self.resume_interval - now
                if wait > 0:
                    self._sleep(min(wait, self.resume_interval))
                    now = self._clock()
            self._last_request = now

    # ------------------------------------------------------------ file (survives a restart)

    def _load(self) -> None:
        if self.state_file is None or not self.state_file.exists():
            return
        try:
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
            self.blocked_until = float(data.get("blocked_until", 0.0))
        except (OSError, ValueError, TypeError):
            self.blocked_until = 0.0

    def _save(self) -> None:
        if self.state_file is None:
            return
        try:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            self.state_file.write_text(json.dumps({"blocked_until": self.blocked_until}), encoding="utf-8")
        except OSError as exc:
            logger.debug("Could not save the rate-limit pause: %s", exc)
