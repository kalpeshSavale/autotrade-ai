"""The main loop of the live PAPER trader.

Roughly twice a second it:
  1. takes the new websocket messages, turns them into ticks, and gives them
     to the candle aggregator and the engine;
  2. closes candles whose 5 minutes are over and gives the batch to the
     engine (after fixing partial/missing candles from the history API);
  3. checks the price feed and reconnects if it dropped or went silent;
  4. every 30 seconds writes a heartbeat to MongoDB and checks the kill switch;
  5. if MongoDB is down, retries the connection (with growing waits) — trading
     goes on without it: no new entries, open positions still managed;
  6. hands symbols whose warm-up finished late (background retries) to the engine.
It stops at 15:30 IST.

Time always comes from a `clock` function, so tests can run a whole trading
day in a second with a fake clock and a fake feed.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta
from typing import Any, Callable, Protocol

NSE_CM = 1  # websocket exchange segment of NSE cash-market equities

from autotrade.data.candle_aggregator import CandleAggregator, parse_quote
from autotrade.engine.catch_up import GapFiller
from autotrade.engine.market_hours import ist_clock, market_close_at, market_open_at
from autotrade.engine.reporter import EventReporter
from autotrade.engine.trading_engine import TradingEngine
from autotrade.engine.warmup_retry import WarmupRetrier
from autotrade.log_redaction import short_error
from autotrade.timeutils import ensure_utc

logger = logging.getLogger(__name__)

HEARTBEAT_KEY = "paper_trader_heartbeat"


class Feed(Protocol):
    connects: int

    @property
    def alive(self) -> bool: ...
    def start(self) -> None: ...
    def stop(self) -> None: ...
    def reconnect(self) -> None: ...
    def drain(self, timeout: float = 0.5) -> list[dict[str, Any]]: ...


class LiveSession:
    def __init__(
        self,
        engine: TradingEngine,
        aggregator: CandleAggregator,
        feed: Feed,
        token_to_symbol: dict[str, str],
        reporter: EventReporter,
        gap_filler: GapFiller | None = None,
        heartbeat_seconds: float = 30,
        stale_feed_seconds: float = 60,
        reconnect_wait_seconds: tuple[float, float] = (10, 120),
        warmup_retrier: WarmupRetrier | None = None,
        side_tracks: list[Any] | None = None,
        watchers: list[Callable[[datetime], Any]] | None = None,
    ) -> None:
        self.engine = engine
        self.aggregator = aggregator
        self.feed = feed
        self.token_to_symbol = token_to_symbol
        self.reporter = reporter
        self.gap_filler = gap_filler
        self.warmup_retrier = warmup_retrier
        # Extra paper tracks (the options track) wrapped in IsolatedTrack: they get
        # every message and a step() call, and can never raise into this loop.
        self.side_tracks = list(side_tracks or [])
        # Called at the end of every step (e.g. the Telegram alert monitor).
        # They must be quick; their errors are logged and ignored.
        self.watchers = list(watchers or [])
        self.db_guard = getattr(engine.repos, "guard", None)
        self.heartbeat_every = timedelta(seconds=heartbeat_seconds)
        self.stale_after = timedelta(seconds=stale_feed_seconds)
        self.wait_min, self.wait_max = (timedelta(seconds=s) for s in reconnect_wait_seconds)
        self._wait = self.wait_min
        self._next_heartbeat: datetime | None = None
        self._next_feed_check: datetime | None = None
        self._connected_at: datetime | None = None
        self.last_message_at: datetime | None = None
        self.ticks = 0
        self.reconnects = 0
        self.status = "starting"
        self._warned_no_ticks = False

    # ------------------------------------------------------------ main loop

    def run(self, clock: Callable[[], datetime], should_stop: Callable[[], bool] = lambda: False) -> str:
        """Run until 15:30 IST (or should_stop()). Returns why it stopped."""
        self.start_feed(clock())
        try:
            while True:
                now = clock()
                if now >= market_close_at(now):
                    return "market closed (15:30 IST)"
                if should_stop():
                    return "stop requested"
                messages = self.feed.drain(timeout=0.5)
                now = clock()
                self.handle_messages(messages, now)
                self.step(now)
        finally:
            self.status = "stopped"

    def start_feed(self, now: datetime) -> None:
        self.feed.start()
        self._connected_at = ensure_utc(now)
        self._next_feed_check = self._connected_at + self.wait_min
        self.status = "running"

    def handle_messages(self, messages: list[dict[str, Any]], now: datetime) -> None:
        for message in messages:
            tick = parse_quote(message, self.token_to_symbol, exchange_type=NSE_CM)
            if tick is None:
                continue
            self.ticks += 1
            self.aggregator.add_tick(tick)
            self.engine.on_tick(tick)
        if messages:
            self.last_message_at = ensure_utc(now)
            self._wait = self.wait_min
        for track in self.side_tracks:
            track.on_messages(messages, now)

    def step(self, now: datetime) -> None:
        now = ensure_utc(now)
        if self.db_guard is not None:
            self.db_guard.maybe_reconnect()
        if self.warmup_retrier is not None:
            self.warmup_retrier.apply_ready(self.engine, self.reporter)
        closed = self.aggregator.close_due(now)
        if closed:
            if self.gap_filler is not None:
                candles, partial = self.gap_filler.fill(self.engine, closed)
            else:
                candles = [c.candle for c in closed]
                partial = {c.candle.symbol for c in closed if c.partial}
            self.engine.on_candle_batch(candles, skip_signals=partial)
        self.engine.on_clock(now)
        for track in self.side_tracks:
            track.step(now)
        self._watch_feed(now)
        if self._next_heartbeat is None or now >= self._next_heartbeat:
            self.engine.check_kill_switch(now)
            self.write_heartbeat(now)
            self._next_heartbeat = now + self.heartbeat_every
        for watcher in self.watchers:
            try:
                watcher(now)
            except Exception as exc:  # alerts must never stop trading
                logger.warning("Watcher failed: %s", short_error(exc))

    # ------------------------------------------------------------ heartbeat

    def write_heartbeat(self, now: datetime, status: str | None = None) -> dict[str, Any]:
        ex = self.engine.executor
        value = {
            "at": ensure_utc(now),
            "status": status or self.status,
            "mode": "paper",
            "pid": os.getpid(),
            "feed_connected": bool(self.feed.alive),
            "feed_connects": self.feed.connects,
            "ticks": self.ticks,
            "last_tick_at": self.last_message_at,
            "candles_processed": self.engine.candles_processed,
            "signals_today": self.engine.signals_today,
            "open_positions": sorted(ex.open_positions),
            "trades_today": ex.trades_today,
            "realised_pnl_today": round(ex.realised_pnl_today, 2),
            "db_status": "connected",
        }
        if self.db_guard is not None:
            value.update(self.db_guard.status_info())
        if self.warmup_retrier is not None:
            value["warmup_pending"] = self.warmup_retrier.pending
        for track in self.side_tracks:
            value[f"track_{track.name}"] = track.status()
        try:
            # If MongoDB is down this is queued (only the newest heartbeat is kept).
            self.engine.repos.system_state.set(HEARTBEAT_KEY, value)
        except Exception as exc:  # a MongoDB hiccup must not stop the trader
            logger.warning("Heartbeat write failed: %s", short_error(exc))
        return value

    # ------------------------------------------------------------ feed watchdog

    def _watch_feed(self, now: datetime) -> None:
        if self._next_feed_check is None or now < self._next_feed_check:
            return
        market_open, market_close = market_open_at(now), market_close_at(now)
        in_session = market_open <= now < market_close
        if in_session and self.ticks == 0 and not self._warned_no_ticks \
                and now >= market_open + timedelta(minutes=5):
            self._warned_no_ticks = True
            self.reporter.warning("no prices received since the market opened. Is today an NSE "
                                  "holiday? The trader keeps trying until 15:30.")

        reason = None
        if not self.feed.alive:
            reason = "price feed is disconnected"
        elif in_session:
            last = max(self.last_message_at or self._connected_at or now, market_open)
            if now - last > self.stale_after:
                reason = f"no prices for {int((now - last).total_seconds())} seconds"
        if reason is None:
            self._next_feed_check = now + timedelta(seconds=5)
            return

        self.reconnects += 1
        self.reporter.warning(f"{ist_clock(now, seconds=True)} {reason} — reconnecting "
                              f"(attempt {self.reconnects}, next check in "
                              f"{int(self._wait.total_seconds())}s)", reconnects=self.reconnects)
        try:
            self.feed.reconnect()
        except Exception as exc:
            logger.warning("Reconnect failed: %s", exc)
        self._connected_at = now
        self._next_feed_check = now + self._wait
        self._wait = min(self._wait * 2, self.wait_max)


def wait_for_market_open(
    clock: Callable[[], datetime],
    sleep: Callable[[float], None],
    reporter: EventReporter,
    heartbeat: Callable[[datetime], Any] | None = None,
    lead_seconds: float = 60,
    heartbeat_seconds: float = 30,
) -> None:
    """If it's before 09:15 IST, wait until `lead_seconds` before the open.
    Ctrl+C works while waiting (sleep is done in 1-second steps)."""
    now = clock()
    target = market_open_at(now) - timedelta(seconds=lead_seconds)
    if now >= target:
        return
    reporter.info(f"Market opens at 09:15 IST. Waiting until {ist_clock(target)} "
                  f"(about {int((target - now).total_seconds() // 60)} minutes). Press Ctrl+C to stop.")
    next_beat = now
    while now < target:
        if heartbeat is not None and now >= next_beat:
            heartbeat(now)
            next_beat = now + timedelta(seconds=heartbeat_seconds)
        sleep(min(1.0, max((target - now).total_seconds(), 0.0)))
        now = clock()
