"""Options start-up: a temporary Angel One rate-limit pause must NEVER switch a track off.

What happened on 11 Dec 2026 at 09:09: the futures warm-up of options_c and
options_c3 hit the rate-limit circuit breaker ("history requests paused for
another 10s"). The start-up treated that like a real error and both tracks
stayed off for the whole day.

Now:

* RateLimitWait: during track start-up a rate-limit / breaker error is
  TRANSIENT. We wait until the pause is over and try again, for at most
  10 minutes (after that the track starts anyway and keeps loading in the
  background). A console line is printed for every wait and ONE Telegram message
  "Options warm-up waiting for Angel One rate limit" is sent (one per start,
  shared by all options tracks). Any OTHER error is passed on unchanged (a real
  error may still stop the track).
* BackgroundGapFill: if MongoDB already has enough futures candles, the track
  starts at once and the missing candles are downloaded on a background thread.
  The thread ONLY downloads; the track merges the candles on the main loop
  (OptionsTrack.step), so its history is never touched from two threads. Until
  the gap is filled the track takes no new entries.
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta
from typing import Any, Callable, TypeVar

import pandas as pd

from autotrade.broker.rate_limit_breaker import is_rate_limit_error
from autotrade.errors import LiveTradingDisabledError
from autotrade.log_redaction import short_error
from autotrade.timeutils import ensure_utc, utc_now

logger = logging.getLogger(__name__)

T = TypeVar("T")

MAX_WAIT_SECONDS = 600.0  # 10 minutes
MIN_WAIT_SECONDS = 5.0  # if the breaker can't tell us how long the pause lasts
CHUNK_SECONDS = 5.0  # sleep in small pieces so a stop request is seen quickly
ALERT_TITLE = "Options warm-up waiting for Angel One rate limit"


class RateLimitTimeout(RuntimeError):
    """Still rate-limited after the longest wait (the track starts anyway, see setup.py)."""


class RateLimitWait:
    """Retry a start-up step while Angel One's history rate limit is on (max 10 minutes)."""

    def __init__(
        self,
        say: Callable[[str], None] = print,
        alert: Callable[[str, list[str]], Any] | None = None,
        check: Callable[[], None] | None = None,
        max_wait_seconds: float = MAX_WAIT_SECONDS,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.say = say  # one console line per wait
        self.alert = alert  # Telegram (sent once)
        self.check = check or (lambda: None)  # e.g. raises StopRequested
        self.max_wait_seconds = max_wait_seconds
        self._sleep = sleep
        self._clock = clock
        self.alerted = False
        self.waits = 0

    def run(self, step: Callable[[], T], label: str, seconds_left: Callable[[], float] | None = None) -> T:
        deadline: float | None = None
        while True:
            try:
                return step()
            except LiveTradingDisabledError:
                raise  # safety errors are never retried
            except Exception as exc:
                if not is_rate_limit_error(exc):
                    raise  # a REAL error
                now = self._clock()
                deadline = now + self.max_wait_seconds if deadline is None else deadline
                if now >= deadline:
                    raise RateLimitTimeout(
                        f"Angel One rate limit still on after {int(self.max_wait_seconds // 60)} minutes "
                        f"of waiting ({short_error(exc)})") from exc
                left = seconds_left() if seconds_left is not None else 0.0
                wait = min(max(left + 1.0, MIN_WAIT_SECONDS), deadline - now)
                self.waits += 1
                self.say(f"{label} warm-up: Angel One rate limit is on; waiting {int(wait)}s, "
                         f"then trying again (gives up after {int(self.max_wait_seconds // 60)} min)")
                self._send_alert_once(label, exc)
                self._wait(wait)

    def _send_alert_once(self, label: str, exc: BaseException) -> None:
        if self.alerted or self.alert is None:
            return
        self.alerted = True
        try:
            self.alert(ALERT_TITLE, [f"First track waiting: {label}", f"Reason: {short_error(exc)}",
                                     "The track starts as soon as the pause is over "
                                     f"(waits at most {int(self.max_wait_seconds // 60)} minutes). "
                                     "It is NOT switched off."])
        except Exception as exc2:  # noqa: BLE001 - an alert must never stop the start-up
            logger.warning("Rate-limit wait alert failed: %s", short_error(exc2))

    def _wait(self, seconds: float) -> None:
        end = self._clock() + seconds
        while True:
            self.check()
            left = end - self._clock()
            if left <= 0:
                return
            self._sleep(min(left, CHUNK_SECONDS))


LoadFn = Callable[[datetime], pd.DataFrame]


class BackgroundGapFill:
    """Download the missing futures candles on a thread; the track picks them up with take()."""

    def __init__(
        self,
        load: LoadFn,
        gap_from: datetime,
        stop_at: datetime | None = None,
        seconds_left: Callable[[], float] | None = None,
        clock: Callable[[], datetime] = utc_now,
        waits: tuple[float, float] = (30.0, 300.0),
    ) -> None:
        self.load = load
        self.gap_from = ensure_utc(gap_from)
        self.stop_at = ensure_utc(stop_at) if stop_at else None
        self.seconds_left = seconds_left or (lambda: 0.0)  # the rate-limit pause still to run
        self.clock = clock
        self.first_wait, self.max_wait = waits
        self.attempts = 0
        self.last_error: str | None = None
        self.gave_up = False
        self._result: pd.DataFrame | None = None
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def try_once(self) -> float | None:
        """One download attempt. Returns None when done, else the seconds to wait."""
        if self.stop_at is not None and ensure_utc(self.clock()) >= self.stop_at:
            self.gave_up = True
            return None
        self.attempts += 1
        try:
            frame = self.load(ensure_utc(self.clock()))
        except LiveTradingDisabledError:
            self.gave_up = True
            raise
        except Exception as exc:
            self.last_error = short_error(exc)
            if is_rate_limit_error(exc):
                wait = max(self.seconds_left() + 1.0, MIN_WAIT_SECONDS)
            else:
                wait = min(self.first_wait * 2 ** (self.attempts - 1), self.max_wait)
            logger.info("Options futures gap fill attempt %d failed (%s); next try in %ds",
                        self.attempts, self.last_error, int(wait))
            return wait
        with self._lock:
            self._result = frame
        return None

    def take(self) -> pd.DataFrame | None:
        """The downloaded candles, once (main loop only)."""
        with self._lock:
            frame, self._result = self._result, None
        return frame

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                wait = self.try_once()
            except LiveTradingDisabledError:
                logger.error("Options futures gap fill stopped by a safety error")
                return
            if wait is None:
                return
            self._stop.wait(wait)

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="options-gap-fill", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)


def gap_load(fetcher: Any, instrument: Any, gap_from: datetime,
             interval_minutes: int = 5) -> LoadFn:
    """Download [gap_from, now] and keep only CLOSED candles."""
    def load(now: datetime) -> pd.DataFrame:
        frame = fetcher.fetch(instrument, gap_from, now, "FIVE_MINUTE")
        if frame.empty:
            return frame
        closed = frame["timestamp"] + timedelta(minutes=interval_minutes) <= pd.Timestamp(ensure_utc(now))
        return frame[closed].reset_index(drop=True)

    return load
