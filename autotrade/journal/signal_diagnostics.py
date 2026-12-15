"""Why were there (no) signals? Recompute the entry conditions from STORED candles.

For every 5-minute candle in a date range the same indicators and rules as the live
trader are applied (autotrade/strategy/ema_vwap_rsi.py), then:
  * every candle with a fresh EMA cross is listed with the condition(s) that failed,
  * failed conditions are counted,
  * "near misses" (exactly one condition false) are counted and listed.

READ-ONLY: it reads stored candles (and the known market holidays) and writes nothing.

Good to know:
  * It uses TODAY'S strategy settings. If they changed since, past days are judged by
    the new rules.
  * A candle the live trader saw only partly (started mid-candle) never gives a signal
    there; stored candles do not show that, so it is judged here like any other.
  * Other reasons for "no trade" (feed down, max positions, loss limits, ...) are not
    conditions of the signal; see scripts/journal_report.py for skipped signals.
"""

from __future__ import annotations

import re
from collections import Counter
from datetime import date, datetime, time, timedelta
from typing import Any, Iterable

import pandas as pd
from pydantic import BaseModel

from autotrade.config import Settings
from autotrade.data.nifty50 import load_nifty50_symbols
from autotrade.data.warmup import LOOKBACK_CALENDAR_DAYS
from autotrade.db.models import EQUITY_TRACK, OPTIONS_TRACK
from autotrade.indicators.technicals import add_indicators
from autotrade.options.contracts import Contract, OptionsSetupError, choose_future, parse_expiry
from autotrade.options.setup import _holidays
from autotrade.strategy.ema_vwap_rsi import EmaVwapRsiConfig, condition_flags, rule_conditions
from autotrade.strategy.near_miss import CONDITIONS, CROSS, ConditionCheck, check_conditions, in_window
from autotrade.timeutils import IST, ensure_utc

INTERVAL = timedelta(minutes=5)
MAX_NO_CROSS_LINES = 40  # near misses without a cross can be very many; counts are always complete


class CandleCheck(BaseModel):
    """One side (LONG / SHORT) of one candle, with the indicator values behind the result."""

    symbol: str
    start: datetime  # candle start, UTC
    check: ConditionCheck
    close: float
    vwap: float
    rsi: float
    volume_ratio: float  # volume / average of the previous candles

    def line(self) -> str:
        begin = ensure_utc(self.start).astimezone(IST)
        gap = (self.close - self.vwap) / self.vwap * 100
        result = "ALL TRUE -> signal" if not self.check.failed else "failed: " + ", ".join(self.check.failed)
        return (f"{begin:%d %b %H:%M}-{begin + INTERVAL:%H:%M}  {self.check.side:<5} {self.symbol:<16} "
                f"close {self.close:.2f} ({gap:+.2f}% vs VWAP), RSI {self.rsi:.1f}, "
                f"volume {self.volume_ratio:.2f}x  {result}")


class DiagnosticsResult(BaseModel):
    track: str
    first_day: date
    last_day: date
    rules: str
    candles: int = 0  # candles in the date range with enough history to judge
    warming_up: int = 0  # candles in the range without enough history
    symbols: list[str] = []
    no_data: list[str] = []  # symbols without any stored candle in the range
    crosses: list[CandleCheck] = []  # fresh cross (any other result)
    near_misses: list[CandleCheck] = []  # exactly one condition false (with or without a cross)

    def failed_on_crosses(self) -> Counter[str]:
        return Counter(name for c in self.crosses for name in c.check.failed)

    def near_miss_counts(self) -> Counter[str]:
        return Counter(c.check.failed[0] for c in self.near_misses)


def entry_window(settings: Settings, track: str) -> tuple[time, time]:
    if track == OPTIONS_TRACK:
        return settings.options_entry_start_time, settings.options_entry_end_time
    return settings.entry_start_time, settings.entry_end_time


def track_config(settings: Settings, track: str) -> EmaVwapRsiConfig:
    """Same as the live tracks: options_c may always go SHORT (it buys a PUT)."""
    config = EmaVwapRsiConfig.from_settings(settings)
    return config.model_copy(update={"allow_short": True}) if track == OPTIONS_TRACK else config


def check_symbol(symbol: str, candles: pd.DataFrame, config: EmaVwapRsiConfig, window: tuple[time, time],
                 days: set[date]) -> tuple[int, int, list[CandleCheck]]:
    """(candles judged, candles still warming up, every check) for the candles on `days`.
    Earlier candles in the frame are only used to warm up the indicators."""
    if candles.empty:
        return 0, 0, []
    candles = candles.reset_index(drop=True)
    ind = add_indicators(candles, config.ema_fast, config.ema_slow, config.rsi_period, config.volume_avg_period)
    conditions = rule_conditions(ind, config)
    in_range = pd.to_datetime(ind["timestamp"], utc=True).dt.tz_convert(IST).dt.date.isin(days)
    judged, warming, checks = 0, 0, []
    for i in ind.index[in_range]:
        if not conditions.at[i, "ready"]:
            warming += 1
            continue
        judged += 1
        row, start = ind.loc[i], ind.at[i, "timestamp"].to_pydatetime()
        flags = condition_flags(conditions.loc[i], config.allow_short)
        for check in check_conditions(flags, in_window(start + INTERVAL, *window)):
            if check.fresh_cross or check.near_miss:
                checks.append(CandleCheck(
                    symbol=symbol, start=start, check=check, close=row["close"], vwap=row["vwap"],
                    rsi=row["rsi"], volume_ratio=row["volume"] / row["volume_avg"] if row["volume_avg"] else 0.0))
    return judged, warming, checks


