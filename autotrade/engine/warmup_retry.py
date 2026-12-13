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
* Gentle mid-day catch-up (10 Dec 2026 fix): small gaps (a restart, a short
  feed drop) are ALSO filled here, one symbol at a time with a pause between
  requests, instead of a bulk download for all 50 symbols. Use add() with the
  gap's own load function. Until its gap is filled, a symbol takes no signals.
* While the rate-limit breaker is open (`paused()` is True) nothing is tried
  and no attempt is counted.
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
        paused: Callable[[], bool] | None = None,
        spacing_seconds: float = 0.0,
        sleep: Callable[[float], None] | None = None,
    ) -> None:
        self.load = load
        self.clock = clock
        self.first_wait, self.max_wait = waits
        self.stop_at = ensure_utc(stop_at) if stop_at else None
        self.paused = paused or (lambda: False)  # e.g. the rate-limit breaker is open
        self.spacing_seconds = spacing_seconds  # pause between two requests (gentle)
        now = ensure_utc(clock())
        self._todo: dict[str, Instrument] = {i.symbol: i for i in instruments}
        self._next_try: dict[str, datetime] = {s: now + timedelta(seconds=self.first_wait)
                                               for s in self._todo}
        self._attempts: dict[str, int] = dict.fromkeys(self._todo, 0)
        self._loads: dict[str, LoadFn] = {}  # symbol -> its own load (gap fills)
        self._unapplied: set[str] = set()  # downloaded, not yet handed to the engine
        self.last_error: dict[str, str] = {}
        self._failing_since: dict[str, datetime] = {}  # first failed retry of a symbol still not loaded
        self.ready: queue.Queue[tuple[str, pd.DataFrame, int, str]] = queue.Queue()
        self._stop = threading.Event()
        self._sleep = sleep or self._stop.wait
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._auto = False  # start() was called: add() makes sure the thread runs

    def add(self, instrument: Instrument, load: LoadFn | None = None, wait_seconds: float = 0.0) -> bool:
        """Queue one more symbol (e.g. a mid-day gap). False if it is already queued."""
        with self._lock:
            if instrument.symbol in self._todo or instrument.symbol in self._unapplied:
                return False
            self._todo[instrument.symbol] = instrument
            self._next_try[instrument.symbol] = ensure_utc(self.clock()) + timedelta(seconds=wait_seconds)
            self._attempts[instrument.symbol] = 0
            if load is not None:
                self._loads[instrument.symbol] = load
        if self._auto:
            self.start()
        return True

    def is_pending(self, symbol: str) -> bool:
        """True until the symbol's candles were handed to the engine (no signals before)."""
        with self._lock:
            return symbol in self._todo or symbol in self._unapplied

    def waiting_symbols(self) -> set[str]:
        with self._lock:
            return set(self._todo) | self._unapplied

    @property
    def pending(self) -> list[str]:
        with self._lock:
            return sorted(self._todo)

    def failing(self, min_attempts: int) -> list[str]:
        """Symbols still not loaded after at least `min_attempts` background retries."""
        with self._lock:
            todo = sorted(self._todo)
        return [s for s in todo if self._attempts.get(s, 0) >= min_attempts]

    def failing_since(self) -> dict[str, datetime]:
        """symbol -> when its first background retry failed (only symbols still not loaded)."""
        with self._lock:
            return {s: t for s, t in self._failing_since.items() if s in self._todo}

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
        for number, instrument in enumerate(due):
            if self._stop.is_set() or self.paused():
                break  # rate-limit pause: try again later, no attempt counted
            if number and self.spacing_seconds > 0:
                self._sleep(self.spacing_seconds)
            symbol = instrument.symbol
            self._attempts[symbol] += 1
            load = self._loads.get(symbol, self.load)
            try:
                frame = load(instrument, ensure_utc(self.clock()))
            except LiveTradingDisabledError:
                raise
            except Exception as exc:
                wait = min(self.first_wait * 2 ** self._attempts[symbol], self.max_wait)
                self._next_try[symbol] = ensure_utc(self.clock()) + timedelta(seconds=wait)
                self.last_error[symbol] = short_error(exc)
                with self._lock:
                    self._failing_since.setdefault(symbol, ensure_utc(self.clock()))
                logger.info("Warm-up retry %d for %s failed (%s); next try in %ds",
                            self._attempts[symbol], symbol, self.last_error[symbol], wait)
                continue
            kind = "gap" if symbol in self._loads else "warmup"
            with self._lock:  # still "waiting" (no signals) until apply_ready() used it
                self._todo.pop(symbol, None)
                self._loads.pop(symbol, None)
                self._failing_since.pop(symbol, None)
                self._unapplied.add(symbol)
            self.ready.put((symbol, frame, self._attempts[symbol], kind))
            done += 1
        return done

    def _loop(self) -> None:
        # Runs until stop() (or the market closes), so add() later in the day is picked up.
        while not self._stop.is_set():
            if self.stop_at is not None and ensure_utc(self.clock()) >= self.stop_at:
                self.run_once()  # clears what is left
                return
            try:
                self.run_once()
            except LiveTradingDisabledError:
                logger.error("Warm-up retry stopped by a safety error")
                return
            except Exception as exc:  # never let the thread die silently
                logger.warning("Warm-up retry loop error: %s", short_error(exc))
            self._stop.wait(1.0)

    def _has_work(self) -> bool:
        with self._lock:
            return bool(self._todo)

    def start(self) -> None:
        """Start the background thread (only needed once; it then serves add() too)."""
        self._auto = True
        if self._stop.is_set():
            return
        if self._thread is None or not self._thread.is_alive():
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
                symbol, frame, attempts, kind = self.ready.get_nowait()
            except queue.Empty:
                return applied
            total = engine.merge_history(symbol, frame)
            if not frame.empty:
                engine.repos.candles.upsert_dataframe(symbol, frame)
            with self._lock:
                self._unapplied.discard(symbol)
            if kind == "gap":
                logger.info("Gap filled for %s in the background: %d candle(s) downloaded, %d in history",
                            symbol, len(frame), total)
            else:
                reporter.info(f"Warm-up recovered for {symbol} after {attempts} background "
                              f"retr{'y' if attempts == 1 else 'ies'}: {total} candles", symbol=symbol)
            applied += 1
