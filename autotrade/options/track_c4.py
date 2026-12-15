"""options_c4: TREND CONTINUATION paper track with the options_c2 exits. PAPER ONLY, BUY-ONLY.

Entry rules: strategy/trend_continuation.py (pullback to EMA 9 in a running trend, then the
trend resumes). Everything after the signal is the SAME code as options_c2: ATM CALL / PUT,
1 lot, the same expiry and fills, ATR stop / signal-candle stop, premium hard cap, breakeven at
1R, trailing stop, time stop, opposite EMA cross, 15:15, kill switch, the daily max loss with the
worst-case check before each entry. Its numbers are its OWN settings (options_c4_...).

Extra limits between trades:
  * its own entry window (09:30-14:00 IST) and max trades per day (3)
  * after an exit: wait for 3 full candles
  * at most 1 entry per trend leg; a new leg starts when the EMAs cross again
  * on an options expiry day: the NEXT weekly expiry by default (C4_EXPIRY_DAY_MODE = next_expiry),
    the contract expiring today ("same"), or no new trades ("skip")
The last entry and exit are read back from MongoDB at the start, so a restart never forgets
them. If they cannot be read, there are no entries (fail closed).
"""

from __future__ import annotations

from datetime import datetime, time, timedelta
from typing import Any

from autotrade.db.guard import DatabaseUnavailable
from autotrade.engine.market_hours import ist_clock
from autotrade.options.executor import OptionPosition
from autotrade.options.profiles import OPTIONS_C4
from autotrade.options.quotes import Quote
from autotrade.options.track_c2 import OptionsC2Track
from autotrade.strategy.near_miss import near_miss_texts
from autotrade.strategy.trend_continuation import (C4_FLAG_NAMES, C4Diagnostics, TrendContinuationConfig,
                                                   TrendContinuationStrategy, cooldown_until, current_leg_start,
                                                   leg_already_used)
from autotrade.timeutils import ensure_utc

PAST_TRADES = timedelta(days=10)  # how far back the last entry is looked up (same as the candle history)


def latest(*times: datetime | None) -> datetime | None:
    known = [ensure_utc(t) for t in times if t is not None]
    return max(known) if known else None


class OptionsC4Track(OptionsC2Track):
    SETTINGS_PREFIX = "options_c4_"

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("profile", OPTIONS_C4)
        super().__init__(*args, **kwargs)
        self.rules = TrendContinuationConfig.from_settings(self.settings)
        self.strategy = TrendContinuationStrategy(self.rules)
        self.last_entry: datetime | None = None
        self.last_exit: datetime | None = None
        self._past_loaded = False

    def start(self, now: datetime) -> None:
        self._load_past(now)
        super().start(now)

    def _load_past(self, now: datetime) -> bool:
        """Last entry and exit from MongoDB. False (and entries stay blocked) if it is down."""
        now = ensure_utc(now)
        try:
            trades = self.repos.paper_trades.find_between(now - PAST_TRADES, now, track=self.name)
            held = self.repos.positions.find_open(track=self.name)
        except DatabaseUnavailable:
            return False
        self.last_entry = latest(self.last_entry, *(t.entry_time for t in trades), *(p.opened_at for p in held))
        self.last_exit = latest(self.last_exit, *(t.exit_time for t in trades))
        self._past_loaded = True
        return True

    # ------------------------------------------------------------ entries

    def _entry_window(self) -> tuple[time, time]:
        return self.settings.options_c4_entry_start_time, self.settings.options_c4_entry_end_time

    def _entry_block_reason(self, now: datetime, check_window: bool = True) -> str | None:
        reason = super()._entry_block_reason(now, check_window)
        if reason is not None:
            return reason
        if self.universe.expiry_day and self.settings.c4_expiry_day_mode == "skip":
            return "options expiry day: options_c4 takes no new trades today (c4_expiry_day_mode = skip)"
        if not self._past_loaded and not self._load_past(now):
            return "MongoDB is unavailable: the last options_c4 trade is not known"
        wait = self.settings.options_c4_cooldown_candles
        until = cooldown_until(self.last_exit, wait)
        if until is not None and ensure_utc(now) < until:
            return f"cooldown: waiting {wait} full candles after the last exit (until {ist_clock(until)} IST)"
        if leg_already_used(self.last_entry, current_leg_start(self.history, self.rules)):
            return "trend leg already used: max 1 entry until the EMAs cross again"
        return None

    def _after_entry(self, pos: OptionPosition, at: datetime) -> None:
        super()._after_entry(pos, at)
        self.last_entry = latest(self.last_entry, at)

    def _close(self, planned: float, fill: float, at: datetime, reason: str, source: str,
               q: Quote | None = None) -> None:
        super()._close(planned, fill, at, reason, source, q)
        self.last_exit = latest(self.last_exit, at)

    # ------------------------------------------------------------ log lines and journal

    def _diagnostics(self) -> C4Diagnostics:
        return C4Diagnostics()

    def _near_misses(self, flags: dict[str, bool] | None, window_ok: bool) -> list[str]:
        return near_miss_texts(self.future_symbol, flags, window_ok, C4_FLAG_NAMES)
