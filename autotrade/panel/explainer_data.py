"""Reads what the Market Explainer needs from MongoDB and applies the rules (READ ONLY).

explain() builds one Explanation for NIFTY futures (the options tracks) or one stock, as it was
at one moment: only candles that had CLOSED by then are used, so a past moment is explained
exactly as it looked at that time. Nothing is written, no broker and no internet is used.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pandas as pd
from pymongo import DESCENDING

from autotrade.config import Settings
from autotrade.data.futures_volume import OLD_LOT_SIZE
from autotrade.db.models import (EQUITY_TRACK, OPTIONS_C2_TRACK, OPTIONS_C3_TRACK, OPTIONS_C4_TRACK, OPTIONS_TRACK,
                                 OPTIONS_TRACKS, PaperTrade)
from autotrade.engine.live_session import HEARTBEAT_KEY
from autotrade.indicators.technicals import add_indicators
from autotrade.journal.exclusions import load_exclusions
from autotrade.journal.expiry_day import expiry_days
from autotrade.journal.options_report import MIN_TRADES
from autotrade.journal.report import Group
from autotrade.options.profiles import PROFILES
from autotrade.panel import explainer_rules as rules
from autotrade.panel.chart_data import day_activity, day_window, futures_symbol, load_candles
from autotrade.panel.explainer_plan import Quote, option_symbol, plan_messages
from autotrade.panel.explainer_rules import CANDLE, Bias, Check, Side, Window, clock, num
from autotrade.panel.explainer_text import Msg, msg
from autotrade.panel.instrument_names import full_name
from autotrade.panel.status import in_market_hours
from autotrade.risk.risk_manager import RiskManager
from autotrade.strategy.ema_vwap_rsi import EmaVwapRsiConfig, rule_conditions
from autotrade.strategy.trend_continuation import (LEG_BEFORE_HISTORY, TrendContinuationConfig, continuation_flags,
                                                   cooldown_until, leg_already_used, leg_starts)
from autotrade.timeutils import IST, ensure_utc, ist_today

VIEW_TRACKS = (OPTIONS_TRACK, OPTIONS_C2_TRACK, OPTIONS_C3_TRACK, OPTIONS_C4_TRACK)
CHECKLIST_TRACKS = (OPTIONS_TRACK, OPTIONS_C4_TRACK)  # options_c2 / c3 have the entries of options_c
LAST_TRADES = timedelta(days=10)  # as options/track_c4.py
OLD_AFTER = timedelta(minutes=11)  # a new candle closes every 5 minutes
PREMIUM_MAX_AGE = timedelta(minutes=5)
FIRST_DAY = date(2026, 1, 1)  # before the first paper trade


@dataclass
class TrackView:
    """One track: its checklist, what blocks it, and its plan if the setup is complete."""

    track: str
    side: Side
    checks: list[Check]
    blocks: list[Msg] = field(default_factory=list)
    plan: list[Msg] = field(default_factory=list)
    option: str | None = None  # full name of the option it holds or would look at

    @property
    def setup(self) -> bool:
        return rules.complete(self.checks)


@dataclass
class TimelineRow:
    end: datetime
    close: float
    messages: list[Msg]
    setup: bool


@dataclass
class Explanation:
    symbol: str | None
    options: bool
    day: date
    notes: list[Msg] = field(default_factory=list)  # e.g. no candles, old data
    candle: Msg | None = None
    snapshot: list[Msg] = field(default_factory=list)
    bias: Bias = "none"
    bias_reason: Msg | None = None
    tracks: list[TrackView] = field(default_factory=list)
    records: dict[str, list[Msg]] = field(default_factory=dict)
    timeline: list[TimelineRow] = field(default_factory=list)  # newest first


@dataclass
class _Frames:
    """Closed candles with indicators and the strategies' own flags (same index everywhere)."""

    candles: pd.DataFrame
    cross: pd.DataFrame
    continuation: pd.DataFrame
    legs: list[datetime]
    today: list[int]  # positions of the rows of the chosen day


# ---------------------------------------------------------------- entry point

