"""Keep retrying warm-up for symbols that failed at start-up, in the background.

In the first live session, Angel One answered "exceeding access rate" for
several symbols during warm-up and the trader gave up on them for the whole
day. Now:

* A background thread retries each failed symbol with growing waits
  (30 s, 60 s, 120 s ... at most 5 minutes) until it works or the market closes.
  It uses the SAME rate-limited fetcher as everything else, so it never
  pushes us over Angel One's limits.
* The thread ONLY downloads. The main loop calls apply_ready() to hand the
  candles to the engine and save them to MongoDB, so the engine is never
  touched from two threads at once.
"""

from __future__ import annotations

import logging
import queue
import threading
from datetime import datetime, timedelta
from typing import Any, Callable

import pandas as pd

from autotrade.broker.instruments import Instrument
from autotrade.engine.reporter import EventReporter
from autotrade.errors import LiveTradingDisabledError
from autotrade.log_redaction import short_error
from autotrade.timeutils import ensure_utc, utc_now

logger = logging.getLogger(__name__)

LoadFn = Callable[[Instrument, datetime], pd.DataFrame]


class WarmupRetrier:
    def __init__(
        self,
        instruments: list[Instrument],
        load: LoadFn,
        clock: Callable[[], datetime] = utc_now,
        waits: tuple[float, float] = (30.0, 300.0),
        stop_at: datetime | None = None,
    ) -> None:
        self.load = load
        self.clock = clock
        self.first_wait, self.max_wait = waits
        self.stop_at = ensure_utc(stop_at) if stop_at else None
        now = ensure_utc(clock())
        self._todo: dict[str, Instrument] = {i.symbol: i for i in instruments}
        self._next_try: dict[str, datetime] = {s: now + timedelta(seconds=self.first_wait)
                                               for s in self._todo}
        self._attempts: dict[str, int] = dict.fromkeys(self._todo, 0)
        self.last_error: dict[str, str] = {}
        self.ready: queue.Queue[tuple[str, pd.DataFrame, int]] = queue.Queue()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    @property
    def pending(self) -> list[str]:
        with self._lock:
            return sorted(self._todo)

    def failing(self, min_attempts: int) -> list[str]:
        """Symbols still not loaded after at least `min_attempts` background retries."""
        with self._lock:
            todo = sorted(self._todo)
        return [s for s in todo if self._attempts.get(s, 0) >= min_attempts]

    # ------------------------------------------------------------ background side

    def run_once(self) -> int:
        """Try every symbol whose retry time has come. Returns how many succeeded."""
        now = ensure_utc(self.clock())
        if self.stop_at is not None and now >= self.stop_at:
            with self._lock:
                self._todo.clear()
            return 0
        with self._lock:
            due = [i for s, i in self._todo.items() if self._next_try[s] <= now]
        done = 0
        for instrument in due:
            if self._stop.is_set():
                break
            symbol = instrument.symbol
            self._attempts[symbol] += 1
            try:
                frame = self.load(instrument, ensure_utc(self.clock()))
            except LiveTradingDisabledError:
                raise
            except Exception as exc:
                wait = min(self.first_wait * 2 ** self._attempts[symbol], self.max_wait)
                self._next_try[symbol] = ensure_utc(self.clock()) + timedelta(seconds=wait)
                self.last_error[symbol] = short_error(exc)
                logger.info("Warm-up retry %d for %s failed (%s); next try in %ds",
                            self._attempts[symbol], symbol, self.last_error[symbol], wait)
                continue
            with self._lock:
                self._todo.pop(symbol, None)
            self.ready.put((symbol, frame, self._attempts[symbol]))
            done += 1
        return done

    def _loop(self) -> None:
        while not self._stop.is_set() and self.pending:
            try:
                self.run_once()
            except LiveTradingDisabledError:
                logger.error("Warm-up retry stopped by a safety error")
                return
            except Exception as exc:  # never let the thread die silently
                logger.warning("Warm-up retry loop error: %s", short_error(exc))
            self._stop.wait(1.0)

    def start(self) -> None:
        if self._thread is None and self.pending:
            self._thread = threading.Thread(target=self._loop, name="warmup-retry", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)

    # ------------------------------------------------------------ main-loop side

    def apply_ready(self, engine: Any, reporter: EventReporter) -> int:
        """Give finished downloads to the engine (call from the main loop only)."""
        applied = 0
        while True:
            try:
                symbol, frame, attempts = self.ready.get_nowait()
            except queue.Empty:
                return applied
            total = engine.merge_history(symbol, frame)
            if not frame.empty:
                engine.repos.candles.upsert_dataframe(symbol, frame)
            reporter.info(f"Warm-up recovered for {symbol} after {attempts} background "
                          f"retr{'y' if attempts == 1 else 'ies'}: {total} candles", symbol=symbol)
            applied += 1
