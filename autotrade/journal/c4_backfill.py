"""HINDSIGHT view: what options_c4 WOULD have done on stored futures candles. Read-only.

This is an estimate, NOT a record of trades. The entry rules, the limits between trades and the
stop / trailing rules are the real ones (trend_continuation.py, track_c4.py, c2_rules.py), used
candle by candle without looking ahead. Option prices were not stored, so they are ESTIMATED:
  * the option costs NOMINAL_PREMIUM at entry and moves DELTA (0.5) rupees per futures point;
    time decay, volatility changes and the real bid/ask spread are ignored
  * entry at the next candle's open, plus the normal slippage setting; charges included
  * inside a candle the BAD side (toward the stop) is assumed to come first
So the list of entries and exits is fairly reliable; the rupee results are only a rough idea.
"""

from __future__ import annotations

from collections import Counter
from datetime import date, datetime

import pandas as pd
from pydantic import BaseModel

from autotrade.config import Settings
from autotrade.execution.costs import round_trip_charges
from autotrade.indicators.technicals import atr
from autotrade.journal.skip_codes import skip_code
from autotrade.options.c2_rules import (ATR_PERIOD, AUTO_STOP, BREAKEVEN_STOP, CANDLE_STOP, HARD_CAP, TRAIL_STOP, C2Plan,
                                        build_plan, estimate_risk, stop_points)
from autotrade.options.executor import options_charge_rates
from autotrade.risk.loss_precheck import worst_case_check
from autotrade.strategy.near_miss import in_window
from autotrade.strategy.trend_continuation import (CANDLE, TrendContinuationConfig, continuation_flags,
                                                   cooldown_until, indicators, leg_already_used, leg_starts)
from autotrade.timeutils import IST, ensure_utc

NOMINAL_PREMIUM = 150.0  # rupees per unit: a typical NIFTY ATM weekly option
DELTA = 0.5
LOT_SIZE = 65
HINDSIGHT_NOTE = (
    "HINDSIGHT, NOT REAL TRADES: options_c4 rules replayed on stored futures candles with today's settings.\n"
    f"Option prices are ESTIMATED (premium Rs {NOMINAL_PREMIUM:g}, {DELTA:g} rupee per futures point, no time "
    "decay); rupee results are only a rough idea.")


class HindsightTrade(BaseModel):
    symbol: str
    option_type: str
    entry_time: datetime
    exit_time: datetime
    futures_entry: float
    futures_exit: float
    stop_points: float
    exit_reason: str
    net_pnl: float  # estimated, after charges

    def line(self) -> str:
        start, end = self.entry_time.astimezone(IST), self.exit_time.astimezone(IST)
        move = self.futures_exit - self.futures_entry
        return (f"{start:%d %b %H:%M} -> {end:%H:%M}  buy {'CALL' if self.option_type == 'CE' else 'PUT '}  futures "
                f"{self.futures_entry:.2f} -> {self.futures_exit:.2f} ({move:+.2f}), stop {self.stop_points:g} pts, "
                f"{self.exit_reason:<18} est. net Rs {self.net_pnl:+,.0f}")


class Blocked(BaseModel):
    at: datetime
    side: str
    reason: str

    def line(self) -> str:
        return f"{self.at.astimezone(IST):%d %b %H:%M}  {self.side:<5} not taken: {self.reason}"


class Hindsight(BaseModel):
    signals: int = 0
    trades: list[HindsightTrade] = []
    blocked: list[Blocked] = []

    def merge(self, other: "Hindsight") -> None:
        self.signals += other.signals
        self.trades = sorted([*self.trades, *other.trades], key=lambda t: t.entry_time)
        self.blocked = sorted([*self.blocked, *other.blocked], key=lambda b: b.at)


class _Open:
    """The simulated position: the real C2Plan plus the estimated premium."""

    def __init__(self, plan: C2Plan, premium: float) -> None:
        self.plan, self.premium0 = plan, premium
        self.sign = 1 if plan.option_type == "CE" else -1

    def premium(self, futures: float) -> float:
        return max(self.premium0 + self.sign * DELTA * (futures - self.plan.futures_entry), 0.05)

    def futures_at(self, premium: float) -> float:
        return self.plan.futures_entry + self.sign * (premium - self.premium0) / DELTA

    def stop_hit(self, futures: float) -> tuple[str, float] | None:
        """(reason, futures level) of the first stop reached on the way to `futures`, or None."""
        plan, premium, hits = self.plan, self.premium(futures), []
        if plan.futures_stop_hit(futures):
            hits.append((AUTO_STOP, plan.futures_stop))
        if (plan.entry_price - premium) * plan.quantity >= plan.hard_cap_rupees:
            hits.append((HARD_CAP, self.futures_at(plan.hard_cap_premium)))
        if plan.premium_stop is not None and premium <= plan.premium_stop:
            hits.append((BREAKEVEN_STOP if plan.premium_stop_kind == "BREAKEVEN" else TRAIL_STOP,
                         self.futures_at(plan.premium_stop)))
        return max(hits, key=lambda h: self.sign * h[1]) if hits else None  # the nearest level is hit first

    def see_candle(self, row: pd.Series, end: datetime) -> tuple[str, float] | None:
        """One whole candle while the position is open: bad side first, then the good side, then
        the close. Returns (reason, futures price) if a stop was hit."""
        bad, good = (row["low"], row["high"]) if self.sign == 1 else (row["high"], row["low"])
        for price in (row["open"], bad):
            hit = self.stop_hit(price)
            if hit:  # an open already beyond the stop fills at the open, not at the stop
                return hit[0], price if price == row["open"] else hit[1]
            self.plan.see_premium(self.premium(price), end)
        self.plan.see_premium(self.premium(good), end)
        return self.stop_hit(row["close"])


