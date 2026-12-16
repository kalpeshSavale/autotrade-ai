"""The rules of the Market Explainer: indicator values in, sentences (Msg) out. PURE functions:
no database, no internet, no AI, and nothing here can place or change a trade.

The entry conditions are NOT written again here. They come from the strategies' own functions
(strategy/ema_vwap_rsi.py rule_conditions, strategy/trend_continuation.py continuation_flags), so
the checklist always agrees with the trader. Every value belongs to a CLOSED candle and uses only
that candle and earlier ones: no look-ahead.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any, Literal

import pandas as pd

from autotrade.panel.explainer_text import Msg, msg
from autotrade.strategy.ema_vwap_rsi import EmaVwapRsiConfig
from autotrade.strategy.near_miss import in_window
from autotrade.strategy.trend_continuation import TrendContinuationConfig
from autotrade.timeutils import IST, ensure_utc

Side = Literal["LONG", "SHORT"]
Bias = Literal["up", "down", "none"]
Window = tuple[time, time]
CANDLE = timedelta(minutes=5)
NEEDED = ("ema_fast", "ema_slow", "vwap", "rsi", "volume_avg")
HIGH_VOLUME, LOW_VOLUME = 1.5, 0.8


@dataclass
class Check:
    """One line of the checklist: met or not, and what is (still) missing."""

    name: str
    ok: bool
    text: Msg


def clock(at: datetime) -> str:
    return ensure_utc(at).astimezone(IST).strftime("%H:%M")


def num(value: float, digits: int = 2) -> str:
    return f"{value:,.{digits}f}"


def ready(row: pd.Series) -> bool:
    return not any(pd.isna(row[name]) for name in NEEDED)


def volume_ratio(row: pd.Series) -> float | None:
    average = row["volume_avg"]
    return None if pd.isna(average) or average <= 0 else float(row["volume"] / average)


def ratio_texts(ratio: float, need: float) -> tuple[str, str]:
    """("1.2", "1.5"); more digits if the two would look equal ("1.498", "1.500")."""
    for digits in (1, 2, 3):
        if round(ratio, digits) != round(need, digits):
            break
    return f"{ratio:.{digits}f}", f"{need:.{digits}f}"


# ---------------------------------------------------------------- what is happening

def trend_word(row: pd.Series) -> Msg:
    fast, slow = row["ema_fast"], row["ema_slow"]
    return msg("w_up" if fast > slow else "w_down" if fast < slow else "w_flat")


def vwap_word(row: pd.Series) -> Msg:
    close, vwap = row["close"], row["vwap"]
    return msg("w_side_above" if close > vwap else "w_side_below" if close < vwap else "w_side_at")


def trend_messages(row: pd.Series, flags: pd.Series, cfg: EmaVwapRsiConfig) -> list[Msg]:
    fast, slow = float(row["ema_fast"]), float(row["ema_slow"])
    names = {"fast": cfg.ema_fast, "slow": cfg.ema_slow}
    if fast == slow:
        found = [msg("trend_flat", **names)]
    else:
        found = [msg("trend_up" if fast > slow else "trend_down", gap=num(abs(fast - slow), 1), **names)]
    return found + [msg(name, **names) for name in ("cross_up", "cross_down") if bool(flags[name])]


def vwap_message(row: pd.Series) -> Msg:
    gap = float(row["close"] - row["vwap"])
    if gap == 0:
        return msg("vwap_at")
    return msg("vwap_above" if gap > 0 else "vwap_below", pct=num(abs(gap) / float(row["vwap"]) * 100),
               points=num(abs(gap), 1))


def rsi_message(value: float) -> Msg:
    key = ("rsi_very_high" if value >= 70 else "rsi_high" if value >= 55 else "rsi_middle" if value > 45
           else "rsi_low" if value > 30 else "rsi_very_low")
    return msg(key, rsi=num(value, 0))


def volume_messages(row: pd.Series, lot_size: int | None, period: int = 20) -> list[Msg]:
    """`lot_size`: futures (volume is in quantity); None: shares."""
    ratio = volume_ratio(row)
    if ratio is None:
        return [msg("volume_none")]
    if ratio >= HIGH_VOLUME:
        move = row["close"] - row["open"]
        key = "volume_high_buyers" if move > 0 else "volume_high_sellers" if move < 0 else "volume_high_even"
    else:
        key = "volume_low" if ratio < LOW_VOLUME else "volume_normal"
    volume = float(row["volume"])
    values = {"volume": num(volume, 0), "average": num(float(row["volume_avg"]), 0), "n": period}
    units = (msg("volume_units_futures", lots=num(volume / lot_size, 0), lot=lot_size, **values) if lot_size
             else msg("volume_units_shares", **values))
    return [msg(key, ratio=num(ratio, 1)), units]


def range_message(close: float, high: float, low: float) -> Msg:
    return msg("day_range", below_high=num(high - close, 1), high=num(high), above_low=num(close - low, 1),
               low=num(low))


def time_message(candle_end: datetime, window: Window, close: time) -> Msg:
    now, (start, end) = ensure_utc(candle_end).astimezone(IST).time(), window
    if now < start:
        return msg("time_before", time=clock(candle_end), start=f"{start:%H:%M}")
    if now <= end:
        return msg("time_open", time=clock(candle_end), end=f"{end:%H:%M}")
    return msg("time_after", time=clock(candle_end), end=f"{end:%H:%M}", close=f"{close:%H:%M}")


def expiry_message(today: date, expiry: date | None, is_expiry_day: bool) -> Msg | None:
    if is_expiry_day or expiry == today:
        return msg("expiry_today")
    if expiry is None or expiry < today:
        return None
    return msg("expiry_not_today", expiry=f"{expiry.day} {expiry:%b}", days=(expiry - today).days)


def snapshot(row: pd.Series, flags: pd.Series, day_high: float, day_low: float, cfg: EmaVwapRsiConfig,
             lot_size: int | None) -> list[Msg]:
    """The plain-language picture of one closed candle."""
    if not ready(row):
        return [msg("warming_up")]
    return [*trend_messages(row, flags, cfg), vwap_message(row), rsi_message(float(row["rsi"])),
            *volume_messages(row, lot_size, cfg.volume_avg_period),
            range_message(float(row["close"]), day_high, day_low)]


# ---------------------------------------------------------------- bias

def bias(row: pd.Series) -> Bias:
    """All three signs must agree: EMA trend, side of VWAP and RSI above / below 50."""
    if not ready(row):
        return "none"
    if row["ema_fast"] > row["ema_slow"] and row["close"] > row["vwap"] and row["rsi"] > 50:
        return "up"
    if row["ema_fast"] < row["ema_slow"] and row["close"] < row["vwap"] and row["rsi"] < 50:
        return "down"
    return "none"


def bias_reason(row: pd.Series) -> Msg:
    if not ready(row):
        return msg("warming_up")
    rsi, kind = num(float(row["rsi"]), 0), bias(row)
    if kind != "none":
        return msg(f"bias_{kind}_why", rsi=rsi)
    return msg("bias_none_why", trend=trend_word(row), side=vwap_word(row), rsi=rsi)


# ---------------------------------------------------------------- checklist

def _direction(side: Side) -> Msg:
    return msg("w_above" if side == "LONG" else "w_below")


def _shared_checks(row: pd.Series, side: Side, vwap_ok: bool, rsi_ok: bool, volume_ok: bool,
                   band: tuple[float, float], need: float) -> list[Check]:
    ratio, needed = ratio_texts(volume_ratio(row) or 0.0, need)
    close, vwap = num(float(row["close"])), num(float(row["vwap"]))
    limits = {"low": f"{band[0]:g}", "high": f"{band[1]:g}", "rsi": num(float(row["rsi"]), 1)}
    return [
        Check("vwap", vwap_ok, msg("vwap_ok", vwap=vwap) if vwap_ok
              else msg("vwap_missing", vwap=vwap, close=close, direction=_direction(side))),
        Check("rsi", rsi_ok, msg("rsi_ok" if rsi_ok else "rsi_missing", **limits)),
        Check("volume", volume_ok, msg("volume_ok" if volume_ok else "volume_missing", ratio=ratio, need=needed)),
    ]


def window_check(candle_end: datetime, window: Window) -> Check:
    values = {"start": f"{window[0]:%H:%M}", "end": f"{window[1]:%H:%M}"}
    if in_window(candle_end, *window):
        return Check("window", True, msg("window_ok", **values))
    return Check("window", False, msg("window_missing", time=clock(candle_end), **values))


def cross_checks(row: pd.Series, flags: pd.Series, side: Side, cfg: EmaVwapRsiConfig, window: Window) -> list[Check]:
    """options_c (and c2 / c3, equity_a): `flags` = one row of rule_conditions()."""
    up = side == "LONG"
    cross = bool(flags["cross_up" if up else "cross_down"])
    band = (cfg.rsi_long_min, cfg.rsi_long_max) if up else (cfg.rsi_short_min, cfg.rsi_short_max)
    return [
        Check("cross", cross, msg("cross_ok") if cross else msg(
            "cross_missing", fast=cfg.ema_fast, slow=cfg.ema_slow, direction=msg("w_up" if up else "w_down"))),
        *_shared_checks(row, side, bool(flags["above_vwap" if up else "below_vwap"]),
                        bool(flags["rsi_long_ok" if up else "rsi_short_ok"]), bool(flags["volume_ok"]), band,
                        cfg.volume_multiplier),
        window_check(ensure_utc(row["timestamp"]) + CANDLE, window)]


def continuation_checks(row: pd.Series, previous: pd.Series | None, flags: pd.Series, side: Side,
                        cfg: TrendContinuationConfig, window: Window) -> list[Check]:
    """options_c4: `flags` = one row of continuation_flags(); `previous` = the candle before."""
    up = side == "LONG"
    trend = bool(flags["trend_up" if up else "trend_down"])
    pullback, resume = bool(flags["pullback"]), bool(flags["resume_up" if up else "resume_down"])
    level = num(float(previous["high" if up else "low"])) if previous is not None else "-"
    band = (cfg.rsi_long_min, cfg.rsi_long_max) if up else (cfg.rsi_short_min, cfg.rsi_short_max)
    return [
        Check("trend", trend, msg("trend_ok", n=cfg.trend_candles) if trend else msg(
            "trend_missing", fast=cfg.ema_fast, slow=cfg.ema_slow, n=cfg.trend_candles, direction=_direction(side))),
        Check("pullback", pullback, msg("pullback_ok", fast=cfg.ema_fast, n=cfg.pullback_candles) if pullback
              else msg("pullback_missing", fast=cfg.ema_fast, n=cfg.pullback_candles,
                       ema=num(float(row["ema_fast"])))),
        Check("resume", resume, msg("resume_ok", level=level) if resume else msg(
            "resume_missing", level=level, close=num(float(row["close"])), direction=_direction(side))),
        *_shared_checks(row, side, bool(flags["above_vwap" if up else "below_vwap"]),
                        bool(flags["rsi_ok" if up else "short_rsi_ok"]), bool(flags["volume_ok"]), band,
                        cfg.volume_multiplier),
        window_check(ensure_utc(row["timestamp"]) + CANDLE, window)]


def cooldown_check(until: datetime | None, at: datetime, candles: int) -> Check:
    if until is not None and ensure_utc(at) < until:
        return Check("cooldown", False, msg("cooldown_missing", n=candles, until=clock(until)))
    return Check("cooldown", True, msg("cooldown_ok"))


def leg_check(used: bool) -> Check:
    return Check("leg", not used, msg("leg_missing" if used else "leg_ok"))


def complete(checks: list[Check]) -> bool:
    return bool(checks) and all(c.ok for c in checks)


def met(checks: list[Check]) -> int:
    return sum(c.ok for c in checks)


def pick_side(long: list[Check], short: list[Check], kind: Bias) -> Side:
    """Which side to show: a complete setup, else the bias, else the side with more conditions
    met (a tie: CALL)."""
    if complete(long):
        return "LONG"
    if complete(short):
        return "SHORT"
    if kind != "none":
        return "LONG" if kind == "up" else "SHORT"
    return "SHORT" if met(short) > met(long) else "LONG"


# ---------------------------------------------------------------- honesty + timeline

def record_messages(trades: int, win_rate: float | None, net: float, expectancy: float | None, excluded_days: int,
                    experiment: bool, minimum: int) -> list[Msg]:
    if trades == 0 or win_rate is None or expectancy is None:
        found = [msg("record_none")]
    else:
        found = [msg("record", trades=trades, win_rate=num(win_rate, 0), net=f"{net:+,.2f}",
                     expectancy=f"{expectancy:+,.2f}")]
    if excluded_days:
        found.append(msg("record_excluded", days=excluded_days))
    if experiment:
        found.append(msg("experiment"))
    return [*found, msg("not_proven" if trades < minimum else "enough_trades", minimum=minimum)]


def timeline_messages(row: pd.Series, tracks: list[tuple[str, Side, list[Check], bool]]) -> list[Msg]:
    """One line for one candle. `tracks`: (name, side, its checklist, options track?)."""
    if not ready(row):
        return [msg("line_warming")]
    found = [msg("line", bias=msg(f"bias_{bias(row)}"), trend=trend_word(row), side=vwap_word(row),
                 rsi=num(float(row["rsi"]), 0), ratio=num(volume_ratio(row) or 0.0, 1))]
    for name, side, checks, options in tracks:
        if complete(checks):
            label: Any = ("CALL" if side == "LONG" else "PUT") if options else "BUY"
            found.append(msg("line_setup", track=name, side=label))
        else:
            found.append(msg("line_progress", track=name, done=met(checks), total=len(checks)))
    return found
