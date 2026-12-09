"""EMA cross + VWAP + RSI + volume strategy on closed 5-minute candles.

LONG when, on the same closed candle, ALL of these are true:
  1. EMA fast (9) crosses ABOVE EMA slow (21): above now, not above on the previous candle
  2. close > VWAP
  3. RSI between 55 and 70 (inclusive)
  4. volume > 1.5 × average volume of the previous 20 candles
SHORT is the mirror image (cross below, close < VWAP, RSI 30-45, same volume
rule) and is OFF unless ALLOW_SHORT=true.
No signals until there are enough candles for every indicator to warm up.
All numbers come from settings (.env).
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

import numpy as np
import pandas as pd
from pydantic import BaseModel, Field, model_validator

from autotrade.config import Settings
from autotrade.db.models import Signal
from autotrade.indicators.technicals import add_indicators, atr

# ATR is stored with each signal for later analysis only; no entry rule uses it.
ATR_PERIOD = 14
from autotrade.strategy.base import Strategy, closed_candles


class EmaVwapRsiConfig(BaseModel):
    ema_fast: int = Field(default=9, ge=2)
    ema_slow: int = Field(default=21, ge=3)
    rsi_period: int = Field(default=14, ge=2)
    volume_avg_period: int = Field(default=20, ge=2)
    rsi_long_min: float = Field(default=55.0, ge=0, le=100)
    rsi_long_max: float = Field(default=70.0, ge=0, le=100)
    rsi_short_min: float = Field(default=30.0, ge=0, le=100)
    rsi_short_max: float = Field(default=45.0, ge=0, le=100)
    volume_multiplier: float = Field(default=1.5, gt=0)
    warmup_bars: int = Field(default=50, ge=0)
    allow_short: bool = False

    @model_validator(mode="after")
    def _check_ranges(self) -> "EmaVwapRsiConfig":
        if self.ema_fast >= self.ema_slow:
            raise ValueError("ema_fast must be smaller than ema_slow")
        if self.rsi_long_min > self.rsi_long_max or self.rsi_short_min > self.rsi_short_max:
            raise ValueError("RSI min must not be above RSI max")
        return self

    @classmethod
    def from_settings(cls, settings: Settings) -> "EmaVwapRsiConfig":
        return cls(
            ema_fast=settings.strategy_ema_fast,
            ema_slow=settings.strategy_ema_slow,
            rsi_period=settings.strategy_rsi_period,
            volume_avg_period=settings.strategy_volume_avg_period,
            rsi_long_min=settings.strategy_rsi_long_min,
            rsi_long_max=settings.strategy_rsi_long_max,
            rsi_short_min=settings.strategy_rsi_short_min,
            rsi_short_max=settings.strategy_rsi_short_max,
            volume_multiplier=settings.strategy_volume_multiplier,
            warmup_bars=settings.strategy_warmup_bars,
            allow_short=settings.allow_short,
        )

    @property
    def required_bars(self) -> int:
        """Minimum candles (including the signal candle) before any signal.

        EMA cross needs the previous slow EMA (slow + 1 candles), RSI needs
        period + 1 closes, volume average needs period earlier candles.
        """
        return max(self.warmup_bars, self.ema_slow + 1, self.rsi_period + 1,
                   self.volume_avg_period + 1)


def rule_conditions(ind: pd.DataFrame, cfg: EmaVwapRsiConfig) -> pd.DataFrame:
    """Each entry condition as its own True/False column (one row per candle).
    Uses only the current and previous row."""
    prev_fast, prev_slow = ind["ema_fast"].shift(1), ind["ema_slow"].shift(1)
    warmed_up = pd.Series(np.arange(len(ind)) >= cfg.required_bars - 1, index=ind.index)
    has_values = ind[["ema_fast", "ema_slow", "vwap", "rsi", "volume_avg"]].notna().all(axis=1)
    has_values &= prev_fast.notna() & prev_slow.notna()
    return pd.DataFrame({
        "cross_up": (ind["ema_fast"] > ind["ema_slow"]) & (prev_fast <= prev_slow),
        "cross_down": (ind["ema_fast"] < ind["ema_slow"]) & (prev_fast >= prev_slow),
        "above_vwap": ind["close"] > ind["vwap"],
        "below_vwap": ind["close"] < ind["vwap"],
        "rsi_long_ok": ind["rsi"].between(cfg.rsi_long_min, cfg.rsi_long_max),
        "rsi_short_ok": ind["rsi"].between(cfg.rsi_short_min, cfg.rsi_short_max),
        "volume_ok": ind["volume"] > cfg.volume_multiplier * ind["volume_avg"],
        "ready": warmed_up & has_values,
    }, index=ind.index)


def evaluate_rules(ind: pd.DataFrame, cfg: EmaVwapRsiConfig,
                   conditions: pd.DataFrame | None = None) -> pd.Series:
    """Given candles WITH indicator columns, return a Series with "LONG",
    "SHORT" or None for each row."""
    c = rule_conditions(ind, cfg) if conditions is None else conditions
    long_ok = c["cross_up"] & c["above_vwap"] & c["rsi_long_ok"] & c["volume_ok"]
    short_ok = c["cross_down"] & c["below_vwap"] & c["rsi_short_ok"] & c["volume_ok"]
    is_long = (c["ready"] & long_ok).to_numpy()
    is_short = (c["ready"] & short_ok).to_numpy() & cfg.allow_short
    values = np.where(is_long, "LONG", np.where(is_short, "SHORT", None))
    return pd.Series(values, index=ind.index, dtype="object")


def condition_flags(row: pd.Series, allow_short: bool) -> dict[str, bool]:
    """Which conditions were true on one candle (for the per-batch diagnostic line)."""
    flags = {
        "ready": bool(row["ready"]),
        "cross": bool(row["cross_up"]),
        "above_vwap": bool(row["above_vwap"]),
        "rsi_ok": bool(row["rsi_long_ok"]),
        "volume_ok": bool(row["volume_ok"]),
    }
    flags["all_four"] = flags["ready"] and all(flags[k] for k in ("cross", "above_vwap", "rsi_ok",
                                                                    "volume_ok"))
    if allow_short:
        flags.update(short_cross=bool(row["cross_down"]), below_vwap=bool(row["below_vwap"]),
                     short_rsi_ok=bool(row["rsi_short_ok"]))
        flags["short_all_four"] = flags["ready"] and all(
            flags[k] for k in ("short_cross", "below_vwap", "short_rsi_ok", "volume_ok"))
    return flags


def describe(row: pd.Series, side: Literal["LONG", "SHORT"]) -> str:
    """Human-readable reason, e.g. 'EMA cross up, close 0.4% above VWAP, RSI 61, volume 2.1x'."""
    gap_pct = abs(row["close"] - row["vwap"]) / row["vwap"] * 100
    ratio = row["volume"] / row["volume_avg"]
    if side == "LONG":
        return (f"EMA cross up, close {gap_pct:.1f}% above VWAP, "
                f"RSI {row['rsi']:.0f}, volume {ratio:.1f}x")
    return (f"EMA cross down, close {gap_pct:.1f}% below VWAP, "
            f"RSI {row['rsi']:.0f}, volume {ratio:.1f}x")


def indicator_snapshot(row: pd.Series, atr_value: float | None = None) -> dict[str, float]:
    """All indicator values on the signal candle (ema_fast/ema_slow are EMA 9/21 with
    the default settings; the exact periods are in the strategy version)."""
    values = {
        "close": row["close"], "ema_fast": row["ema_fast"], "ema_slow": row["ema_slow"],
        "vwap": row["vwap"], "rsi": row["rsi"], "volume": row["volume"],
        "volume_avg": row["volume_avg"], "volume_ratio": row["volume"] / row["volume_avg"],
    }
    if atr_value is not None and not pd.isna(atr_value):
        values["atr"] = atr_value
    return {k: round(float(v), 4) for k, v in values.items()}


class EmaVwapRsiStrategy(Strategy):
    name = "ema_vwap_rsi"

    def __init__(self, config: EmaVwapRsiConfig | None = None) -> None:
        self.config = config or EmaVwapRsiConfig()

    @classmethod
    def from_settings(cls, settings: Settings) -> "EmaVwapRsiStrategy":
        return cls(EmaVwapRsiConfig.from_settings(settings))

    def generate_signals(
        self, symbol: str, candles: pd.DataFrame, now: datetime | None = None
    ) -> list[Signal]:
        candles = closed_candles(candles, now, self.interval_minutes)
        if len(candles) < self.config.required_bars:
            return []
        cfg = self.config
        ind = add_indicators(candles, cfg.ema_fast, cfg.ema_slow, cfg.rsi_period, cfg.volume_avg_period)
        sides = evaluate_rules(ind, cfg)
        hits = sides[sides.notna()].index
        atr_values = atr(ind, ATR_PERIOD) if len(hits) else None
        return [self._signal(symbol, ind.loc[idx], sides[idx], atr_values[idx]) for idx in hits]

    def evaluate_latest(
        self, symbol: str, candles: pd.DataFrame, now: datetime | None = None
    ) -> tuple[Signal | None, dict[str, bool] | None]:
        """Same signal as latest_signal(), plus which conditions were true on the
        last closed candle. Indicators are computed only once."""
        closed = closed_candles(candles, now, self.interval_minutes)
        if closed.empty:
            return None, None
        if len(closed) < self.config.required_bars:
            return None, {"ready": False}
        cfg = self.config
        ind = add_indicators(closed, cfg.ema_fast, cfg.ema_slow, cfg.rsi_period, cfg.volume_avg_period)
        conditions = rule_conditions(ind, cfg)
        side = evaluate_rules(ind, cfg, conditions).iloc[-1]
        flags = condition_flags(conditions.iloc[-1], cfg.allow_short)
        signal = None
        if side is not None:  # ATR only when there is a signal to store it with
            signal = self._signal(symbol, ind.iloc[-1], side, atr(ind, ATR_PERIOD).iloc[-1])
        return signal, flags

    def _signal(self, symbol: str, row: pd.Series, side: Literal["LONG", "SHORT"],
                atr_value: float | None = None) -> Signal:
        return Signal(
            symbol=symbol,
            timestamp=pd.Timestamp(row["timestamp"]).to_pydatetime(),
            strategy=self.name,
            side=side,
            price=float(row["close"]),
            reason=describe(row, side),
            indicators=indicator_snapshot(row, atr_value),
        )
