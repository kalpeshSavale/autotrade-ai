"""The trading engine: connects strategy -> risk manager -> paper executor.

What happens when a batch of 5-minute candles closes (e.g. at 10:35 for the
10:30-10:35 candles):

  1. CHECK EXITS   LIVE: stop-loss/target are checked on EVERY tick (see
                   on_tick) and exit at once, at the tick's time and price.
                   The candle's high/low is only used when no ticks covered
                   that candle (backtests, or the feed was down).
                   Then kill switches and the 15:15 square-off are checked.
  2. SIGNALS       The strategy looks at each symbol's candle history (warm-up
                   days + today) and may produce a signal on the candle that
                   just closed. Every signal is saved to MongoDB.
  3. OPEN          Each signal is passed to the paper executor. It fills at the
                   first live price at or after the candle close (never at the
                   signal candle's own prices). The risk manager may refuse it
                   (time window, limits, kill switch); the reason is printed.

At 15:15 IST everything is squared off. Live ticks in between update the
latest prices, exit open positions at stop-loss/target, and fill an entry
that is waiting for its first price.

The engine never talks to the broker. It only reads candles/ticks it is given.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any, Iterable

import pandas as pd

from autotrade.broker.rest_ltp import REST_SOURCE
from autotrade.config import Settings
from autotrade.data.candle_aggregator import QuoteTick
from autotrade.data.candles import CANDLE_COLUMNS, empty_candle_frame
from autotrade.db.guard import DatabaseUnavailable
from autotrade.db.models import EQUITY_TRACK, Candle, DailySummary
from autotrade.db.repositories import Repositories
from autotrade.engine.diagnostics import BatchDiagnostics
from autotrade.engine.market_hours import ist_datetime
from autotrade.engine.reporter import EventReporter, plural
from autotrade.engine.state_recovery import RecoveryReport, recover_state
from autotrade.execution.paper_executor import PaperExecutor
from autotrade.journal.recorder import TradeJournal
from autotrade.risk.risk_manager import FEED_DOWN_REASON
from autotrade.strategy.base import Strategy
from autotrade.strategy.near_miss import in_window, near_miss_texts
from autotrade.timeutils import ensure_utc, ist_today

logger = logging.getLogger(__name__)

# Keep about a week of 5-minute candles per symbol in memory (75 per day).
DEFAULT_HISTORY_BARS = 600
# If no candle batch triggers the 15:15 square-off (e.g. the feed is down),
# the clock does it this many seconds later at the latest known prices.
SQUARE_OFF_FALLBACK_SECONDS = 30


class TradingEngine:
    def __init__(
        self,
        settings: Settings,
        repos: Repositories,
        strategy: Strategy,
        executor: PaperExecutor,
        reporter: EventReporter,
        interval_minutes: int = 5,
        history_bars: int = DEFAULT_HISTORY_BARS,
    ) -> None:
        self.settings = settings
        self.repos = repos
        self.strategy = strategy
        self.executor = executor
        self.reporter = reporter
        self.interval = timedelta(minutes=interval_minutes)
        self.history_bars = history_bars
        self._history: dict[str, pd.DataFrame] = {}
        self._last_tick: dict[str, QuoteTick] = {}
        self.candles_processed = 0
        self.signals_today = 0
        # Trade journal: every signal's outcome and per-batch stats. The runner
        # replaces this with one that knows the run and strategy version.
        self.journal = TradeJournal(repos)
        executor.listener = self._on_execution_event

    # ------------------------------------------------------------ start-up

    def start(self, now: datetime) -> RecoveryReport:
        """Restart safety: reload today's open positions, trade count and P&L."""
        listener, self.executor.listener = self.executor.listener, None  # quiet during recovery
        try:
            report = recover_state(self.executor, self.repos, now)
        finally:
            self.executor.listener = listener
        r = self.reporter
        if report.restored:
            r.info(f"Restart: reloaded {plural(len(report.restored), 'open paper position')} "
                   f"from MongoDB: {', '.join(report.restored)}", symbols=report.restored)
            for position in self.executor.open_positions.values():
                r.info(f"{' ' * 8}{position.direction} {position.symbol} x{position.quantity} "
                       f"@ {position.entry_price:.2f} (stop-loss {position.stop_loss:.2f}, "
                       f"target {position.target:.2f})", symbol=position.symbol)
        if report.stale_closed:
            r.warning(f"closed {plural(len(report.stale_closed), 'paper position')} left open from a "
                      f"PREVIOUS day at their last known price: {', '.join(report.stale_closed)}",
                      symbols=report.stale_closed)
        if report.flagged:
            r.warning(f"positions marked open without an entry order were flagged and closed: "
                      f"{', '.join(report.flagged)}", symbols=report.flagged)
        if report.trades_today or report.realised_pnl_today:
            r.info(f"Today so far: {plural(report.trades_today, 'entry', 'entries')}, booked P&L "
                   f"Rs {report.realised_pnl_today:+,.2f} after charges")
        return report

    def load_history(self, symbol: str, frame: pd.DataFrame) -> int:
        """Warm-up: give the engine past candles (columns: timestamp, open, high, low, close, volume)."""
        frame = frame[CANDLE_COLUMNS].copy()
        frame["timestamp"] = pd.to_datetime(frame["timestamp"], utc=True)
        self._history[symbol] = self._tidy(frame)
        return len(self._history[symbol])

    def merge_history(self, symbol: str, frame: pd.DataFrame) -> int:
        """Add past candles (e.g. a late warm-up) WITHOUT losing live candles we
        already have. Where both have the same time, `frame` wins."""
        frame = frame[CANDLE_COLUMNS].copy()
        frame["timestamp"] = pd.to_datetime(frame["timestamp"], utc=True)
        old = self._history.get(symbol)
        merged = frame if old is None or old.empty else pd.concat([old, frame], ignore_index=True)
        self._history[symbol] = self._tidy(merged)
        return len(self._history[symbol])

    def add_history(self, candles: Iterable[Candle]) -> None:
        """Add candles without evaluating signals (used to fill gaps after a restart)."""
        candles = list(candles)
        if candles:
            self.repos.candles.upsert_many(candles)
            self._append(candles)

    def history(self, symbol: str) -> pd.DataFrame:
        return self._history.get(symbol, empty_candle_frame()).copy()

    def last_history_time(self, symbol: str) -> datetime | None:
        frame = self._history.get(symbol)
        if frame is None or frame.empty:
            return None
        return ensure_utc(pd.Timestamp(frame["timestamp"].iloc[-1]).to_pydatetime())

    # ------------------------------------------------------------ live data

    def on_tick(self, tick: QuoteTick) -> None:
        """Every live price: remember it; exit an open position whose stop-loss or
        target is reached (right now, at this tick); fill a waiting entry."""
        self._last_tick[tick.symbol] = tick
        ex = self.executor
        if tick.symbol in ex.open_positions or tick.symbol in ex.pending_entries:
            had_positions = bool(ex.open_positions)
            ex.on_tick(tick.symbol, tick.price, tick.timestamp, check_kill_switch=False)
            if had_positions and not ex.open_positions and ex.risk.is_square_off_time(tick.timestamp):
                self.reporter.info(f"{' ' * 8}Square-off {self.settings.square_off_time:%H:%M} IST: "
                                   f"all paper positions closed")

    def on_rest_price(self, symbol: str, price: float, at: datetime) -> None:
        """A REST price while the websocket feed is down (engine/rest_exits.py): exits
        of open positions only (stop-loss, target, square-off), marked "REST fallback".
        It is NOT stored as a tick, so it never fills an entry."""
        ex = self.executor
        if symbol not in ex.open_positions:
            return
        had_positions = bool(ex.open_positions)
        ex.check_exit_price(symbol, price, at, REST_SOURCE)
        if had_positions and not ex.open_positions and ex.risk.is_square_off_time(at):
            self.reporter.info(f"{' ' * 8}Square-off {self.settings.square_off_time:%H:%M} IST: "
                               f"all paper positions closed")

    def _ticks_covered(self, candle: Candle) -> bool:
        """True if live ticks for this symbol arrived during/after this candle,
        so its stop-loss/target were already checked tick by tick."""
        tick = self._last_tick.get(candle.symbol)
        return tick is not None and ensure_utc(tick.timestamp) >= candle.timestamp

    def on_candle_batch(self, candles: list[Candle], skip_signals: Iterable[str] = ()) -> int:
        """Process closed candles. `skip_signals`: symbols whose candle is
        incomplete, so no signal should be taken from it. Returns signals found."""
        by_start: dict[datetime, list[Candle]] = defaultdict(list)
        for candle in candles:
            by_start[candle.timestamp].append(candle)
        skip = set(skip_signals)
        return sum(self._process_batch(start, sorted(group, key=lambda c: c.symbol), skip)
                   for start, group in sorted(by_start.items()))

    def on_clock(self, now: datetime) -> None:
        """Called every second or so. Fallback square-off if no batch did it."""
        now = ensure_utc(now)
        deadline = ist_datetime(ist_today(now), self.settings.square_off_time)
        if now < deadline + timedelta(seconds=SQUARE_OFF_FALLBACK_SECONDS):
            return
        if self.executor.open_positions or self.executor.pending_entries:
            self.reporter.info(f"Square-off time: closing "
                               f"{plural(len(self.executor.open_positions), 'paper position')} "
                               f"at the latest prices")
            self.executor.square_off_all(now, "SQUARE_OFF")

    def check_kill_switch(self, now: datetime) -> None:
        """Manual / daily-loss kill switch check (reads MongoDB, so call it every ~30 s).
        Square-off is NOT done here: the 15:10 candle's stop-loss/target check must
        happen first, in the 15:15 batch (or the on_clock fallback)."""
        self.executor.check_global_exits(now, include_square_off=False)

    # ------------------------------------------------------------ internals

    def _process_batch(self, start: datetime, candles: list[Candle], skip: set[str]) -> int:
        end = start + self.interval
        ex = self.executor
        self.reporter.begin_batch()
        signals = []
        diagnostics = BatchDiagnostics()
        near_misses: list[str] = []  # log only, see strategy/near_miss.py
        window_ok = in_window(end, self.settings.entry_start_time, self.settings.entry_end_time)
        try:
            self.repos.candles.upsert_many(candles)
            self._append(candles)
            self.candles_processed += len(candles)

            # 1. Exits: stop-loss / target on this candle, then kill switches and square-off.
            # (Candle high/low only where no ticks covered the candle: backtests,
            # or the live feed was down and the candle came from the history API.)
            for candle in candles:
                if (candle.symbol in ex.open_positions or candle.symbol in ex.pending_entries)                         and not self._ticks_covered(candle):
                    ex.on_candle(candle)
            square_off = ex.risk.is_square_off_time(end)
            had_positions = bool(ex.open_positions)
            ex.check_global_exits(end)
            if square_off and had_positions:
                self.reporter.info(f"{' ' * 8}Square-off {self.settings.square_off_time:%H:%M} IST: "
                                   f"all paper positions closed")

            # 2. Signals on the candle that just closed (none after square-off time).
            if not square_off:
                for candle in candles:
                    if candle.symbol in skip:
                        continue
                    signal, flags = self.strategy.evaluate_latest(
                        candle.symbol, self._history[candle.symbol], now=end)
                    diagnostics.add(flags)
                    near_misses += near_miss_texts(candle.symbol, flags, window_ok)
                    if signal is not None:
                        signals.append(self.journal.stamp(signal, EQUITY_TRACK))

            # 3. Open paper positions.
            for signal in signals:
                self.repos.signals.insert(signal)
                self.reporter.signal(signal)
                if not ex.risk.feed_ok():  # price feed down: fail closed at once (FEED_DOWN)
                    self.reporter.skipped(signal, FEED_DOWN_REASON, at=end)
                    self.journal.skipped(signal, FEED_DOWN_REASON, end)
                    continue
                if not ex.submit_signal(signal):
                    why = "already have an open position or a pending entry in this symbol"
                    self.reporter.skipped(signal, why, at=end)
                    self.journal.skipped(signal, why, end)
                    continue
                tick = self._last_tick.get(signal.symbol)
                if tick is not None and tick.timestamp >= end:
                    ex.on_tick(signal.symbol, tick.price, tick.timestamp)  # first price after close
        finally:
            self.signals_today += len(signals)
            extra = diagnostics.text() + self._status_suffix(len(candles))
            self.reporter.end_batch(end, len(candles), len(signals), extra,
                                    open_positions=sorted(ex.open_positions),
                                    conditions=diagnostics.as_dict())
            self.journal.batch(EQUITY_TRACK, end, len(candles), diagnostics, len(signals))
            self.reporter.near_misses(end, near_misses)
        return len(signals)

    def _status_suffix(self, count: int) -> str:
        ex = self.executor
        parts = []
        if ex.open_positions:
            parts.append(f"open: {', '.join(sorted(ex.open_positions))}")
        if ex.pending_entries:
            parts.append(f"waiting to fill: {', '.join(sorted(ex.pending_entries))}")
        guard = getattr(self.repos, "guard", None)
        if guard is not None and not guard.available:
            parts.append(guard.describe())
        return f" | {' | '.join(parts)}" if parts else ""

    def _on_execution_event(self, kind: str, data: dict[str, Any]) -> None:
        r = self.reporter
        if kind == "entry":
            position = data["position"]
            r.entry(position)
            if data.get("signal") is not None:
                self.journal.entered(data["signal"], position.entry_time, position.entry_order_id,
                                     position.symbol)
        elif kind == "skipped":
            r.skipped(data["signal"], data["reason"], at=data["at"])
            self.journal.skipped(data["signal"], data["reason"], data["at"])
        elif kind == "exit":
            trade = data["trade"]
            r.exit(trade)
            closed = self._save_daily_summary(trade.exit_time)
            r.pnl(self.executor.realised_pnl_today, closed, self.executor.trades_today)

    def _save_daily_summary(self, at: datetime) -> int | None:
        """Update today's row in daily_summary. Returns closed trades today
        (None if MongoDB can't be read right now)."""
        day = ist_today(at)
        start = ist_datetime(day, datetime.min.time())
        try:
            trades = self.repos.paper_trades.find_between(start, start + timedelta(days=1, microseconds=-1))
        except DatabaseUnavailable:
            return None
        self.repos.daily_summary.upsert(DailySummary(
            trade_date=day.isoformat(), trades_count=len(trades),
            gross_pnl=round(sum(t.gross_pnl for t in trades), 2),
            net_pnl=round(sum(t.net_pnl for t in trades), 2),
            notes="paper trading",
        ))
        return len(trades)

    def _append(self, candles: list[Candle]) -> None:
        rows: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for c in candles:
            rows[c.symbol].append({"timestamp": c.timestamp, "open": c.open, "high": c.high,
                                   "low": c.low, "close": c.close, "volume": c.volume})
        for symbol, new_rows in rows.items():
            new = pd.DataFrame(new_rows, columns=CANDLE_COLUMNS)
            new["timestamp"] = pd.to_datetime(new["timestamp"], utc=True)
            old = self._history.get(symbol)
            frame = new if old is None or old.empty else pd.concat([old, new], ignore_index=True)
            self._history[symbol] = self._tidy(frame)

    def _tidy(self, frame: pd.DataFrame) -> pd.DataFrame:
        """Sorted, no duplicate times (newest copy wins), at most history_bars rows."""
        frame = frame.drop_duplicates(subset="timestamp", keep="last").sort_values("timestamp")
        frame = frame.astype({"open": "float64", "high": "float64", "low": "float64",
                              "close": "float64", "volume": "int64"})
        return frame.tail(self.history_bars).reset_index(drop=True)