def futures_by_day(symbols: Iterable[str], underlying: str, days: list[date], roll_days: int,
                   holidays: Iterable[date] = ()) -> dict[str, set[date]]:
    """Which stored futures contract the live options track used on each day (same roll rule)."""
    pattern = re.compile(rf"^{re.escape(underlying.upper())}(\d{{2}}[A-Z]{{3}})(\d{{2}})FUT$")
    contracts, holidays = [], set(holidays)
    for symbol in symbols:
        match = pattern.match(symbol)
        expiry = parse_expiry(f"{match[1]}20{match[2]}") if match else None
        if expiry is not None:
            contracts.append(Contract(token="-", trading_symbol=symbol, expiry=expiry))
    chosen: dict[str, set[date]] = {}
    for day in days:
        try:
            future = choose_future(contracts, day, roll_days, holidays)
        except OptionsSetupError:
            continue  # no suitable contract stored for this day
        chosen.setdefault(future.trading_symbol, set()).add(day)
    return chosen


def build_diagnostics(repos: Any, settings: Settings, first: date, last: date, track: str,
                      symbols: list[str] | None = None) -> DiagnosticsResult:
    if track not in (EQUITY_TRACK, OPTIONS_TRACK):
        raise ValueError(f"track must be {EQUITY_TRACK} or {OPTIONS_TRACK}")
    config, window = track_config(settings, track), entry_window(settings, track)
    days = [first + timedelta(days=i) for i in range((last - first).days + 1)]
    weekdays = [d for d in days if d.weekday() < 5]
    if track == OPTIONS_TRACK:
        stored = repos.candles.collection.distinct("symbol")
        wanted = futures_by_day(stored, settings.options_underlying, weekdays,
                                settings.options_futures_roll_days, _holidays(repos))
    else:
        wanted = {s: set(weekdays) for s in (symbols or load_nifty50_symbols())}

    sides = "LONG and SHORT" if config.allow_short else "LONG only"
    result = DiagnosticsResult(
        track=track, first_day=first, last_day=last, symbols=sorted(wanted),
        rules=(f"EMA {config.ema_fast}/{config.ema_slow} fresh cross, VWAP side, RSI long "
               f"{config.rsi_long_min:g}-{config.rsi_long_max:g}"
               + (f" / short {config.rsi_short_min:g}-{config.rsi_short_max:g}" if config.allow_short else "")
               + f", volume > {config.volume_multiplier:g}x avg({config.volume_avg_period}), "
                 f"entry window {window[0]:%H:%M}-{window[1]:%H:%M} IST; {sides}"))
    begin = datetime.combine(first - timedelta(days=LOOKBACK_CALENDAR_DAYS), time(0), IST)
    end = datetime.combine(last, time(23, 59), IST)
    for symbol, symbol_days in sorted(wanted.items()):
        frame = repos.candles.find_dataframe(symbol, begin, end)
        judged, warming, checks = check_symbol(symbol, frame, config, window, symbol_days)
        if not judged and not warming:
            result.no_data.append(symbol)
        result.candles += judged
        result.warming_up += warming
        result.crosses += [c for c in checks if c.check.fresh_cross]
        result.near_misses += [c for c in checks if c.check.near_miss]
    result.crosses.sort(key=lambda c: (c.start, c.symbol))
    result.near_misses.sort(key=lambda c: (c.start, c.symbol))
    return result


def format_diagnostics(r: DiagnosticsResult, show_all: bool = False) -> str:
    days = f"{r.first_day:%d %b %Y}" + (f" - {r.last_day:%d %b %Y}" if r.last_day != r.first_day else "")
    out = [f"=== SIGNAL DIAGNOSTICS {r.track} | {days} (IST) | read-only ===",
           f"Rules (current settings): {r.rules}",
           f"Candles judged: {r.candles} from {len(r.symbols) - len(r.no_data)} symbol(s)"
           + (f"; {r.warming_up} more without enough history" if r.warming_up else "")]
    if r.no_data:
        out.append(f"No stored candles in this range: {', '.join(r.no_data)}")
    if not r.candles:
        return "\n".join(out + ["Nothing to report: no candles with enough history in this range."])

    signals = sum(1 for c in r.crosses if not c.check.failed)
    out += ["", f"FRESH CROSSES: {len(r.crosses)} ({signals} with all conditions true = signal)"]
    out += [f"  {c.line()}" for c in r.crosses]
    failed = r.failed_on_crosses()
    out += ["", "FAILED CONDITIONS on the fresh crosses (one cross can fail several)"]
    out += [f"  {name:<16} {failed[name]}" for name in CONDITIONS if name != CROSS]

    counts = r.near_miss_counts()
    out += ["", f"NEAR MISSES (all but ONE condition true): {len(r.near_misses)}, by the one that failed"]
    out += [f"  {name:<16} {counts[name]}" for name in CONDITIONS]
    with_cross = [c for c in r.near_misses if c.check.fresh_cross]
    without = [c for c in r.near_misses if not c.check.fresh_cross]
    if with_cross:
        out += ["", "Near misses WITH a fresh cross:"] + [f"  {c.line()}" for c in with_cross]
    if without:
        shown = without if show_all else without[:MAX_NO_CROSS_LINES]
        out += ["", "Near misses where only the fresh cross was missing:"] + [f"  {c.line()}" for c in shown]
        if len(shown) < len(without):
            out.append(f"  ... and {len(without) - len(shown)} more (add --all to list them)")
    return "\n".join(out)