def explain(repos: Any, settings: Settings, now: datetime, day: date, stock: str | None = None) -> Explanation:
    """`stock`: an equity symbol; None: NIFTY futures with the options tracks."""
    now = ensure_utc(now)
    today = day == ist_today(now)
    moment = min(now, day_window(day)[1])
    options = stock is None
    symbol = futures_symbol(repos, day_activity(repos, OPTIONS_TRACK, day)) if options else stock
    result = Explanation(symbol, options, day)
    tracks = VIEW_TRACKS if options else (EQUITY_TRACK,)
    history = {t: repos.paper_trades.find_between(_start(FIRST_DAY), now, track=t) for t in tracks}
    result.records = {t: record(repos, t, history[t], ist_today(now)) for t in tracks}
    if symbol is None:
        result.notes.append(msg("no_future"))
        return result
    cfg, c4 = EmaVwapRsiConfig.from_settings(settings), TrendContinuationConfig.from_settings(settings)
    frames = closed_frames(load_candles(repos, symbol, day), day, moment, cfg, c4)
    if frames is None:
        result.notes.append(msg("no_candles", symbol=full_name(symbol)))
        return result

    last = frames.today[-1]
    row = frames.candles.iloc[last]
    end = _end(row)
    if today and in_market_hours(now) and now - end > OLD_AFTER:
        result.notes.append(msg("data_old", time=clock(end)))
    result.candle = msg("candle_time", start=clock(row["timestamp"]), end=clock(end), close=num(float(row["close"])))
    result.snapshot = _snapshot(repos, settings, result, frames, cfg, moment if today else end, history)
    result.bias, result.bias_reason = rules.bias(row), rules.bias_reason(row)
    result.timeline = timeline(frames, settings, cfg, c4, history, options)
    for track in tracks:
        side, checks = checklist(track, last, frames, settings, cfg, c4, history[track])
        view = TrackView(track, side, checks)
        if today:
            _add_live_parts(repos, settings, view, frames, history[track], end, now, result)
        result.tracks.append(view)
    return result


def _start(day: date) -> datetime:
    return day_window(day)[0]


def _end(row: pd.Series) -> datetime:
    return row["timestamp"].to_pydatetime() + CANDLE


def closed_frames(candles: pd.DataFrame, day: date, moment: datetime, cfg: EmaVwapRsiConfig,
                  c4: TrendContinuationConfig) -> _Frames | None:
    """Drop every candle that had not closed at `moment`, THEN calculate: no look-ahead."""
    if candles.empty:
        return None
    closed = candles[candles["timestamp"] + CANDLE <= pd.Timestamp(ensure_utc(moment))].reset_index(drop=True)
    start = pd.Timestamp(_start(day))
    today = [int(i) for i in closed.index[closed["timestamp"] >= start]]
    if not today:
        return None
    ind = add_indicators(closed, cfg.ema_fast, cfg.ema_slow, cfg.rsi_period, cfg.volume_avg_period)
    return _Frames(ind, rule_conditions(ind, cfg), continuation_flags(ind, c4),
                   leg_starts(ind["ema_fast"], ind["ema_slow"], ind["timestamp"]), today)


# ---------------------------------------------------------------- parts

def _snapshot(repos: Any, settings: Settings, result: Explanation, frames: _Frames, cfg: EmaVwapRsiConfig,
              moment: datetime, history: dict[str, list[PaperTrade]]) -> list[Msg]:
    last = frames.today[-1]
    seen = frames.candles.iloc[frames.today]
    options = result.options
    found = rules.snapshot(frames.candles.iloc[last], frames.cross.iloc[last], float(seen["high"].max()),
                           float(seen["low"].min()), cfg, lot_size(history) if options else None)
    square_off = settings.options_square_off_time if options else settings.square_off_time
    found.append(rules.time_message(moment, entry_window(OPTIONS_TRACK if options else EQUITY_TRACK, settings),
                                    square_off))
    if options:
        trades = [t for group in history.values() for t in group
                  if ensure_utc(t.entry_time).astimezone(IST).date() == result.day]
        status = track_status(repos, OPTIONS_TRACK, moment) or {}
        expiry = rules.expiry_message(result.day, _date(status.get("expiry")),
                                      result.day in expiry_days(repos, result.day, result.day, trades))
        if expiry is not None:
            found.append(expiry)
    return found


def entry_window(track: str, settings: Settings) -> Window:
    if track == EQUITY_TRACK:
        return settings.entry_start_time, settings.entry_end_time
    if track == OPTIONS_C4_TRACK:
        return settings.options_c4_entry_start_time, settings.options_c4_entry_end_time
    return settings.options_entry_start_time, settings.options_entry_end_time


