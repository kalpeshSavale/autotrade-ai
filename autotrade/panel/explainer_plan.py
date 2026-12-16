"""What an options track would do with a complete setup: its option, stop, target and maximum loss.

READ ONLY: numbers for the Market Explainer, calculated with the tracks' own functions
(options/c2_rules.py, risk/loss_precheck.py, execution/costs.py) and settings. Nothing here
creates an order. The premium is the last stored price, so the numbers are estimates: a real
paper fill is at the best ask of its own moment.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime

import pandas as pd

from autotrade.config import Settings
from autotrade.db.models import OPTIONS_C2_TRACK, OPTIONS_C3_TRACK, OPTIONS_C4_TRACK
from autotrade.execution.costs import round_trip_charges
from autotrade.options.c2_rules import atr_at, build_plan, estimate_risk, signal_candle, stop_points
from autotrade.options.executor import options_charge_rates
from autotrade.options.profiles import PROFILES
from autotrade.panel.explainer_rules import Side, num
from autotrade.panel.explainer_text import Msg, msg
from autotrade.risk.loss_precheck import WorstCaseCheck, worst_case_check

OWN_PREFIX = {OPTIONS_C2_TRACK: "options_c2_", OPTIONS_C4_TRACK: "options_c4_"}


@dataclass
class Quote:
    """The last stored premium of one option contract."""

    symbol: str
    expiry: date
    strike: float
    premium: float | None = None
    at: datetime | None = None  # the moment of that price


def option_symbol(expiry: date, strike: float, side: Side, underlying: str = "NIFTY") -> str:
    """The exchange's name of the contract: NIFTY22DEC2625950PE."""
    return f"{underlying}{expiry:%d%b%y}".upper() + f"{strike:.2f}".rstrip("0").rstrip(".") + (
        "CE" if side == "LONG" else "PE")


def _loss_messages(check: WorstCaseCheck) -> Msg:
    return msg("max_loss", total=num(check.worst_case, 0), stop=num(check.stop_loss_rupees, 0),
               charges=num(check.charges, 0), slippage=num(check.slippage, 0))


def _daily_block(check: WorstCaseCheck) -> list[Msg]:
    """The trader's own check before every entry: could this trade break the daily limit?"""
    if not check.blocked:
        return []
    return [msg("block_daily_loss", loss=num(check.loss_if_stopped, 0), limit=num(check.daily_max_loss, 0))]


def plan_messages(track: str, settings: Settings, side: Side, quote: Quote, quantity: int, candles: pd.DataFrame,
                  candle_end: datetime, realised_today: float) -> list[Msg]:
    """Stop, target, breakeven / trailing and maximum loss for a setup on the candle that closed at
    `candle_end`. `candles`: futures candles; only those closed by then are used."""
    premium = quote.premium
    if premium is None or premium <= 0:
        return []
    if track in OWN_PREFIX:
        return _automatic_stop(track, settings, side, quote, premium, quantity, candles, candle_end, realised_today)
    if track == OPTIONS_C3_TRACK:
        return [msg("c3_no_stop", rupees=num(premium * quantity, 0)),
                msg("time_exit", minutes=settings.options_time_stop_min)]
    gap = settings.options_sl_rupees / quantity
    stop = round(max(premium - gap, 0.05), 2)
    check = worst_case_check("LONG", premium, stop, quantity, realised_today, settings.options_daily_max_loss,
                             options_charge_rates(settings), settings.options_slippage_pct,
                             stop_buffer_pct=settings.options_sl_slippage_buffer_pct)
    return [msg("c_stop", stop=num(stop), rupees=num(check.stop_loss_rupees, 0)),
            msg("c_target", target=num(premium + settings.options_target_multiple * gap),
                multiple=f"{settings.options_target_multiple:g}"),
            msg("time_exit", minutes=settings.options_time_stop_min), _loss_messages(check), *_daily_block(check)]


def _automatic_stop(track: str, settings: Settings, side: Side, quote: Quote, premium: float, quantity: int,
                    candles: pd.DataFrame, candle_end: datetime, realised_today: float) -> list[Msg]:
    """options_c2 / options_c4: the ATR or signal-candle stop, hard cap, breakeven and trailing."""

    def own(name: str) -> float:
        return getattr(settings, OWN_PREFIX[track] + name)

    atr_value, count = atr_at(candles, candle_end)
    candle = signal_candle(candles, candle_end)
    if atr_value is None or atr_value <= 0 or candle is None:
        return [msg("warming_up")]
    kind = "CE" if side == "LONG" else "PE"
    futures = float(candles[candles["timestamp"] == pd.Timestamp(candle[0])]["close"].iloc[-1])
    points = stop_points(atr_value, own("atr_mult"), own("min_stop_pts"), own("max_stop_pts"))[1]
    risk = estimate_risk(kind, premium, None, quote.strike, candle_end, quote.expiry,
                         settings.options_risk_free_rate_pct, points, quantity, own("max_loss_rupees"))
    rates = options_charge_rates(settings)
    charges = round_trip_charges(quantity, premium, premium, rates).total
    plan = build_plan(
        option_type=kind, quantity=quantity, entry_price=premium, entry_time=candle_end, atr_value=atr_value,
        atr_candles=count, atr_mult=own("atr_mult"), min_points=own("min_stop_pts"), max_points=own("max_stop_pts"),
        futures_entry=futures, futures_source="signal candle close", candle=candle, risk=risk,
        hard_cap=own("max_loss_rupees"), breakeven_at_r=own("breakeven_at_r"), breakeven_charges=charges,
        trail_lock_pct=own("trail_lock_pct"), time_stop_min=int(own("time_stop_min")),
        time_stop_min_r=own("time_stop_min_r"))
    limit = PROFILES[track].daily_max_loss(settings) or 0.0

    def worst(stop_premium: float) -> WorstCaseCheck:
        return worst_case_check("LONG", premium, max(round(stop_premium, 2), 0.05), quantity, realised_today, limit,
                                rates, settings.options_slippage_pct, stop_buffer_pct=own("sl_slippage_buffer_pct"))

    up = side == "LONG"
    return [
        msg("atr_stop", level=num(plan.futures_stop), points=num(plan.stop_points, 1), futures=num(futures),
            atr=num(plan.atr, 1), mult=f"{plan.atr_mult:g}", low=f"{own('min_stop_pts'):g}",
            high=f"{own('max_stop_pts'):g}"),
        msg("candle_stop", direction=msg("w_below" if up else "w_above"), edge=msg("w_low" if up else "w_high"),
            level=num(plan.candle_stop_level)),
        msg("hard_cap", level=num(plan.hard_cap_premium), rupees=num(plan.hard_cap_rupees, 0)),
        msg("risk_r", risk=num(plan.risk_r, 0)),
        msg("no_target"),
        msg("breakeven", gain=num(plan.breakeven_at_r * plan.risk_r, 0), r=f"{plan.breakeven_at_r:g}",
            level=num(premium + charges / quantity), lock=f"{plan.trail_lock_pct:g}"),
        msg("time_exit_r", minutes=plan.time_stop_min, r=f"{plan.time_stop_min_r:g}"),
        _loss_messages(worst(plan.hard_cap_premium)),
        *_daily_block(worst(premium - plan.risk_r / quantity)),  # the track checks with R, not the hard cap
    ]
