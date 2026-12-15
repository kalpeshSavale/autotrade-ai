"""Near misses: candles where ALL entry conditions were true except exactly ONE.

The five conditions of an entry (LONG; SHORT is the mirror image):
    fresh EMA cross | right side of VWAP | RSI in its band | volume multiple | time window

Used by the live trader (one log line per batch) and by scripts/signal_diagnostics.py,
so both always agree. OBSERVATION ONLY: nothing here can open, block or change a trade.
Input is the strategy's own condition flags (strategy/ema_vwap_rsi.py, condition_flags).
"""

from __future__ import annotations

from datetime import datetime, time
from typing import Literal, Mapping

from pydantic import BaseModel

from autotrade.timeutils import IST, ensure_utc

Side = Literal["LONG", "SHORT"]

CROSS, VWAP, RSI, VOLUME, WINDOW = "fresh EMA cross", "VWAP side", "RSI band", "volume multiple", "time window"
CONDITIONS = (CROSS, VWAP, RSI, VOLUME, WINDOW)
FLAG_NAMES: dict[Side, dict[str, str]] = {
    "LONG": {CROSS: "cross", VWAP: "above_vwap", RSI: "rsi_ok", VOLUME: "volume_ok"},
    "SHORT": {CROSS: "short_cross", VWAP: "below_vwap", RSI: "short_rsi_ok", VOLUME: "volume_ok"},
}


class ConditionCheck(BaseModel):
    """One side (LONG or SHORT) on one candle: which conditions failed."""

    side: Side
    failed: list[str]

    @property
    def fresh_cross(self) -> bool:
        return CROSS not in self.failed

    @property
    def near_miss(self) -> bool:
        return len(self.failed) == 1


def in_window(candle_end: datetime, start: time, end: time) -> bool:
    """Same rule as the entry checks, at the moment the candle closes (the earliest fill)."""
    return start <= ensure_utc(candle_end).astimezone(IST).time() <= end


def check_conditions(flags: Mapping[str, bool] | None, window_ok: bool,
                     names: dict[Side, dict[str, str]] = FLAG_NAMES) -> list[ConditionCheck]:
    """LONG, plus SHORT if the track may go short. Empty while indicators warm up.
    `names`: condition -> flag (options_c4 has its own conditions)."""
    if not flags or not flags.get("ready"):
        return []
    sides: list[Side] = ["LONG", "SHORT"] if "short_cross" in flags else ["LONG"]
    return [ConditionCheck(side=side, failed=[
        *(name for name, key in names[side].items() if not flags.get(key)),
        *([] if window_ok else [WINDOW])]) for side in sides]


def near_miss_texts(symbol: str, flags: Mapping[str, bool] | None, window_ok: bool,
                    names: dict[Side, dict[str, str]] = FLAG_NAMES) -> list[str]:
    """['LONG SBIN (failed: volume multiple)'] for the live log line."""
    return [f"{c.side} {symbol} (failed: {c.failed[0]})"
            for c in check_conditions(flags, window_ok, names) if c.near_miss]
