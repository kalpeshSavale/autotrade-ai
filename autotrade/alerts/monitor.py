"""Watches the running trader and raises Telegram alerts when something changes.

Two parts:
* `AlertMonitor.check(now)` is called by the main loop (about twice a second).
  It only READS values the trader already keeps in memory (no MongoDB or
  internet calls), so it is instant. It looks at:
    - the price feed (down or silent for more than 2 minutes in market hours),
    - the kill switches (manual, equity daily loss, options daily loss),
    - the options track being switched off for the day (options_c and the
      options_c3 experiment, each separately),
    - symbols whose warm-up still fails after several background retries.
* `LoopWatchdog` runs in its own thread. If the main loop has not called
  `beat()` for more than 2 minutes, it sends "main loop stuck" (and
  "resolved" when the loop is moving again).
Both catch every error: alerts must never disturb trading.
"""

from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta
from typing import Any, Callable

from autotrade.alerts.manager import AlertManager
from autotrade.db.models import EQUITY_TRACK, OPTIONS_C3_TRACK, OPTIONS_TRACK
from autotrade.engine.market_hours import market_close_at, market_open_at
from autotrade.timeutils import ensure_utc, utc_now

logger = logging.getLogger(__name__)

FEED_DOWN_AFTER = timedelta(minutes=2)
FEED_SILENT_AFTER = timedelta(seconds=60)  # no ticks for this long counts as "not OK"
LOOP_STUCK_AFTER = timedelta(minutes=2)
WARMUP_FAILING_ATTEMPTS = 3