def lot_size(history: dict[str, list[PaperTrade]]) -> int:
    """Every options trade is exactly 1 lot, so the newest trade knows today's lot size."""
    trades = [t for track, group in history.items() if track in OPTIONS_TRACKS for t in group]
    return max(trades, key=lambda t: ensure_utc(t.entry_time)).quantity if trades else OLD_LOT_SIZE


def checklist(track: str, i: int, frames: _Frames, settings: Settings, cfg: EmaVwapRsiConfig,
              c4: TrendContinuationConfig, trades: list[PaperTrade]) -> tuple[Side, list[Check]]:
    """(side, conditions) of candle `i`. Only trades made before that candle closed count."""
    row, window = frames.candles.iloc[i], entry_window(track, settings)
    if not rules.ready(row) or not bool(frames.cross["ready"].iloc[i]):
        return "LONG", []
    kind = rules.bias(row)
    if track != OPTIONS_C4_TRACK:
        flags = frames.cross.iloc[i]
        long = rules.cross_checks(row, flags, "LONG", cfg, window)
        if track == EQUITY_TRACK:
            return "LONG", long  # the equity track buys only
        short = rules.cross_checks(row, flags, "SHORT", cfg, window)
    else:
        flags, end = frames.continuation.iloc[i], _end(row)
        previous = frames.candles.iloc[i - 1] if i else None
        recent = [t for t in trades if end - LAST_TRADES <= ensure_utc(t.entry_time) < end]
        exits = [ensure_utc(t.exit_time) for t in recent if ensure_utc(t.exit_time) <= end]
        until = cooldown_until(max(exits, default=None), settings.options_c4_cooldown_candles)
        last_entry = max((ensure_utc(t.entry_time) for t in recent), default=None)
        limits = [rules.cooldown_check(until, end, settings.options_c4_cooldown_candles),
                  rules.leg_check(leg_already_used(last_entry, frames.legs[i] or LEG_BEFORE_HISTORY))]
        long, short = ([*rules.continuation_checks(row, previous, flags, side, c4, window), *limits]
                       for side in ("LONG", "SHORT"))  # type: ignore[arg-type]
    side = rules.pick_side(long, short, kind)
    return side, long if side == "LONG" else short


def timeline(frames: _Frames, settings: Settings, cfg: EmaVwapRsiConfig, c4: TrendContinuationConfig,
             history: dict[str, list[PaperTrade]], options: bool) -> list[TimelineRow]:
    """One row per closed 5-minute candle of the day, newest first."""
    tracks = CHECKLIST_TRACKS if options else (EQUITY_TRACK,)
    found = []
    for i in frames.today:
        row = frames.candles.iloc[i]
        parts = [(t, *checklist(t, i, frames, settings, cfg, c4, history[t]), options) for t in tracks]
        found.append(TimelineRow(_end(row), float(row["close"]), rules.timeline_messages(row, parts),
                                 any(rules.complete(part[2]) for part in parts)))
    return found[::-1]


def record(repos: Any, track: str, trades: list[PaperTrade], today: date) -> list[Msg]:
    """The track's real paper results (excluded days are left out, as in every report)."""
    excluded = load_exclusions(repos, track, FIRST_DAY, today)
    group = Group()
    for trade in excluded.keep(trades, lambda t: t.entry_time):
        group.add(trade)
    return rules.record_messages(group.trades, group.win_rate, group.net, group.expectancy, len(excluded.days),
                                 track == OPTIONS_C3_TRACK, MIN_TRADES)


# ---------------------------------------------------------------- live: option, plan, blocks

def track_status(repos: Any, track: str, at: datetime) -> dict[str, Any] | None:
    """What the running trader last reported about the track (only if reported on the same day)."""
    beat = repos.system_state.get(HEARTBEAT_KEY) or {}
    stamp = beat.get("at")
    if isinstance(stamp, str):
        stamp = datetime.fromisoformat(stamp)
    if not isinstance(stamp, datetime) or ist_today(_aware(stamp)) != ist_today(ensure_utc(at)):
        return None
    status = beat.get(f"track_{track}")
    return status if isinstance(status, dict) else None


def _date(value: Any) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10]) if value else None
    except ValueError:
        return None


