"""Why were there (no) signals? Recompute the entry conditions from STORED candles.

For every 5-minute candle in a date range the same indicators and rules as the live
trader are applied (strategy/ema_vwap_rsi.py; options_c4: strategy/trend_continuation.py), then:
  * every candle with a fresh EMA cross (options_c4: a trend + pullback + resume setup) is
    listed with the condition(s) that failed,
  * failed conditions are counted,
  * "near misses" (exactly one condition false) are counted and listed,
  * "live seen: yes / no" compares every listed candle with the live trader's own record
    (journal/live_seen.py), so a difference between stored and live candles shows up,
  * options_c4 also gets a HINDSIGHT view: the trades it would have made (journal/c4_backfill.py).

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
from autotrade.db.models import EQUITY_TRACK, OPTIONS_C4_TRACK, OPTIONS_TRACK
from autotrade.indicators.technicals import add_indicators
from autotrade.journal.c4_backfill import Hindsight, format_hindsight, simulate
from autotrade.journal.expiry_day import days_text, expiry_days
from autotrade.journal.live_seen import NO_RECORD, YES, LiveRecord
from autotrade.options.contracts import Contract, OptionsSetupError, choose_future, parse_expiry
from autotrade.options.setup import _holidays
from autotrade.strategy.ema_vwap_rsi import EmaVwapRsiConfig, condition_flags, rule_conditions
from autotrade.strategy.near_miss import (CONDITIONS, CROSS, FLAG_NAMES, RSI, VOLUME, VWAP, WINDOW, ConditionCheck, Side,
                                           check_conditions, in_window)
from autotrade.strategy.trend_continuation import (C4_FLAG_NAMES, TRIGGER, TrendContinuationConfig,
                                                   continuation_flags, row_flags)
from autotrade.timeutils import IST, ensure_utc

INTERVAL = timedelta(minutes=5)
DIAGNOSED_TRACKS = (OPTIONS_TRACK, OPTIONS_C4_TRACK, EQUITY_TRACK)
C4_CONDITIONS = (*TRIGGER, VWAP, RSI, VOLUME, WINDOW)
StrategyConfig = EmaVwapRsiConfig | TrendContinuationConfig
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
    trigger: bool = False  # a fresh cross (options_c4: trend + pullback + resume together)
    live_seen: str = ""  # "yes", "no (why)", "unknown (why)"

    def line(self) -> str:
        begin = ensure_utc(self.start).astimezone(IST)
        gap = (self.close - self.vwap) / self.vwap * 100
        result = "ALL TRUE -> signal" if not self.check.failed else "failed: " + ", ".join(self.check.failed)
        return (f"{begin:%d %b %H:%M}-{begin + INTERVAL:%H:%M}  {self.check.side:<5} {self.symbol:<16} "
                f"close {self.close:.2f} ({gap:+.2f}% vs VWAP), RSI {self.rsi:.1f}, "
                f"volume {self.volume_ratio:.2f}x  {result}"
                + (f"  | live seen: {self.live_seen}" if self.live_seen else ""))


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
    live_recorded: int = 0  # judged candles the live trader also has a record of
    live_differs: list[CandleCheck] = []  # options tracks: candles where live saw other conditions
    expiry_days: set[date] = set()  # options tracks: expiry days in the range
    hindsight: Hindsight | None = None  # options_c4 only

    @property
    def conditions(self) -> tuple[str, ...]:
        return C4_CONDITIONS if self.track == OPTIONS_C4_TRACK else CONDITIONS

    def failed_on_crosses(self) -> Counter[str]:
        return Counter(name for c in self.crosses for name in c.check.failed)

    def near_miss_counts(self) -> Counter[str]:
        return Counter(c.check.failed[0] for c in self.near_misses)


def entry_window(settings: Settings, track: str) -> tuple[time, time]:
    if track == OPTIONS_TRACK:
        return settings.options_entry_start_time, settings.options_entry_end_time
    if track == OPTIONS_C4_TRACK:
        return settings.options_c4_entry_start_time, settings.options_c4_entry_end_time
    return settings.entry_start_time, settings.entry_end_time


def track_config(settings: Settings, track: str) -> StrategyConfig:
    """Same as the live tracks: options_c may always go SHORT (it buys a PUT)."""
    if track == OPTIONS_C4_TRACK:
        return TrendContinuationConfig.from_settings(settings)
    config = EmaVwapRsiConfig.from_settings(settings)
    return config.model_copy(update={"allow_short": True}) if track == OPTIONS_TRACK else config


def flags_and_names(ind: pd.DataFrame, config: StrategyConfig
                    ) -> tuple[list[dict[str, bool]], dict[Side, dict[str, str]]]:
    """The strategy's own condition flags for every candle, and which flag belongs to which condition."""
    if isinstance(config, TrendContinuationConfig):
        rows = continuation_flags(ind, config)
        return [row_flags(row) for _, row in rows.iterrows()], C4_FLAG_NAMES
    rows = rule_conditions(ind, config)
    return [condition_flags(row, config.allow_short) for _, row in rows.iterrows()], FLAG_NAMES


