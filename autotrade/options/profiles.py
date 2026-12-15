"""The options paper tracks, side by side. All are PAPER ONLY and BUY-ONLY.

                    options_c (Track C)      options_c2 (auto stop)        options_c3 (EXPERIMENT)
  signals           NIFTY futures EMA/VWAP/RSI   the same                  the same
  lots / positions  exactly 1 lot, max 1 open    the same                  the same
  entry window      09:30-14:00 IST              the same                  the same
  fills, charges    best ask/bid, else LTP+slip  the same                  the same
  stop-loss         OPTIONS_SL_RUPEES premium    futures ATR stop or       NONE
                                                 signal-candle stop,
                                                 + premium hard cap
  target            2.5 x the stop               NONE: trailing stop       NONE
                                                 (breakeven at 1R, then
                                                 lock 50% of peak gain)
  time stop         45 min                       45 min, only if gain<0.5R 45 min
  daily max loss    OPTIONS_DAILY_MAX_LOSS       OPTIONS_C2_DAILY_MAX_LOSS NONE
  max trades/day    -                            OPTIONS_C2_MAX_TRADES...  -
  capital           OPTIONS_CAPITAL              OPTIONS_C2_CAPITAL        OPTIONS_C3_CAPITAL
  switched on by    OPTIONS_TRACK_ENABLED        OPTIONS_C2_ENABLED        OPTIONS_C3_ENABLED
  on any error      off after 20 in a row        off for the day           off for the day

options_c4 (TREND CONTINUATION) uses the exits, stop and limits of options_c2 with its own
numbers (OPTIONS_C4_...), but DIFFERENT entries: a pullback to EMA 9 in a running trend
(strategy/trend_continuation.py). Own capital (OPTIONS_C4_CAPITAL), own journal, off for the
day on any error, on by default (OPTIONS_C4_ENABLED). On an expiry day: C4_EXPIRY_DAY_MODE.

options_c3 is an owner-approved experiment to measure whether stop-losses
help or hurt. Its results must NEVER be used as the basis for live trading
rules without a separate review.
"""

from __future__ import annotations

from dataclasses import dataclass

from autotrade.config import Settings
from autotrade.db.models import OPTIONS_C2_TRACK, OPTIONS_C3_TRACK, OPTIONS_C4_TRACK, OPTIONS_TRACK

EXPERIMENT_NOTE = "EXPERIMENT: no stop-loss, no daily limit, paper only"


@dataclass(frozen=True)
class OptionsProfile:
    track: str  # saved on every signal, order, trade and position
    tag: str  # start of every console line
    event_prefix: str  # audit_log events "<prefix>.entry" ...; also picks the Telegram label
    feed_prefix: str  # websocket subscription group names
    strategy_name: str  # strategy version name in the journal
    use_stops: bool  # premium stop-loss + target
    use_daily_limit: bool  # daily max loss (and the pre-entry worst-case check)
    daily_stop_key: str  # system_state key remembering "stopped for today"
    disabled_key: str  # system_state key remembering "switched off after an error today"
    experiment: bool = False
    # ANY error switches this track off for the rest of the day (and closes its position).
    off_for_day_on_error: bool = False

    def capital(self, settings: Settings) -> float:
        if self.track == OPTIONS_C2_TRACK:
            return settings.options_c2_capital
        if self.track == OPTIONS_C4_TRACK:
            return settings.options_c4_capital
        return settings.options_c3_capital if self.track == OPTIONS_C3_TRACK else settings.options_capital

    def daily_max_loss(self, settings: Settings) -> float | None:
        if not self.use_daily_limit:
            return None
        if self.track == OPTIONS_C2_TRACK:
            return settings.options_c2_daily_max_loss
        if self.track == OPTIONS_C4_TRACK:
            return settings.options_c4_daily_max_loss
        return settings.options_daily_max_loss

    def enabled(self, settings: Settings) -> bool:
        if self.track == OPTIONS_C2_TRACK:
            return settings.options_c2_enabled
        if self.track == OPTIONS_C4_TRACK:
            return settings.options_c4_enabled
        return settings.options_c3_enabled if self.track == OPTIONS_C3_TRACK else settings.options_track_enabled


OPTIONS_C = OptionsProfile(
    track=OPTIONS_TRACK, tag="OPTIONS", event_prefix="options", feed_prefix="options",
    strategy_name="ema_vwap_rsi_options", use_stops=True, use_daily_limit=True,
    daily_stop_key="options_daily_stop", disabled_key="options_disabled")

OPTIONS_C3 = OptionsProfile(
    track=OPTIONS_C3_TRACK, tag="OPTIONS-C3", event_prefix="options_c3", feed_prefix="options_c3",
    strategy_name="ema_vwap_rsi_options_c3_no_sl", use_stops=False, use_daily_limit=False,
    daily_stop_key="options_c3_daily_stop", disabled_key="options_c3_disabled", experiment=True,
    off_for_day_on_error=True)

# use_stops=False: the executor sets no FIXED premium stop/target; options_c2 manages its own
# automatic stop and trailing stop (options/track_c2.py).
OPTIONS_C2 = OptionsProfile(
    track=OPTIONS_C2_TRACK, tag="OPTIONS-C2", event_prefix="options_c2", feed_prefix="options_c2",
    strategy_name="ema_vwap_rsi_options_c2_atr_trail", use_stops=False, use_daily_limit=True,
    daily_stop_key="options_c2_daily_stop", disabled_key="options_c2_disabled", off_for_day_on_error=True)

# Trend continuation entries with the options_c2 exits (options/track_c4.py).
OPTIONS_C4 = OptionsProfile(
    track=OPTIONS_C4_TRACK, tag="OPTIONS-C4", event_prefix="options_c4", feed_prefix="options_c4",
    strategy_name="trend_continuation_options_c4", use_stops=False, use_daily_limit=True,
    daily_stop_key="options_c4_daily_stop", disabled_key="options_c4_disabled", off_for_day_on_error=True)

PROFILES = {p.track: p for p in (OPTIONS_C, OPTIONS_C2, OPTIONS_C3, OPTIONS_C4)}