def simulate(symbol: str, candles: pd.DataFrame, settings: Settings, days: set[date],
             skip_days: set[date] = frozenset(), lot_size: int = LOT_SIZE) -> Hindsight:  # type: ignore[assignment]
    """Replay options_c4 on `days`. Earlier candles only warm up the indicators.
    `skip_days`: expiry days without new trades (c4_expiry_day_mode = skip)."""
    result = Hindsight()
    if candles.empty:
        return result
    s, cfg = settings, TrendContinuationConfig.from_settings(settings)
    ind = indicators(candles.reset_index(drop=True), cfg)
    flags = continuation_flags(ind, cfg)
    atr_values = atr(ind, ATR_PERIOD)
    legs = leg_starts(ind["ema_fast"], ind["ema_slow"], ind["timestamp"])
    rates = options_charge_rates(s)
    day: date | None = None
    count, realised = 0, 0.0
    held: _Open | None = None
    pending: tuple[int, str] | None = None  # (signal row, "CE" / "PE"): filled at the next open
    last_entry: datetime | None = None
    last_exit: datetime | None = None

    def close(reason: str, futures: float, at: datetime) -> None:
        nonlocal held, realised, last_exit
        assert held is not None
        plan, slip = held.plan, s.options_slippage_pct / 100
        price = max(round(held.premium(futures) * (1 - slip), 2), 0.05)
        net = (price - plan.entry_price) * plan.quantity - round_trip_charges(
            plan.quantity, plan.entry_price, price, rates).total
        realised += net
        last_exit = at
        result.trades.append(HindsightTrade(
            symbol=symbol, option_type=plan.option_type, entry_time=plan.entry_time, exit_time=at,
            futures_entry=plan.futures_entry, futures_exit=round(futures, 2), stop_points=plan.stop_points,
            exit_reason=reason, net_pnl=round(net, 2)))
        held = None

    for i in ind.index:
        row = ind.loc[i]
        start = ensure_utc(row["timestamp"].to_pydatetime())
        end = start + CANDLE
        today = start.astimezone(IST).date()
        if today != day:
            if held is not None:  # yesterday's candles stopped before 15:15
                close("END_OF_CANDLES", float(ind.at[i - 1, "close"]),
                      ensure_utc(ind.at[i - 1, "timestamp"].to_pydatetime()) + CANDLE)
            day, count, realised, pending = today, 0, 0.0, None
        if today not in days:
            continue

        if pending is not None:  # the signal candle closed just before this candle opened
            signal_row, kind = pending
            pending = None
            plan, reason = _open_plan(s, ind, atr_values, signal_row, kind, float(row["open"]), start, realised,
                                      rates, lot_size)
            if plan is None:
                result.blocked.append(Blocked(at=start, side="LONG" if kind == "CE" else "SHORT", reason=reason))
            else:
                held, last_entry, count = _Open(plan, NOMINAL_PREMIUM), start, count + 1

        if held is not None:
            hit = held.see_candle(row, end)
            closing = float(row["close"])
            opposite = flags.at[i, "short_cross"] if held.sign == 1 else flags.at[i, "cross"]
            if hit:
                close(hit[0], hit[1], start + CANDLE / 2)  # somewhere inside this candle
            elif opposite:
                close("OPPOSITE_CROSS", closing, end)
            elif held.plan.candle_stop_hit(closing):
                close(CANDLE_STOP, closing, end)
            elif held.plan.time_stop_due(held.premium(closing), end):
                close("TIME_STOP", closing, end)
            elif end.astimezone(IST).time() >= s.options_square_off_time:
                close("SQUARE_OFF", closing, end)

        if not (flags.at[i, "all_long"] or flags.at[i, "all_short"]):
            continue
        side = "LONG" if flags.at[i, "all_long"] else "SHORT"
        result.signals += 1
        holding = held is not None or last_exit == end  # an exit AT this close is still being filled
        reason = _block_reason(s, end, holding, count, realised, today in skip_days, last_entry, last_exit, legs[i])
        if reason is None:
            pending = (int(i), "CE" if side == "LONG" else "PE")
        else:
            result.blocked.append(Blocked(at=end, side=side, reason=reason))
    if held is not None:
        close("END_OF_CANDLES", float(ind["close"].iloc[-1]),
              ensure_utc(ind["timestamp"].iloc[-1].to_pydatetime()) + CANDLE)
    return result