def check_symbol(symbol: str, candles: pd.DataFrame, config: StrategyConfig, window: tuple[time, time],
                 days: set[date]) -> tuple[int, int, list[CandleCheck]]:
    """(candles judged, candles still warming up, every side of every judged candle) for `days`.
    Earlier candles in the frame are only used to warm up the indicators."""
    if candles.empty:
        return 0, 0, []
    candles = candles.reset_index(drop=True)
    ind = add_indicators(candles, config.ema_fast, config.ema_slow, config.rsi_period, config.volume_avg_period)
    flags, names = flags_and_names(ind, config)
    trigger = set(TRIGGER) if names is C4_FLAG_NAMES else {CROSS}
    in_range = pd.to_datetime(ind["timestamp"], utc=True).dt.tz_convert(IST).dt.date.isin(days)
    judged, warming, checks = 0, 0, []
    for i in ind.index[in_range]:
        if not flags[i]["ready"]:
            warming += 1
            continue
        judged += 1
        row, start = ind.loc[i], ind.at[i, "timestamp"].to_pydatetime()
        for check in check_conditions(flags[i], in_window(start + INTERVAL, *window), names):
            checks.append(CandleCheck(
                symbol=symbol, start=start, check=check, close=row["close"], vwap=row["vwap"],
                rsi=row["rsi"], volume_ratio=row["volume"] / row["volume_avg"] if row["volume_avg"] else 0.0,
                trigger=not trigger & set(check.failed)))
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


def rules_text(config: StrategyConfig, window: tuple[time, time]) -> str:
    c = config
    when = f"entry window {window[0]:%H:%M}-{window[1]:%H:%M} IST"
    if isinstance(c, TrendContinuationConfig):
        return (f"EMA {c.ema_fast}/{c.ema_slow} in trend for {c.trend_candles} candles, EMA {c.ema_fast} touched (or "
                f"within {c.pullback_pct:g}%) in the last {c.pullback_candles} candles, close beyond the previous "
                f"candle, VWAP side, RSI long {c.rsi_long_min:g}-{c.rsi_long_max:g} / short {c.rsi_short_min:g}-"
                f"{c.rsi_short_max:g}, volume >= {c.volume_multiplier:g}x avg({c.volume_avg_period}), {when}; "
                f"LONG and SHORT")
    return (f"EMA {c.ema_fast}/{c.ema_slow} fresh cross, VWAP side, RSI long {c.rsi_long_min:g}-{c.rsi_long_max:g}"
            + (f" / short {c.rsi_short_min:g}-{c.rsi_short_max:g}" if c.allow_short else "")
            + f", volume > {c.volume_multiplier:g}x avg({c.volume_avg_period}), {when}; "
            + ("LONG and SHORT" if c.allow_short else "LONG only"))


