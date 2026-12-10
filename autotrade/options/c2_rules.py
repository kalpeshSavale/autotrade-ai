"""options_c2 rules: the AUTOMATIC stop and the TRAILING stop (pure functions, no I/O).

At the entry fill (everything point-in-time: only futures candles that were
COMPLETE when the signal candle closed):

  ATR        = ATR(14) of the NIFTY futures 5-minute candles (Wilder)
  stop pts   = ATR x ATR_MULT, kept between MIN_STOP_PTS and MAX_STOP_PTS
  futures stop: CALL exits when the futures trade at or below (futures at entry - stop pts),
                PUT  exits when the futures trade at or above (futures at entry + stop pts)
  candle stop:  CALL exits when a 5-min futures candle CLOSES below the signal candle's low,
                PUT  exits when one closes above the signal candle's high
  hard cap:     exit when the premium loss reaches MAX_LOSS_RUPEES (1 lot)
  R          = the ESTIMATED premium loss at the futures stop: the option is repriced
               (Black-Scholes, with the implied volatility of the entry quote) with the
               futures moved by the stop points. Without an IV: 0.5 x stop pts x quantity
               (an ATM option moves about half as much as the index). Never more than
               the hard cap.

While the trade is open (premium ticks):
  * when the premium gain reaches BREAKEVEN_AT_R x R, the stop becomes a PREMIUM stop
    at breakeven + the estimated round-trip charges; the futures and candle stops are
    then replaced by it;
  * after that the stop trails at TRAIL_LOCK_PCT % of the PEAK premium gain (it only
    ever moves up). There is no fixed target.
  * time stop: after TIME_STOP_MIN minutes the trade exits only if the gain is below
    TIME_STOP_MIN_R x R.
Every stop move (time, new level, reason) is recorded in the plan.

"Gain" is the gross premium change x quantity, measured from the entry FILL price.
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta
from typing import Any, Literal

import pandas as pd
from pydantic import BaseModel, Field

from autotrade.indicators.technicals import atr
from autotrade.options.iv import bs_price, implied_vol, years_to_expiry
from autotrade.timeutils import ensure_utc

ATR_PERIOD = 14
CANDLE = timedelta(minutes=5)
MAX_LISTED_MOVES = 500  # stop moves kept in the journal per trade (the level is always current)
DELTA_FALLBACK = 0.5

AUTO_STOP = "AUTO_STOP"  # futures moved against the position by the stop points
CANDLE_STOP = "SIGNAL_CANDLE_STOP"  # a futures candle closed beyond the signal candle
HARD_CAP = "HARD_CAP"  # premium loss reached the cap
BREAKEVEN_STOP = "BREAKEVEN_STOP"  # premium fell back to breakeven + charges
TRAIL_STOP = "TRAIL_STOP"  # premium fell back to the trailing level


def completed_candles(history: pd.DataFrame, known_at: datetime) -> pd.DataFrame:
    """Candles that had CLOSED by `known_at` (point-in-time: nothing later is used)."""
    if history.empty:
        return history
    return history[history["timestamp"] + CANDLE <= pd.Timestamp(ensure_utc(known_at))]


def atr_at(history: pd.DataFrame, known_at: datetime, period: int = ATR_PERIOD) -> tuple[float | None, int]:
    """(ATR of the candles completed by known_at, how many candles there were)."""
    done = completed_candles(history, known_at)
    if len(done) < period + 1:
        return None, len(done)
    value = atr(done.reset_index(drop=True), period).iloc[-1]
    return (None if pd.isna(value) else float(value)), len(done)


def signal_candle(history: pd.DataFrame, known_at: datetime) -> tuple[datetime, float, float] | None:
    """(start, low, high) of the candle that closed at known_at, or None."""
    if history.empty:
        return None
    start = pd.Timestamp(ensure_utc(known_at) - CANDLE)
    rows = history[history["timestamp"] == start]
    if rows.empty:
        return None
    row = rows.iloc[-1]
    return start.to_pydatetime(), float(row["low"]), float(row["high"])


def stop_points(atr_value: float, mult: float, minimum: float, maximum: float) -> tuple[float, float, str | None]:
    """(raw = ATR x mult, clamped stop points, "min"/"max" if clamped else None)."""
    raw = atr_value * mult
    if raw < minimum:
        return raw, minimum, "min"
    if raw > maximum:
        return raw, maximum, "max"
    return raw, raw, None


def estimate_risk(option_type: str, premium: float, spot: float | None, strike: float, at: datetime,
                  expiry: Any, rate_pct: float, points: float, quantity: int,
                  cap: float) -> tuple[float, str, float | None]:
    """(R in rupees, how it was estimated, IV % used or None). R is never above `cap`."""
    loss, method, iv_pct = None, "", None
    years = years_to_expiry(at, expiry) if expiry is not None else 0.0
    rate = rate_pct / 100
    vol = implied_vol(option_type, premium, spot, strike, years, rate) if spot and years > 0 else None  # type: ignore[arg-type]
    if vol is not None and spot:
        moved = spot - points if option_type == "CE" else spot + points
        now_price = bs_price(option_type, spot, strike, years, rate, vol)  # type: ignore[arg-type]
        at_stop = bs_price(option_type, moved, strike, years, rate, vol)  # type: ignore[arg-type]
        loss = max(now_price - at_stop, 0.0) * quantity
        iv_pct = round(vol * 100, 2)
        method = f"Black-Scholes repricing at IV {iv_pct:.2f}%"
    if not loss:
        loss = DELTA_FALLBACK * points * quantity
        method = f"delta {DELTA_FALLBACK:g} estimate (no implied volatility)"
    if loss > cap:
        return round(cap, 2), method + f", capped at the hard cap Rs {cap:,.0f}", iv_pct
    return round(loss, 2), method, iv_pct


def _ceil2(value: float) -> float:
    return math.ceil(round(value * 100, 6)) / 100


class C2Plan(BaseModel):
    """The stop state of one options_c2 trade. Saved on the position and the trade."""

    option_type: Literal["CE", "PE"]
    quantity: int
    entry_price: float
    entry_time: datetime
    # the automatic stop
    atr: float
    atr_period: int = ATR_PERIOD
    atr_candles: int
    atr_mult: float
    stop_points_raw: float
    stop_points: float
    clamped: str | None = None
    futures_entry: float
    futures_entry_source: str
    futures_stop: float
    signal_candle_start: datetime
    signal_low: float
    signal_high: float
    risk_r: float  # rupees
    r_method: str
    iv_pct: float | None = None
    hard_cap_rupees: float
    hard_cap_premium: float
    # trailing
    breakeven_at_r: float
    breakeven_charges: float  # estimated round-trip charges, rupees
    trail_lock_pct: float
    time_stop_min: int
    time_stop_min_r: float
    peak_gain: float = 0.0
    peak_premium: float | None = None
    peak_at: datetime | None = None
    trailing: bool = False  # True once the stop moved to breakeven
    premium_stop: float | None = None
    premium_stop_kind: Literal["BREAKEVEN", "TRAIL"] | None = None
    stop_moves: list[dict[str, Any]] = Field(default_factory=list)
    moves_not_listed: int = 0
    exit_reason: str | None = None

    @property
    def candle_stop_level(self) -> float:
        return self.signal_low if self.option_type == "CE" else self.signal_high

    def gain(self, premium: float) -> float:
        return (premium - self.entry_price) * self.quantity

    # ------------------------------------------------------------ the automatic stop (before breakeven)

    def futures_stop_hit(self, futures: float) -> bool:
        if self.trailing:
            return False
        return futures <= self.futures_stop if self.option_type == "CE" else futures >= self.futures_stop

    def candle_stop_hit(self, close: float) -> bool:
        if self.trailing:
            return False
        return close < self.signal_low if self.option_type == "CE" else close > self.signal_high

    # ------------------------------------------------------------ premium ticks

    def see_premium(self, premium: float, at: datetime) -> list[str]:
        """Update the peak and the trailing stop. Returns the moves made: [], ["BREAKEVEN"], ["TRAIL"]..."""
        gain = self.gain(premium)
        if gain > self.peak_gain:
            self.peak_gain, self.peak_premium, self.peak_at = round(gain, 2), premium, ensure_utc(at)
        moved: list[str] = []
        if not self.trailing and self.peak_gain >= self.breakeven_at_r * self.risk_r:
            self.trailing = True
            level = _ceil2(self.entry_price + self.breakeven_charges / self.quantity)
            self._move(at, "premium", level, "BREAKEVEN",
                       f"gain Rs {self.peak_gain:,.2f} reached {self.breakeven_at_r:g}R (R = Rs "
                       f"{self.risk_r:,.2f}): stop moved to breakeven + charges Rs {self.breakeven_charges:,.2f}")
            moved.append("BREAKEVEN")
        if self.trailing:
            lock = self.trail_lock_pct / 100 * self.peak_gain
            level = round(self.entry_price + lock / self.quantity, 2)
            if lock > self.breakeven_charges and level > (self.premium_stop or 0.0) + 1e-9:
                self._move(at, "premium", level, "TRAIL",
                           f"trail: keep {self.trail_lock_pct:g}% of peak gain Rs {self.peak_gain:,.2f}")
                moved.append("TRAIL")
        return moved

    def premium_exit(self, premium: float) -> str | None:
        """Hard cap first, then the breakeven / trailing premium stop."""
        if (self.entry_price - premium) * self.quantity >= self.hard_cap_rupees:
            return HARD_CAP
        if self.premium_stop is not None and premium <= self.premium_stop:
            return BREAKEVEN_STOP if self.premium_stop_kind == "BREAKEVEN" else TRAIL_STOP
        return None

    def time_stop_due(self, premium: float, at: datetime) -> bool:
        """After TIME_STOP_MIN minutes: exit only while the gain is below TIME_STOP_MIN_R x R."""
        if ensure_utc(at) < ensure_utc(self.entry_time) + timedelta(minutes=self.time_stop_min):
            return False
        return self.gain(premium) < self.time_stop_min_r * self.risk_r

    def _move(self, at: datetime, kind: str, level: float, stop_kind: Literal["BREAKEVEN", "TRAIL"] | None,
              reason: str) -> None:
        if kind == "premium":
            self.premium_stop, self.premium_stop_kind = level, stop_kind
        self.record(at, kind, level, reason)

    def record(self, at: datetime, kind: str, level: float, reason: str) -> None:
        if len(self.stop_moves) >= MAX_LISTED_MOVES:
            self.moves_not_listed += 1
            return
        self.stop_moves.append({"at": ensure_utc(at), "kind": kind, "level": round(level, 2), "reason": reason})


def build_plan(*, option_type: str, quantity: int, entry_price: float, entry_time: datetime,
               atr_value: float, atr_candles: int, atr_mult: float, min_points: float, max_points: float,
               futures_entry: float, futures_source: str, candle: tuple[datetime, float, float],
               risk: tuple[float, str, float | None], hard_cap: float, breakeven_at_r: float,
               breakeven_charges: float, trail_lock_pct: float, time_stop_min: int,
               time_stop_min_r: float) -> C2Plan:
    raw, points, clamped = stop_points(atr_value, atr_mult, min_points, max_points)
    futures_stop = futures_entry - points if option_type == "CE" else futures_entry + points
    plan = C2Plan(
        option_type=option_type, quantity=quantity, entry_price=entry_price, entry_time=ensure_utc(entry_time),
        atr=round(atr_value, 2), atr_candles=atr_candles, atr_mult=atr_mult, stop_points_raw=round(raw, 2),
        stop_points=round(points, 2), clamped=clamped, futures_entry=futures_entry,
        futures_entry_source=futures_source, futures_stop=round(futures_stop, 2),
        signal_candle_start=candle[0], signal_low=candle[1], signal_high=candle[2],
        risk_r=risk[0], r_method=risk[1], iv_pct=risk[2], hard_cap_rupees=hard_cap,
        hard_cap_premium=round(max(entry_price - hard_cap / quantity, 0.0), 2), breakeven_at_r=breakeven_at_r,
        breakeven_charges=round(breakeven_charges, 2), trail_lock_pct=trail_lock_pct,
        time_stop_min=time_stop_min, time_stop_min_r=time_stop_min_r, peak_premium=entry_price)
    clamp_note = f", clamped to the {clamped}imum" if clamped else ""
    plan.record(entry_time, "futures", plan.futures_stop,
                f"initial ATR stop: futures {futures_entry:.2f} {'-' if option_type == 'CE' else '+'} "
                f"{points:.2f} pts (ATR {atr_value:.2f} x {atr_mult:g} = {raw:.2f}{clamp_note})")
    plan.record(entry_time, "candle", plan.candle_stop_level,
                f"signal candle {'low' if option_type == 'CE' else 'high'}: exit on a 5-min futures close "
                f"{'below' if option_type == 'CE' else 'above'} it")
    plan.record(entry_time, "premium_cap", plan.hard_cap_premium,
                f"hard cap: premium loss Rs {hard_cap:,.0f} per lot")
    return plan