class AlertMonitor:
    def __init__(
        self,
        alerts: AlertManager,
        live: Any,
        options: Any = None,
        watchdog: "LoopWatchdog | None" = None,
        options_c3: Any = None,
    ) -> None:
        self.alerts = alerts
        self.live = live  # LiveSession
        self.options = options  # IsolatedTrack (or None)
        self.options_c3 = options_c3  # IsolatedTrack of the no-stop-loss experiment (or None)
        self._c3_disabled_seen = False
        self.watchdog = watchdog
        self._feed_bad_since: datetime | None = None
        self._manual_on = False
        self._equity_loss_on = False
        self._options_stop_seen = False
        self._options_disabled_seen = False

    def __call__(self, now: datetime) -> None:
        self.check(now)

    def check(self, now: datetime) -> None:
        now = ensure_utc(now)
        if self.watchdog is not None:
            self.watchdog.beat(now)
        for part in (self._check_feed, self._check_kill_switches, self._check_options,
                     self._check_warmup):
            try:
                part(now)
            except Exception as exc:  # one broken check must not stop the others
                logger.warning("Alert check %s failed: %s", part.__name__, exc)

    # ------------------------------------------------------------ checks

    def pnl_today(self) -> dict[str, float]:
        pnl = {EQUITY_TRACK: float(self.live.engine.executor.realised_pnl_today)}
        track = getattr(self.options, "track", None)
        if track is not None:
            pnl[OPTIONS_TRACK] = float(track.executor.realised_pnl_today)
        c3 = getattr(self.options_c3, "track", None)
        if c3 is not None:
            pnl[OPTIONS_C3_TRACK] = float(c3.executor.realised_pnl_today)
        return pnl

    def _check_feed(self, now: datetime) -> None:
        market_open, market_close = market_open_at(now), market_close_at(now)
        if not (market_open <= now < market_close):
            self._feed_bad_since = None
            return
        feed = self.live.feed
        last = self.live.last_message_at
        ok = bool(feed.alive) and last is not None and now - ensure_utc(last) <= FEED_SILENT_AFTER
        if ok:
            self._feed_bad_since = None
            self.alerts.resolved("feed", ["Live prices are arriving again."])
            return
        if self._feed_bad_since is None:
            # Counted from the last tick (or the open) so a silent start is caught too.
            start = ensure_utc(last) if last is not None else now
            self._feed_bad_since = max(start, market_open)
        down_for = now - self._feed_bad_since
        if down_for >= FEED_DOWN_AFTER:
            state = "disconnected" if not feed.alive else "connected but silent"
            self.alerts.problem("feed", "Price feed DOWN", [
                f"No live prices for {int(down_for.total_seconds() // 60)} minutes (feed {state}).",
                "The trader keeps reconnecting by itself. Open paper positions cannot be "
                "checked against live prices while this lasts."])

    def _check_kill_switches(self, now: datetime) -> None:
        manual, equity_loss = self.live.engine.executor.risk.kill_switch_flags(now)
        if manual and not self._manual_on:
            self.alerts.kill_switch("manual", "System", self.pnl_today(),
                                    "Both tracks: no new entries; open paper positions are closed.")
        elif not manual and self._manual_on:
            self.alerts.kill_switch_off()
        self._manual_on = manual
        if equity_loss and not self._equity_loss_on:
            self.alerts.kill_switch("daily loss limit", EQUITY_TRACK,
                                    {EQUITY_TRACK: self.pnl_today()[EQUITY_TRACK]},
                                    "Equity track stopped for the rest of the day.")
        self._equity_loss_on = equity_loss

    def _check_options(self, now: datetime) -> None:
        c3_disabled = getattr(self.options_c3, "disabled_reason", None)
        if c3_disabled and not self._c3_disabled_seen:  # options_c3 has no daily limit to watch
            self._c3_disabled_seen = True
            self.alerts.options_disabled(c3_disabled, OPTIONS_C3_TRACK)
        if self.options is None:
            return
        track = getattr(self.options, "track", None)
        stopped = getattr(track, "stopped_reason", None)
        if stopped and not self._options_stop_seen:
            self._options_stop_seen = True
            self.alerts.kill_switch("daily loss limit", OPTIONS_TRACK,
                                    {OPTIONS_TRACK: self.pnl_today().get(OPTIONS_TRACK, 0.0)},
                                    f"Options track stopped for the rest of the day ({stopped}).")
        disabled = getattr(self.options, "disabled_reason", None)
        if disabled and not self._options_disabled_seen:
            self._options_disabled_seen = True
            self.alerts.options_disabled(disabled)

    def _check_warmup(self, now: datetime) -> None:
        retrier = getattr(self.live, "warmup_retrier", None)
        if retrier is None:
            return
        failing = retrier.failing(WARMUP_FAILING_ATTEMPTS)
        if failing:
            shown = ", ".join(failing[:10]) + (f" and {len(failing) - 10} more" if len(failing) > 10 else "")
            self.alerts.problem("warmup", "Warm-up still failing for some symbols", [
                f"{len(failing)} symbol(s) after {WARMUP_FAILING_ATTEMPTS}+ retries: {shown}",
                "These symbols are not traded until their history loads. Retries continue."],
                track=EQUITY_TRACK)
        else:
            self.alerts.resolved("warmup", ["All symbols are warmed up now (or retries ended)."],
                                 track=EQUITY_TRACK)


class LoopWatchdog:
    """Background thread: alerts if the main loop stops calling beat() for > 2 minutes."""

    def __init__(
        self,
        alerts: AlertManager,
        clock: Callable[[], datetime] = utc_now,
        stuck_after: timedelta = LOOP_STUCK_AFTER,
        check_every: float = 15.0,
    ) -> None:
        self.alerts = alerts
        self.clock = clock
        self.stuck_after = stuck_after
        self.check_every = check_every
        self.last_beat: datetime | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def beat(self, now: datetime | None = None) -> None:
        self.last_beat = ensure_utc(now or self.clock())

    def check(self, now: datetime | None = None) -> None:
        last = self.last_beat
        if last is None:
            return
        now = ensure_utc(now or self.clock())
        quiet = now - last
        if quiet > self.stuck_after:
            self.alerts.problem("main_loop", "Main loop STUCK (heartbeat problem)", [
                f"No progress for {int(quiet.total_seconds() // 60)} minutes. Stop-loss/target "
                f"checks may not be running. Check the trader window and the log file."])
        else:
            self.alerts.resolved("main_loop", ["The main loop is running again."])

    def start(self) -> None:
        if self._thread is None:
            self.beat()
            self._thread = threading.Thread(target=self._loop, name="loop-watchdog", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)

    def _loop(self) -> None:
        while not self._stop.wait(self.check_every):
            try:
                self.check()
            except Exception as exc:  # pragma: no cover - never let the thread die
                logger.warning("Loop watchdog error: %s", exc)
