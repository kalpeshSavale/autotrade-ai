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

TICK THREAD (exit_thread=True, used by the real trader; 10 Dec 2026 fix): step 1
runs in its own thread (TickWorker) instead of the main loop. It takes every
price as it arrives and runs the exit checks (stop-loss, target, time stop,
15:15 square-off, options daily loss) under a lock shared with the main loop.
The main loop only holds that lock for quick in-memory work and database calls
with short time limits, NEVER while it downloads history. So a slow or stuck
main loop (e.g. a history download that hangs) can no longer delay an exit.
While the main loop is stalled, new entries are blocked (see LoopWatchdog).

PRICE FEED LOSS (14 Dec 2026 fix, engine/feed_health.py): if no live price arrives
for 60 s, new entries are blocked on every track (FEED_DOWN) until prices have been
healthy for 2 minutes; open positions are checked with REST prices every 5 s
(engine/rest_exits.py); a DNS/TCP diagnosis goes into the Telegram alert; after 10
minutes the feed gets a fresh login + new token + new socket; after 30 minutes run()
returns FEED_LOST_STOP so the trader exits and its supervisor restarts it (never
while an options exit is still pending). Reconnects and logins run OUTSIDE the lock,
so they can never delay an exit check.

Time always comes from a `clock` function, so tests can run a whole trading
day in a second with a fake clock and a fake feed (single-threaded by default).
"""

from __future__ import annotations

import logging
import os
import threading
import time
from datetime import datetime, timedelta
from typing import Any, Callable, Protocol

NSE_CM = 1  # websocket exchange segment of NSE cash-market equities

from autotrade.data.candle_aggregator import CandleAggregator, parse_quote
from autotrade.engine.catch_up import GapFiller
from autotrade.engine import feed_health as fh
from autotrade.engine.market_hours import ist_clock, market_close_at, market_open_at
from autotrade.engine.reporter import EventReporter
from autotrade.engine.trading_engine import TradingEngine
from autotrade.engine.warmup_retry import WarmupRetrier
from autotrade.log_redaction import short_error
from autotrade.timeutils import ensure_utc

logger = logging.getLogger(__name__)

HEARTBEAT_KEY = "paper_trader_heartbeat"
FEED_LOST_STOP = "price feed lost for 30 minutes (exiting so the supervisor restarts the trader)"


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
        tick_listeners: list[Any] | None = None,
        exit_thread: bool = False,
        sleep: Callable[[float], None] = time.sleep,
        feed_health: Any = None,
        feed_alerts: Any = None,
        rest_exits: Any = None,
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
        # Chart-data recorders (options/option_candles.py): on_messages() + step(), both
        # quick and never raising. They never write to MongoDB on this thread.
        self.tick_listeners = list(tick_listeners or [])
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
        # Shared by the main loop and the tick thread: whoever changes the engine,
        # the tracks, the reporter or the database guard holds it.
        self.lock = threading.RLock()
        self.exit_thread = exit_thread
        self._sleep = sleep
        self.worker: TickWorker | None = None
        # Price feed loss handling (all optional; None in older tests).
        self.feed_health = feed_health  # FeedHealth: entry gate, downtime, escalation
        self.feed_alerts = feed_alerts  # FeedAlerts: Telegram DOWN/BACK with diagnosis
        self.rest_exits = rest_exits  # RestExitChecker: REST prices for open positions
        self.full_restarts = 0
        self.exit_requested: str | None = None  # set -> run() returns it
        self._exit_wanted = False  # 30 minutes reached; waits for pending exits
        self._exit_wait_logged = False
        self._feed_alerted = False  # the first DOWN alert of this outage was sent
        self._relogin_due = False  # set under the lock; the main loop does it outside the lock

    # ------------------------------------------------------------ main loop

    def run(self, clock: Callable[[], datetime], should_stop: Callable[[], bool] = lambda: False) -> str:
        """Run until 15:30 IST (or should_stop()). Returns why it stopped."""
        self.start_feed(clock())
        if self.exit_thread:
            self.worker = TickWorker(self, clock)
            self.worker.start()
        try:
            while True:
                now = clock()
                if now >= market_close_at(now):
                    return "market closed (15:30 IST)"
                if should_stop():
                    return "stop requested"
                if self.worker is None:
                    messages = self.feed.drain(timeout=0.5)
                    now = clock()
                    with self.lock:
                        self.handle_messages(messages, now)
                else:
                    self.worker.raise_if_failed()  # a crash in the tick thread stops the trader
                    self._sleep(0.5)
                    now = clock()
                self.step(now)
                if self.exit_requested:
                    return self.exit_requested
        finally:
            if self.worker is not None:
                self.worker.stop()
            self.status = "stopped"

    def process_ticks(self, messages: list[dict[str, Any]], now: datetime) -> None:
        """Tick thread: new prices, then every exit check (under the lock)."""
        with self.lock:
            self.handle_messages(messages, now)
            self.exit_checks(now)

    def exit_checks(self, now: datetime) -> None:
        """Clock-based exits that need no new candle: 15:15 square-off fallback (equity),
        time stop / square-off / daily loss / pending exits (options tracks)."""
        now = ensure_utc(now)
        self._check_feed_health(now)  # also here: an outage is noticed even if the main loop is stuck
        self._rest_exit_checks(now)  # first, so clock exits below use the newest REST price
        self.engine.on_clock(now)
        for track in self.side_tracks:
            exit_step = getattr(track, "exit_step", None)
            if exit_step is not None:
                exit_step(now)

    def start_feed(self, now: datetime) -> None:
        self.feed.start()
        if self.feed_health is not None:
            self.feed_health.start(now)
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
            if self.feed_health is not None:
                for action in self.feed_health.on_messages(now):
                    self._feed_event(action, ensure_utc(now))
        for track in self.side_tracks:
            track.on_messages(messages, now)
        if messages:
            for listener in self.tick_listeners:
                listener.on_messages(messages, now)

    def step(self, now: datetime) -> None:
        """Main-loop work. The lock is held for everything EXCEPT history downloads
        (GapFiller.fill takes and releases it itself)."""
        now = ensure_utc(now)
        with self.lock:
            if self.db_guard is not None:
                self.db_guard.maybe_reconnect()
            if self.warmup_retrier is not None:
                self.warmup_retrier.apply_ready(self.engine, self.reporter)
            closed = self.aggregator.close_due(now)
        if closed:
            if self.gap_filler is not None:
                candles, partial = self.gap_filler.fill(self.engine, closed, lock=self.lock)
            else:
                candles = [c.candle for c in closed]
                partial = {c.candle.symbol for c in closed if c.partial}
            with self.lock:
                self.engine.on_candle_batch(candles, skip_signals=partial)
        with self.lock:
            self._check_feed_health(now)
            if self.worker is None:
                self._rest_exit_checks(now)  # single-threaded mode (tests)
            self.engine.on_clock(now)
            for track in self.side_tracks:
                track.step(now)
            for listener in self.tick_listeners:
                listener.step(now)
            reconnect = self._feed_needs_reconnect(now)
            relogin, self._relogin_due = self._relogin_due, False
            if self._next_heartbeat is None or now >= self._next_heartbeat:
                self.engine.check_kill_switch(now)
                self.write_heartbeat(now)
                self._next_heartbeat = now + self.heartbeat_every
            for watcher in self.watchers:
                try:
                    watcher(now)
                except Exception as exc:  # alerts must never stop trading
                    logger.warning("Watcher failed: %s", short_error(exc))
        # Network work (new socket, fresh login) OUTSIDE the lock: exits never wait for it.
        if relogin:
            self._full_restart(now)
        elif reconnect:
            self._reconnect_feed()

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
        if self.feed_health is not None:
            value["feed_status"] = self.feed_health.state  # ok / down / recovering
            value["entries_allowed_by_feed"] = self.feed_health.available
            value["feed_downtime_today_s"] = round(self.feed_health.downtime_today(now), 1)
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
        """Check the feed and reconnect it if needed (step() does the two parts separately,
        so the reconnect happens outside the lock)."""
        if self._feed_needs_reconnect(now):
            self._reconnect_feed()

    def _reconnect_feed(self) -> None:
        try:
            self.feed.reconnect()
        except Exception as exc:
            logger.warning("Reconnect failed: %s", exc)

    def _feed_needs_reconnect(self, now: datetime) -> bool:
        """True if the feed is dead or silent and a reconnect is due (warning already shown)."""
        if self._next_feed_check is None or now < self._next_feed_check:
            return False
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
            return False

        self.reconnects += 1
        self.reporter.warning(f"{ist_clock(now, seconds=True)} {reason} — reconnecting "
                              f"(attempt {self.reconnects}, next check in "
                              f"{int(self._wait.total_seconds())}s)", reconnects=self.reconnects)
        self._connected_at = now
        self._next_feed_check = now + self._wait
        self._wait = min(self._wait * 2, self.wait_max)
        return True

    # ------------------------------------------------------------ price feed loss (14 Dec 2026)

    def _rest_exit_checks(self, now: datetime) -> None:
        if self.rest_exits is None or self.feed_health is None:
            return
        try:
            self.rest_exits.check(now, self.feed_health.outage_open)
        except Exception as exc:  # a REST problem must never stop the other exit checks
            logger.warning("REST exit check failed: %s", short_error(exc))

    def _check_feed_health(self, now: datetime) -> None:
        """Feed health actions (under the lock; main loop AND tick thread). A full feed
        restart (fresh login + new token + new socket) is only flagged here: the main
        loop runs it outside the lock."""
        if self.feed_health is None:
            return
        holiday_like = self.ticks == 0 and bool(self.feed.alive)
        for action in self.feed_health.check(now, bool(self.feed.alive), holiday_like):
            if action == fh.RELOGIN:
                self._relogin_due = True
            else:
                self._feed_event(action, now)
        if self._exit_wanted and self.exit_requested is None:
            pending = self._exits_in_progress()
            if pending:
                if not self._exit_wait_logged:
                    self._exit_wait_logged = True
                    self.reporter.warning(f"price feed lost for 30 minutes, but an exit is still being "
                                          f"processed ({', '.join(pending)}); the restart waits for it")
            else:
                self._request_exit(now)

    def _feed_event(self, action: str, now: datetime) -> None:
        health, alerts = self.feed_health, self.feed_alerts
        if action == fh.LOST:
            self.reporter.warning(f"{ist_clock(now, seconds=True)} price feed DOWN: no live prices for "
                                  f"{fh.format_duration(health.outage_seconds(now))}. NEW ENTRIES BLOCKED on "
                                  f"all tracks (FEED_DOWN); open positions are checked with REST prices.",
                                  feed_status="down")
        elif action == fh.DIAGNOSE and alerts is not None:
            first, self._feed_alerted = not self._feed_alerted, True
            alerts.down(now, health.outage_since or now, health.outage_seconds(now), first)
        elif action == fh.BACK:
            self._exit_wanted, self._exit_wait_logged, self._feed_alerted = False, False, False
            self.reporter.info(f"{ist_clock(now, seconds=True)} price feed BACK after "
                               f"{fh.format_duration(health.last_downtime)}; new entries resume after "
                               f"2 minutes of healthy prices", feed_status="recovering",
                               downtime_seconds=round(health.last_downtime, 1))
            if alerts is not None:
                alerts.back(now, health.last_downtime, health.downtime_today(now))
        elif action == fh.RESUMED:
            self.reporter.info(f"{ist_clock(now, seconds=True)} price feed healthy for 2 minutes: "
                               f"new entries allowed again", feed_status="ok")
            if alerts is not None:
                alerts.resumed(now)
        elif action == fh.EXIT:
            self._exit_wanted = True

    def _exits_in_progress(self) -> list[str]:
        """Options tracks with an exit requested but not filled yet (equity exits are
        done at once). The trader is never stopped for a restart while one is pending."""
        busy = []
        for side in self.side_tracks:
            track = getattr(side, "track", side)
            if getattr(track, "pending_exit", None) is not None:
                busy.append(getattr(side, "name", "options"))
        return busy

    def _request_exit(self, now: datetime) -> None:
        health = self.feed_health
        seconds = health.outage_seconds(now) if health is not None else 0.0
        self.reporter.warning(f"{ist_clock(now, seconds=True)} no live prices for "
                              f"{fh.format_duration(seconds)}: stopping so the supervisor restarts the "
                              f"trader (open positions are reloaded from MongoDB)")
        if health is not None:
            health.save(now)  # the restarted trader continues this outage (entries stay blocked)
        if self.feed_alerts is not None:
            self.feed_alerts.exiting(now, seconds)
        self.exit_requested = FEED_LOST_STOP

    def _full_restart(self, now: datetime) -> None:
        """Feed down 10 minutes: fresh login + new feed token + new socket (outside the lock)."""
        self.full_restarts += 1
        full_restart = getattr(self.feed, "full_restart", None)
        error: str | None
        try:
            if full_restart is not None:
                error = full_restart()
            else:
                self.feed.reconnect()
                error = None
        except Exception as exc:
            error = short_error(exc)
        logger.warning("Price feed full restart %d (fresh login + new token + new socket): %s",
                       self.full_restarts, "login OK" if error is None else f"login failed: {error}")
        with self.lock:
            self.reporter.warning(f"{ist_clock(now, seconds=True)} price feed still down: fresh login, new "
                                  f"feed token and new socket ({'login OK' if error is None else 'login FAILED'})")
            self._connected_at = ensure_utc(now)
            self._next_feed_check = ensure_utc(now) + self._wait
        if self.feed_alerts is not None:
            self.feed_alerts.relogin(now, error)


class TickWorker:
    """The tick thread: drains the price feed and runs every exit check, so exits
    never wait for the main loop. Errors are logged; an unexpected one is handed
    to the main loop (raise_if_failed), which stops the trader like before."""

    def __init__(self, live: LiveSession, clock: Callable[[], datetime], drain_timeout: float = 0.25) -> None:
        self.live = live
        self.clock = clock
        self.drain_timeout = drain_timeout
        self.cycles = 0
        self.error: BaseException | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="tick-exits", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)

    @property
    def alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def raise_if_failed(self) -> None:
        if self.error is not None:
            error, self.error = self.error, None
            raise error

    def run_once(self) -> None:
        messages = self.live.feed.drain(timeout=self.drain_timeout)
        self.live.process_ticks(messages, self.clock())
        self.cycles += 1

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.run_once()
            except BaseException as exc:  # noqa: BLE001 - reported to the main loop
                logger.error("Tick thread error", exc_info=True)
                self.error = exc
                return


def wait_for_market_open(
    clock: Callable[[], datetime],
    sleep: Callable[[float], None],
    reporter: EventReporter,
    heartbeat: Callable[[datetime], Any] | None = None,
    lead_seconds: float = 60,
    heartbeat_seconds: float = 30,
    should_stop: Callable[[], bool] = lambda: False,
) -> bool:
    """If it's before 09:15 IST, wait until `lead_seconds` before the open.
    Ctrl+C works while waiting (sleep is done in 1-second steps). Returns False if
    should_stop() said so (stop flag / SIGTERM), True otherwise."""
    now = clock()
    target = market_open_at(now) - timedelta(seconds=lead_seconds)
    if now >= target:
        return True
    reporter.info(f"Market opens at 09:15 IST. Waiting until {ist_clock(target)} "
                  f"(about {int((target - now).total_seconds() // 60)} minutes). Press Ctrl+C to stop.")
    next_beat = now
    while now < target:
        if heartbeat is not None and now >= next_beat:
            heartbeat(now)
            next_beat = now + timedelta(seconds=heartbeat_seconds)
        if should_stop():
            return False
        sleep(min(1.0, max((target - now).total_seconds(), 0.0)))
        now = clock()
    return True