def _block_reason(s: Settings, end: datetime, holding: bool, count: int, realised: float, skip_day: bool,
                  last_entry: datetime | None, last_exit: datetime | None, leg_start: datetime) -> str | None:
    """The same limits, in the same order, as OptionsC4Track._entry_block_reason."""
    first, last = s.options_c4_entry_start_time, s.options_c4_entry_end_time
    if realised <= -s.options_c4_daily_max_loss:
        return "daily max loss reached"
    if holding:
        return "max 1 open options position"
    if not in_window(end, first, last):
        return f"outside options entry window {first:%H:%M}-{last:%H:%M}"
    if count >= s.options_c4_max_trades_per_day:
        return f"max {s.options_c4_max_trades_per_day} trades per day reached"
    if skip_day:
        return "options expiry day (c4_expiry_day_mode = skip)"
    until = cooldown_until(last_exit, s.options_c4_cooldown_candles)
    if until is not None and end < until:
        return f"cooldown: waiting {s.options_c4_cooldown_candles} full candles after the last exit"
    if leg_already_used(last_entry, leg_start):
        return "trend leg already used"
    return None


def _open_plan(s: Settings, ind: pd.DataFrame, atr_values: pd.Series, i: int, kind: str, futures: float,
               at: datetime, realised: float, rates, lot_size: int) -> tuple[C2Plan | None, str]:
    """The real stop plan for an entry at `futures`, or (None, why not)."""
    value = float(atr_values.iloc[i]) if pd.notna(atr_values.iloc[i]) else 0.0
    if value <= 0:
        return None, f"ATR({ATR_PERIOD}) not available"
    fill = round(NOMINAL_PREMIUM * (1 + s.options_slippage_pct / 100), 2)
    cap = s.options_c4_max_loss_rupees
    _, points, _ = stop_points(value, s.options_c4_atr_mult, s.options_c4_min_stop_pts, s.options_c4_max_stop_pts)
    risk = estimate_risk(kind, NOMINAL_PREMIUM, None, futures, at, None, 0.0, points, lot_size, cap)
    candle = (ind.at[i, "timestamp"].to_pydatetime(), float(ind.at[i, "low"]), float(ind.at[i, "high"]))
    plan = build_plan(
        option_type=kind, quantity=lot_size, entry_price=fill, entry_time=at, atr_value=value, atr_candles=i + 1,
        atr_mult=s.options_c4_atr_mult, min_points=s.options_c4_min_stop_pts, max_points=s.options_c4_max_stop_pts,
        futures_entry=futures, futures_source="next candle open", candle=candle, risk=risk, hard_cap=cap,
        breakeven_at_r=s.options_c4_breakeven_at_r,
        breakeven_charges=round_trip_charges(lot_size, fill, fill, rates).total,
        trail_lock_pct=s.options_c4_trail_lock_pct, time_stop_min=s.options_c4_time_stop_min,
        time_stop_min_r=s.options_c4_time_stop_min_r)
    check = worst_case_check("LONG", fill, max(round(fill - plan.risk_r / lot_size, 2), 0.05), lot_size, realised,
                             s.options_c4_daily_max_loss, rates, s.options_slippage_pct,
                             stop_buffer_pct=s.options_c4_sl_slippage_buffer_pct)
    return (None, check.reason()) if check.blocked else (plan, "")


def format_hindsight(h: Hindsight, show_all: bool = False) -> str:
    out = ["", "--- options_c4 BACKFILL ---", HINDSIGHT_NOTE,
           f"Signals (all rules true): {h.signals}; entries that would have been made: {len(h.trades)}"]
    out += [f"  {t.line()}" for t in h.trades]
    if h.trades:
        won = sum(t.net_pnl > 0 for t in h.trades)
        out.append(f"  Estimated total after charges: Rs {sum(t.net_pnl for t in h.trades):+,.0f} "
                   f"({won} won, {len(h.trades) - won} lost). A handful of trades proves nothing.")
    if h.blocked:
        codes = Counter(skip_code(b.reason) for b in h.blocked)
        out.append("Signals not taken: " + ", ".join(f"{code} {n}" for code, n in codes.most_common()))
        out += [f"  {b.line()}" for b in (h.blocked if show_all else h.blocked[:20])]
        if not show_all and len(h.blocked) > 20:
            out.append(f"  ... and {len(h.blocked) - 20} more (add --all to list them)")
    return "\n".join(out)
