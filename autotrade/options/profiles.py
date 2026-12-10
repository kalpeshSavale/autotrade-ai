"""The two options paper tracks, side by side. Both are PAPER ONLY and BUY-ONLY.

                         options_c (Track C)            options_c3 (EXPERIMENT)
  signals                NIFTY futures EMA/VWAP/RSI     the same signals
  lots / positions       exactly 1 lot, max 1 open      the same
  entry window           09:30-14:00 IST                the same
  fills and charges      best ask/bid, else LTP+slip    the same
  premium stop-loss      OPTIONS_SL_RUPEES per lot      NONE
  target                 2.5 x the stop                 NONE
  daily max loss         OPTIONS_DAILY_MAX_LOSS         NONE
  exits                  SL, target, opposite cross,    opposite cross, time stop,
                         time stop, 15:15, kill switch  15:15, kill switch
  capital                OPTIONS_CAPITAL                OPTIONS_C3_CAPITAL
  switched on by         OPTIONS_TRACK_ENABLED          OPTIONS_C3_ENABLED

options_c3 is an owner-approved experiment to measure whether stop-losses
help or hurt. Its results must NEVER be used as the basis for live trading
rules without a separate review.
"""

from __future__ import annotations

from dataclasses import dataclass

from autotrade.config import Settings
from autotrade.db.models import OPTIONS_C3_TRACK, OPTIONS_TRACK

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

    def capital(self, settings: Settings) -> float:
        return settings.options_c3_capital if self.track == OPTIONS_C3_TRACK else settings.options_capital

    def daily_max_loss(self, settings: Settings) -> float | None:
        return settings.options_daily_max_loss if self.use_daily_limit else None

    def enabled(self, settings: Settings) -> bool:
        return settings.options_c3_enabled if self.track == OPTIONS_C3_TRACK else settings.options_track_enabled


OPTIONS_C = OptionsProfile(
    track=OPTIONS_TRACK, tag="OPTIONS", event_prefix="options", feed_prefix="options",
    strategy_name="ema_vwap_rsi_options", use_stops=True, use_daily_limit=True,
    daily_stop_key="options_daily_stop", disabled_key="options_disabled")

OPTIONS_C3 = OptionsProfile(
    track=OPTIONS_C3_TRACK, tag="OPTIONS-C3", event_prefix="options_c3", feed_prefix="options_c3",
    strategy_name="ema_vwap_rsi_options_c3_no_sl", use_stops=False, use_daily_limit=False,
    daily_stop_key="options_c3_daily_stop", disabled_key="options_c3_disabled", experiment=True)

PROFILES = {p.track: p for p in (OPTIONS_C, OPTIONS_C3)}
