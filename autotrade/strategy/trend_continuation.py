"""options_c4 entry rules: TREND CONTINUATION (pullback to EMA 9, then the trend resumes).

LONG when, on the same CLOSED 5-minute candle, ALL of these are true (SHORT = mirror image):
  1. trend:    EMA 9 above EMA 21 on this candle and the one before (2 closed candles);
               no fresh cross is needed
  2. VWAP:     close above VWAP
  3. pullback: in the last 3 candles (this one included) the price range touched EMA 9,
               or came within 0.05% of it (each candle is compared with its OWN EMA 9)
  4. resume:   this candle closes above the HIGH of the previous candle
  5. RSI 55-72 (SHORT: 28-45), both ends included
  6. volume:   at least 1.2 x the average of the 20 candles before it
The entry window, the waiting time after an exit and "one entry per trend leg" are checked by
the track (options/track_c4.py); the two small functions for them are at the bottom of this file.

Every value only uses that candle and earlier ones: no look-ahead.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Literal

import numpy as np
import pandas as pd
from pydantic import BaseModel, Field, model_validator

from autotrade.config import Settings
from autotrade.db.models import Signal
from autotrade.engine.diagnostics import BatchDiagnostics
from autotrade.indicators.technicals import add_indicators, atr, ema
from autotrade.strategy.base import Strategy, closed_candles
from autotrade.strategy.ema_vwap_rsi import ATR_PERIOD, indicator_snapshot
from autotrade.strategy.near_miss import RSI, VOLUME, VWAP, Side
from autotrade.timeutils import UTC, ensure_utc

CANDLE = timedelta(minutes=5)
TREND, PULLBACK, RESUME = "EMA trend", "pullback to EMA", "close beyond previous candle"
TRIGGER = (TREND, PULLBACK, RESUME)  # these three together = a continuation setup
# condition -> flag name, per side (same idea as near_miss.FLAG_NAMES for the cross strategy)
C4_FLAG_NAMES: dict[Side, dict[str, str]] = {
    "LONG": {TREND: "trend_up", PULLBACK: "pullback", RESUME: "resume_up", VWAP: "above_vwap",
             RSI: "rsi_ok", VOLUME: "volume_ok"},
    "SHORT": {TREND: "trend_down", PULLBACK: "pullback", RESUME: "resume_down", VWAP: "below_vwap",
              RSI: "short_rsi_ok", VOLUME: "volume_ok"},
}
LEG_BEFORE_HISTORY = datetime.min.replace(tzinfo=UTC)


class TrendContinuationConfig(BaseModel):
    ema_fast: int = Field(default=9, ge=2)
    ema_slow: int = Field(default=21, ge=3)
    rsi_period: int = Field(default=14, ge=2)
    volume_avg_period: int = Field(default=20, ge=2)
    trend_candles: int = Field(default=2, ge=1)
    pullback_candles: int = Field(default=3, ge=1)
    pullback_pct: float = Field(default=0.05, ge=0)
    rsi_long_min: float = 55.0
    rsi_long_max: float = 72.0
    rsi_short_min: float = 28.0
    rsi_short_max: float = 45.0
    volume_multiplier: float = Field(default=1.2, gt=0)
    warmup_bars: int = Field(default=50, ge=0)

    @model_validator(mode="after")
    def _check_ranges(self) -> "TrendContinuationConfig":
        if self.ema_fast >= self.ema_slow:
            raise ValueError("ema_fast must be smaller than ema_slow")
        return self

    @classmethod
    def from_settings(cls, s: Settings) -> "TrendContinuationConfig":
        return cls(
            ema_fast=s.strategy_ema_fast, ema_slow=s.strategy_ema_slow, rsi_period=s.strategy_rsi_period,
            volume_avg_period=s.strategy_volume_avg_period, warmup_bars=s.strategy_warmup_bars,
            trend_candles=s.options_c4_trend_candles, pullback_candles=s.options_c4_pullback_candles,
            pullback_pct=s.options_c4_pullback_pct,
            rsi_long_min=s.options_c4_rsi_long_min, rsi_long_max=s.options_c4_rsi_long_max,
            rsi_short_min=s.options_c4_rsi_short_min, rsi_short_max=s.options_c4_rsi_short_max,
            volume_multiplier=s.options_c4_volume_multiplier)

    @property
    def required_bars(self) -> int:
        return max(self.warmup_bars, self.ema_slow + self.trend_candles, self.rsi_period + 1,
                   self.volume_avg_period + 1)


def indicators(candles: pd.DataFrame, cfg: TrendContinuationConfig) -> pd.DataFrame:
    return add_indicators(candles, cfg.ema_fast, cfg.ema_slow, cfg.rsi_period, cfg.volume_avg_period)


def continuation_flags(ind: pd.DataFrame, cfg: TrendContinuationConfig) -> pd.DataFrame:
    """Every rule as a True/False column, one row per candle. Looks only at the row and earlier rows."""
    fast, slow = ind["ema_fast"], ind["ema_slow"]
    up, down = fast > slow, fast < slow
    near = cfg.pullback_pct / 100
    touched = (ind["low"] <= fast * (1 + near)) & (ind["high"] >= fast * (1 - near))

    def for_last(condition: pd.Series, n: int) -> pd.Series:
        return condition.astype("int64").rolling(n, min_periods=n).sum()

    ready = pd.Series(np.arange(len(ind)) >= cfg.required_bars - 1, index=ind.index)
    ready &= ind[["ema_fast", "ema_slow", "vwap", "rsi", "volume_avg"]].notna().all(axis=1)
    flags = pd.DataFrame({
        "ready": ready,
        # A fresh cross is NOT an entry rule here; it is the "opposite cross" EXIT of options_c2.
        "cross": up & ~(fast.shift(1) > slow.shift(1)) & fast.shift(1).notna(),
        "short_cross": down & ~(fast.shift(1) < slow.shift(1)) & fast.shift(1).notna(),
        "trend_up": for_last(up, cfg.trend_candles) == cfg.trend_candles,
        "trend_down": for_last(down, cfg.trend_candles) == cfg.trend_candles,
        "pullback": for_last(touched, cfg.pullback_candles) > 0,
        "resume_up": ind["close"] > ind["high"].shift(1),
        "resume_down": ind["close"] < ind["low"].shift(1),
        "above_vwap": ind["close"] > ind["vwap"],
        "below_vwap": ind["close"] < ind["vwap"],
        "rsi_ok": ind["rsi"].between(cfg.rsi_long_min, cfg.rsi_long_max),
        "short_rsi_ok": ind["rsi"].between(cfg.rsi_short_min, cfg.rsi_short_max),
        "volume_ok": ind["volume"] >= cfg.volume_multiplier * ind["volume_avg"],
    }, index=ind.index)
    flags["all_long"] = flags["ready"] & flags[list(C4_FLAG_NAMES["LONG"].values())].all(axis=1)
    flags["all_short"] = flags["ready"] & flags[list(C4_FLAG_NAMES["SHORT"].values())].all(axis=1)
    return flags


def row_flags(row: pd.Series) -> dict[str, bool]:
    return {str(name): bool(value) for name, value in row.items()}


class C4Diagnostics(BatchDiagnostics):
    """The per-candle log line and journal record with the options_c4 conditions."""

    LABELS = (("trend", "trend_up", "trend_down"), ("VWAP side", "above_vwap", "below_vwap"),
              ("pullback", "pullback", "pullback"), ("resume", "resume_up", "resume_down"),
              ("RSI ok", "rsi_ok", "short_rsi_ok"), ("volume ok", "volume_ok", "volume_ok"),
              ("ALL", "all_long", "all_short"))

    def __init__(self) -> None:
        super().__init__(counts={})

    def add(self, flags: dict[str, bool] | None) -> None:
        if flags is None:
            return
        if not flags.get("ready", False):
            self.not_ready += 1
            return
        self.evaluated += 1
        for key, value in flags.items():
            if key != "ready":
                self.counts[key] = self.counts.get(key, 0) + int(bool(value))

    def text(self) -> str:
        if not self.evaluated:
            return f" | warming up: {self.not_ready}" if self.not_ready else ""

        def side(index: int) -> str:
            return ", ".join(f"{label[0]}: {self.counts.get(label[index], 0)}" for label in self.LABELS)

        return f" | long — {side(1)} | short — {side(2)}"

    def as_dict(self) -> dict[str, int]:
        return {**self.counts, "evaluated": self.evaluated, "not_ready": self.not_ready}


class TrendContinuationStrategy(Strategy):
    name = "trend_continuation"

    def __init__(self, config: TrendContinuationConfig | None = None) -> None:
        self.config = config or TrendContinuationConfig()

    def generate_signals(self, symbol: str, candles: pd.DataFrame, now: datetime | None = None) -> list[Signal]:
        candles = closed_candles(candles, now, self.interval_minutes)
        if len(candles) < self.config.required_bars:
            return []
        ind = indicators(candles, self.config)
        flags = continuation_flags(ind, self.config)
        hits = flags.index[flags["all_long"] | flags["all_short"]]
        atr_values = atr(ind, ATR_PERIOD) if len(hits) else None
        return [self._signal(symbol, ind.loc[i], "LONG" if flags.at[i, "all_long"] else "SHORT",
                             atr_values[i]) for i in hits]  # type: ignore[index]

    def evaluate_latest(self, symbol: str, candles: pd.DataFrame, now: datetime | None = None
                        ) -> tuple[Signal | None, dict[str, bool] | None]:
        closed = closed_candles(candles, now, self.interval_minutes)
        if closed.empty:
            return None, None
        if len(closed) < self.config.required_bars:
            return None, {"ready": False}
        ind = indicators(closed, self.config)
        last = row_flags(continuation_flags(ind, self.config).iloc[-1])
        side: Side | None = "LONG" if last["all_long"] else "SHORT" if last["all_short"] else None
        if side is None:
            return None, last
        return self._signal(symbol, ind.iloc[-1], side, atr(ind, ATR_PERIOD).iloc[-1]), last

    def _signal(self, symbol: str, row: pd.Series, side: Literal["LONG", "SHORT"], atr_value: Any) -> Signal:
        up = side == "LONG"
        gap = abs(row["close"] - row["vwap"]) / row["vwap"] * 100
        reason = (f"trend {'up' if up else 'down'}, pullback to EMA {self.config.ema_fast}, close "
                  f"{'above the previous high' if up else 'below the previous low'}, {gap:.2f}% "
                  f"{'above' if up else 'below'} VWAP, RSI {row['rsi']:.0f}, volume "
                  f"{row['volume'] / row['volume_avg']:.1f}x")
        return Signal(symbol=symbol, timestamp=pd.Timestamp(row["timestamp"]).to_pydatetime(), strategy=self.name,
                      side=side, price=float(row["close"]), reason=reason,
                      indicators=indicator_snapshot(row, atr_value))


# ---------------------------------------------------------------- limits between trades

def leg_starts(fast: pd.Series, slow: pd.Series, timestamps: pd.Series) -> list[datetime]:
    """For every candle: the moment its trend leg was known to start (the CLOSE of the candle on
    which the EMAs crossed). LEG_BEFORE_HISTORY = no cross in the candles we have."""
    side = np.sign((fast - slow).fillna(0.0)).to_numpy()
    starts, current, previous = [], LEG_BEFORE_HISTORY, 0.0
    for value, start in zip(side, pd.to_datetime(timestamps, utc=True)):
        if previous != 0.0 and value != previous:
            current = start.to_pydatetime() + CANDLE
        previous = value
        starts.append(current)
    return starts


def current_leg_start(candles: pd.DataFrame, cfg: TrendContinuationConfig) -> datetime:
    if candles.empty:
        return LEG_BEFORE_HISTORY
    return leg_starts(ema(candles["close"], cfg.ema_fast), ema(candles["close"], cfg.ema_slow),
                      candles["timestamp"])[-1]


def leg_already_used(last_entry: datetime | None, leg_start: datetime) -> bool:
    """Was the last entry made in the trend leg that is still running?"""
    return last_entry is not None and ensure_utc(last_entry) >= leg_start


def cooldown_until(last_exit: datetime | None, candles: int) -> datetime | None:
    """Earliest moment a new entry is allowed: the close of the `candles`-th FULL candle after the
    exit (the candle in which the exit happened does not count)."""
    if last_exit is None or candles <= 0:
        return None
    at = ensure_utc(last_exit)
    step = int(CANDLE.total_seconds())
    bucket = datetime.fromtimestamp(int(at.timestamp()) // step * step, UTC)
    return bucket + CANDLE * (candles + 1)