def build_diagnostics(repos: Any, settings: Settings, first: date, last: date, track: str,
                      symbols: list[str] | None = None) -> DiagnosticsResult:
    if track not in DIAGNOSED_TRACKS:
        raise ValueError(f"track must be one of {', '.join(DIAGNOSED_TRACKS)}")
    config, window = track_config(settings, track), entry_window(settings, track)
    days = [first + timedelta(days=i) for i in range((last - first).days + 1)]
    weekdays = [d for d in days if d.weekday() < 5]
    if track != EQUITY_TRACK:
        stored = repos.candles.collection.distinct("symbol")
        wanted = futures_by_day(stored, settings.options_underlying, weekdays,
                                settings.options_futures_roll_days, _holidays(repos))
    else:
        wanted = {s: set(weekdays) for s in (symbols or load_nifty50_symbols())}

    result = DiagnosticsResult(track=track, first_day=first, last_day=last, symbols=sorted(wanted),
                               rules=rules_text(config, window))
    skip_days: set[date] = set()
    if track != EQUITY_TRACK:
        result.expiry_days = expiry_days(repos, first, last)
    if track == OPTIONS_C4_TRACK:
        result.hindsight = Hindsight()
        skip_days = result.expiry_days if settings.c4_expiry_day_mode == "skip" else set()
    begin = datetime.combine(first - timedelta(days=LOOKBACK_CALENDAR_DAYS), time(0), IST)
    end = datetime.combine(last, time(23, 59), IST)
    live = LiveRecord(repos, track, datetime.combine(first, time(0), IST), end,
                      C4_FLAG_NAMES if track == OPTIONS_C4_TRACK else FLAG_NAMES)
    recorded: set[datetime] = set()
    for symbol, symbol_days in sorted(wanted.items()):
        frame = repos.candles.find_dataframe(symbol, begin, end)
        judged, warming, checks = check_symbol(symbol, frame, config, window, symbol_days)
        if not judged and not warming:
            result.no_data.append(symbol)
        result.candles += judged
        result.warming_up += warming
        for c in checks:
            listed = c.trigger or c.check.near_miss
            if track == EQUITY_TRACK and not listed:
                continue  # thousands of stock candles: only the listed ones are compared
            c.live_seen = live.seen(symbol, c.check, c.start + INTERVAL)
            if c.live_seen != NO_RECORD:
                recorded.add(c.start)
                if track != EQUITY_TRACK and c.live_seen != YES:
                    result.live_differs.append(c)
        result.crosses += [c for c in checks if c.trigger]
        result.near_misses += [c for c in checks if c.check.near_miss]
        if result.hindsight is not None:
            result.hindsight.merge(simulate(symbol, frame, settings, symbol_days, skip_days))
    result.live_recorded = len(recorded)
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
    if r.expiry_days:
        out.append(f"Options EXPIRY DAY in this range: {days_text(r.expiry_days)}")
    if not r.candles:
        return "\n".join(out + ["Nothing to report: no candles with enough history in this range."])

    c4 = r.track == OPTIONS_C4_TRACK
    trigger = (*TRIGGER,) if c4 else (CROSS,)
    out += live_lines(r, show_all)
    signals = sum(1 for c in r.crosses if not c.check.failed)
    title = "TREND CONTINUATION SETUPS (trend + pullback + close beyond previous candle)" if c4 else "FRESH CROSSES"
    out += ["", f"{title}: {len(r.crosses)} ({signals} with all conditions true = signal)"]
    out += [f"  {c.line()}" for c in r.crosses]
    failed = r.failed_on_crosses()
    out += ["", f"FAILED CONDITIONS on the {'setups' if c4 else 'fresh crosses'} (one can fail several)"]
    out += [f"  {name:<28} {failed[name]}" for name in r.conditions if name not in trigger]

    counts = r.near_miss_counts()
    out += ["", f"NEAR MISSES (all but ONE condition true): {len(r.near_misses)}, by the one that failed"]
    out += [f"  {name:<28} {counts[name]}" for name in r.conditions]
    with_cross = [c for c in r.near_misses if c.trigger]
    without = [c for c in r.near_misses if not c.trigger]
    if with_cross:
        out += ["", f"Near misses WITH a {'setup' if c4 else 'fresh cross'}:"] + [f"  {c.line()}" for c in with_cross]
    if without:
        shown = without if show_all else without[:MAX_NO_CROSS_LINES]
        out += ["", "Near misses where only " + ("one part of the setup" if c4 else "the fresh cross") + " was missing:"] + [f"  {c.line()}" for c in shown]
        if len(shown) < len(without):
            out.append(f"  ... and {len(without) - len(shown)} more (add --all to list them)")
    if r.hindsight is not None:
        out.append(format_hindsight(r.hindsight, show_all))
    return "\n".join(out)


def live_lines(r: DiagnosticsResult, show_all: bool) -> list[str]:
    """How well the stored candles match what the live trader recorded."""
    if r.track == EQUITY_TRACK:
        return ["Live seen: compared with the stored signals and NEAR MISS log lines of the live trader."]
    if not r.live_recorded:
        return [f"LIVE RECORD: none. The live trader has no {r.track} records for these days (the track was not "
                f"running yet), so every line says live seen: no."]
    differing = sorted({c.start for c in r.live_differs})
    out = [f"LIVE RECORD: the live trader recorded {r.live_recorded} of these {r.candles} candles; its conditions "
           f"differ from the stored candles on {len(differing)}"]
    shown = r.live_differs if show_all else r.live_differs[:MAX_NO_CROSS_LINES]
    out += [f"  {c.line()}" for c in shown]
    if len(shown) < len(r.live_differs):
        out.append(f"  ... and {len(r.live_differs) - len(shown)} more (add --all to list them)")
    return out