def last_premium(repos: Any, symbol: str, now: datetime) -> tuple[float, datetime] | None:
    """Close of the newest complete 1-minute candle of the option, if it is fresh."""
    minute = timedelta(minutes=1)
    doc = repos.candles.collection.find_one(
        {"symbol": symbol, "interval": "ONE_MINUTE",
         "timestamp": {"$gte": now - PREMIUM_MAX_AGE - minute, "$lte": now - minute}},
        {"_id": 0, "timestamp": 1, "close": 1}, sort=[("timestamp", DESCENDING)])
    return (float(doc["close"]), _aware(doc["timestamp"]) + minute) if doc else None


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _add_live_parts(repos: Any, settings: Settings, view: TrackView, frames: _Frames, trades: list[PaperTrade],
                    end: datetime, now: datetime, result: Explanation) -> None:
    today = [t for t in trades if ist_today(ensure_utc(t.entry_time)) == result.day]
    held = [p for p in repos.positions.find_open(view.track) if p.quantity]
    status = track_status(repos, view.track, now) or {}
    view.blocks = blocks(repos, settings, view.track, [p.symbol for p in held], len(today), status, result)
    if not result.options:
        if view.setup:
            view.plan = _equity_plan(settings, result.symbol or "", float(frames.candles.iloc[-1]["close"]))
        return
    expiry, strike = _date(status.get("expiry")), status.get("atm")
    if held:
        view.option = full_name(held[0].symbol)
    if expiry is None or not isinstance(strike, (int, float)):
        view.plan = [msg("option_unknown")]
        return
    symbol = option_symbol(expiry, float(strike), view.side)
    view.option = view.option or full_name(symbol)
    if not view.setup:
        view.plan = [] if result.bias == "none" else [msg("would_look_at", option=full_name(symbol))]
        return
    quote = Quote(symbol, expiry, float(strike))
    price = last_premium(repos, symbol, now)
    names = {"option": full_name(symbol), "expiry": f"{expiry.day} {expiry:%b}"}
    if price is None:
        view.plan = [msg("option_no_premium", **names), msg("strike_note")]
        return
    quote.premium, quote.at = price
    lot = lot_size({view.track: trades})
    view.plan = [msg("option_pick", premium=num(price[0]), time=clock(price[1]), **names), msg("strike_note"),
                 *plan_messages(view.track, settings, view.side, quote, lot, frames.candles, end,
                                sum(t.net_pnl for t in today))]


def _equity_plan(settings: Settings, symbol: str, price: float) -> list[Msg]:
    s = settings
    return [msg("equity_plan", symbol=full_name(symbol), price=num(price), stop=num(price * (1 - s.stop_loss_pct / 100)),
                stop_pct=f"{s.stop_loss_pct:g}", target=num(price * (1 + s.target_pct / 100)),
                target_pct=f"{s.target_pct:g}"),
            msg("equity_risk", risk=num(s.paper_capital * s.risk_per_trade_pct / 100, 0),
                pct=f"{s.risk_per_trade_pct:g}")]


def blocks(repos: Any, settings: Settings, track: str, held: list[str], trades_today: int, status: dict[str, Any],
           result: Explanation) -> list[Msg]:
    """Reasons outside the candle why the track would not enter now."""
    found = []
    if RiskManager(settings, repos.system_state, repos.audit_log).manual_kill_switch_active():
        found.append(msg("block_kill"))
    if track == EQUITY_TRACK:
        held, limit = [s for s in held if s == result.symbol], settings.max_trades_per_day
    else:
        if not PROFILES[track].enabled(settings):
            found.append(msg("block_disabled"))
        limit = {OPTIONS_C2_TRACK: settings.options_c2_max_trades_per_day,
                 OPTIONS_C4_TRACK: settings.options_c4_max_trades_per_day}.get(track)
        if track == OPTIONS_C4_TRACK and settings.c4_expiry_day_mode == "skip" and any(
                m.key == "expiry_today" for m in result.snapshot):
            found.append(msg("block_expiry"))
    if status.get("stopped"):
        found.append(msg("block_stopped", reason=str(status["stopped"])))
    if held:
        found.append(msg("block_position", symbol=full_name(held[0])))
    used = trades_today + len(held)
    if limit is not None and used >= limit:
        found.append(msg("block_max_trades", count=used, limit=limit))
    return found
