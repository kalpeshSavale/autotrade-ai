"""Data for the Charts page (READ ONLY: nothing here writes anything).

Everything a chart shows is built here, without Streamlit or Plotly, so it can be
tested with mongomock:

* candles of ONE day (plus a few earlier candles so the indicators are warmed up),
* EMA 9 / EMA 21 / VWAP / RSI / volume average with the STRATEGY'S OWN functions
  (indicators/technicals.py). Each value only uses that candle and earlier ones:
  no look-ahead, exactly what the strategy saw when that candle closed,
* markers: SIGNAL (entered or pending), SKIPPED (grey), ENTRY, EXIT,
* options tracks: a note when the day is an options EXPIRY DAY, and on each entry whether the
  contract expires that same day,
* level lines: entry, exit, stop-loss and target from entry to exit; options_c2 / options_c4 draw their
  stop as a STEPPED line from every recorded stop move,
* each fill compared with the market (panel/chart_trades.py),
* the "Trades today" rows and open positions (live mode: current SL / target and
  unrealised P&L).

Queries stay light: one day per chart, indexed fields only (candles: symbol +
interval + timestamp; signals / trades: track + time), and every query has a limit.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any, Literal

import pandas as pd
from pymongo import ASCENDING, DESCENDING

from autotrade.config import Settings
from autotrade.data.futures_volume import fix_stored_lots
from autotrade.db.models import OPTIONS_C2_TRACK, OPTIONS_C4_TRACK, OPTIONS_TRACKS, PaperTrade, Position, Signal
from autotrade.engine.live_session import HEARTBEAT_KEY
from autotrade.indicators.technicals import add_indicators
from autotrade.journal.expiry_day import SAME_DAY, bought_same_day_expiry, expiry_days
from autotrade.panel.chart_trades import OUTSIDE as FILL_OUTSIDE
from autotrade.panel.chart_trades import Fill, current_stop, position_fill, trade_fills
from autotrade.panel.instrument_names import contract_name, exchange_of
from autotrade.strategy.ema_vwap_rsi import EmaVwapRsiConfig, rule_conditions
from autotrade.timeutils import IST, UTC, ensure_utc

TRACKS = ("equity_a", "options_c", "options_c2", "options_c3", "options_c4")
AUTO_STOP_TRACKS = (OPTIONS_C2_TRACK, OPTIONS_C4_TRACK)  # their stop moves are in the trade's plan
TIMEFRAMES = {"5-min": "FIVE_MINUTE", "1-min": "ONE_MINUTE"}
SIGNAL_INTERVAL = "FIVE_MINUTE"
WARMUP_CANDLES = 150  # earlier 5-min candles (2 days): EMA 21 / RSI 14 match the strategy's values
MAX_CANDLES_PER_DAY = 500  # 375 one-minute candles in a trading day
MAX_SIGNALS = 500
MAX_TRADES = 200
MarkerKind = Literal["SIGNAL", "SKIPPED", "ENTRY", "EXIT"]
Panel = Literal["price", "premium"]


def day_window(day: date) -> tuple[datetime, datetime]:
    """00:00 IST of `day` to 00:00 IST of the next day, in UTC."""
    start = datetime.combine(day, time(0, 0), IST).astimezone(UTC)
    return start, start + timedelta(days=1)


def is_options(track: str) -> bool:
    return track in OPTIONS_TRACKS


# ---------------------------------------------------------------- candles + indicators

def load_candles(repos: Any, symbol: str, day: date, interval: str = "FIVE_MINUTE",
                 warmup: int = WARMUP_CANDLES) -> pd.DataFrame:
    """The day's candles, plus up to `warmup` candles before the day (for the indicators).
    Two small indexed queries. Columns: timestamp (UTC), open, high, low, close, volume."""
    start, end = day_window(day)
    coll = repos.candles.collection
    fields = {"_id": 0, "timestamp": 1, "open": 1, "high": 1, "low": 1, "close": 1, "volume": 1}
    today = list(coll.find({"symbol": symbol, "interval": interval, "timestamp": {"$gte": start, "$lt": end}},
                           fields).sort("timestamp", ASCENDING).limit(MAX_CANDLES_PER_DAY))
    earlier: list[dict[str, Any]] = []
    if today and warmup > 0:
        earlier = list(coll.find({"symbol": symbol, "interval": interval, "timestamp": {"$lt": start}},
                                 fields).sort("timestamp", DESCENDING).limit(warmup))[::-1]
    frame = pd.DataFrame(earlier + today, columns=["timestamp", "open", "high", "low", "close", "volume"])
    if frame.empty:
        return frame
    frame["timestamp"] = pd.to_datetime(frame["timestamp"], utc=True)
    frame = (frame.drop_duplicates(subset="timestamp", keep="last").sort_values("timestamp")
             .reset_index(drop=True))
    return fix_stored_lots(symbol, frame)  # old futures candles: lots -> quantity


def strategy_config(settings: Settings, track: str = "") -> EmaVwapRsiConfig:
    """Indicator periods, RSI bands and volume limit to draw. options_c4 has its own bands and limit."""
    cfg = EmaVwapRsiConfig.from_settings(settings)
    if track != OPTIONS_C4_TRACK:
        return cfg
    s = settings
    return cfg.model_copy(update={
        "rsi_long_min": s.options_c4_rsi_long_min, "rsi_long_max": s.options_c4_rsi_long_max,
        "rsi_short_min": s.options_c4_rsi_short_min, "rsi_short_max": s.options_c4_rsi_short_max,
        "volume_multiplier": s.options_c4_volume_multiplier})


def with_indicators(candles: pd.DataFrame, cfg: EmaVwapRsiConfig, day: date | None = None) -> pd.DataFrame:
    """The strategy's indicators on every candle, then (if `day`) only that day's rows.
    Extra columns: ema_fast, ema_slow, vwap, rsi, volume_avg, volume_threshold (the
    VOLUME_MULTIPLIER x average line), cross_up, cross_down, rsi_long_ok, volume_ok."""
    if candles.empty:
        return candles.assign(ema_fast=[], ema_slow=[], vwap=[], rsi=[], volume_avg=[], volume_threshold=[])
    ind = add_indicators(candles, cfg.ema_fast, cfg.ema_slow, cfg.rsi_period, cfg.volume_avg_period)
    conditions = rule_conditions(ind, cfg)
    ind["volume_threshold"] = cfg.volume_multiplier * ind["volume_avg"]
    for name in ("cross_up", "cross_down", "rsi_long_ok", "volume_ok"):
        ind[name] = conditions[name]
    if day is not None:
        start, end = day_window(day)
        ind = ind[(ind["timestamp"] >= start) & (ind["timestamp"] < end)]
    return ind.reset_index(drop=True)


# ---------------------------------------------------------------- markers and lines

@dataclass
class Marker:
    kind: MarkerKind
    at: datetime  # UTC; signals: START of the signal candle (where its candlestick is drawn)
    price: float
    text: str  # hover text
    panel: Panel = "price"
    side: str | None = None
    alert: bool = False  # the fill is outside the candle's high-low range


@dataclass
class Line:
    """A level drawn over time. stepped=True: the value holds until the next point."""

    kind: str  # ENTRY, EXIT, STOP, TARGET, STOP_STEPS, FUTURES_STOP, CANDLE_STOP
    label: str
    points: list[tuple[datetime, float]]
    panel: Panel = "price"
    stepped: bool = False
    live: bool = False  # an OPEN position (the line ends at "now")
    key: str = ""  # the trade it belongs to (TradeRow.key)

    @property
    def tag(self) -> str:
        """Text at the right axis: "SL 1523.13"."""
        name = {"ENTRY": "Entry", "EXIT": "Exit", "TARGET": "Target", "FUTURES_STOP": "SL futures",
                "CANDLE_STOP": "SL candle"}.get(self.kind, "SL")
        reason = f" {self.label}" if self.kind == "EXIT" else ""
        return f"{name} {self.points[-1][1]:.2f}{reason}" if self.points else name


def _fmt(value: Any, digits: int = 2) -> str:
    if isinstance(value, (int, float)):
        return f"{value:,.{digits}f}"
    return str(value)


def _ist(at: datetime) -> str:
    return ensure_utc(at).astimezone(IST).strftime("%H:%M:%S")


INDICATOR_NAMES = {"close": "close", "ema_fast": "EMA fast", "ema_slow": "EMA slow", "vwap": "VWAP",
                   "rsi": "RSI", "volume": "volume", "volume_avg": "vol avg", "volume_ratio": "vol x avg",
                   "atr": "ATR"}


def signal_markers(signals: list[Signal], trades: list[PaperTrade] | None = None) -> list[Marker]:
    """SIGNAL (entered / pending) and SKIPPED markers with the reason, the indicator values of the
    signal candle and the result of its trade."""
    markers = []
    results = {t.signal_id: t for t in trades or [] if t.signal_id}
    for s in signals:
        values = "<br>".join(f"{INDICATOR_NAMES.get(k, k)}: {_fmt(v)}" for k, v in s.indicators.items())
        skipped = s.outcome == "SKIPPED"
        head = f"<b>{'SKIPPED ' if skipped else ''}{s.side} signal</b> ({_ist(s.timestamp)} candle)"
        lines = [head, f"Price {_fmt(s.price)}", s.reason]
        if skipped:
            lines.append(f"Skip reason: {s.skip_reason or s.skip_code or 'not recorded'}")
        elif s.outcome == "ENTERED" and s.entered_symbol:
            lines.append(f"Entered: {s.entered_symbol}")
        if values:
            lines.append(values)
        if s.signal_id in results:
            lines.append(f"Trade result: net P&L Rs {_fmt(results[s.signal_id].net_pnl)}")
        markers.append(Marker(kind="SKIPPED" if skipped else "SIGNAL", at=s.timestamp, price=s.price,
                              text="<br>".join(lines), side=s.side))
    return markers


def _futures_at(snapshot: dict[str, Any] | None) -> float | None:
    value = (snapshot or {}).get("future")
    return float(value) if isinstance(value, (int, float)) and value > 0 else None


def trade_markers(trade: PaperTrade, options: bool = False) -> list[Marker]:
    """ENTRY and EXIT of a closed trade. Options: on the premium panel, and also on the
    futures panel at the futures price of the fill (when it was recorded)."""
    panel: Panel = "premium" if options else "price"
    entry_text = (f"<b>ENTRY</b> {trade.direction} {trade.symbol} x{trade.quantity}<br>"
                  f"{_ist(trade.entry_time)} at {_fmt(trade.entry_price)}<br>"
                  f"Trade result: net P&L Rs {_fmt(trade.net_pnl)}")
    if options and bought_same_day_expiry(trade):
        entry_text += f"<br><b>EXPIRY DAY</b>: {SAME_DAY}"
    exit_text = (f"<b>EXIT</b> {trade.exit_reason}<br>{_ist(trade.exit_time)} at {_fmt(trade.exit_price)}<br>"
                 f"Net P&L Rs {_fmt(trade.net_pnl)} (charges Rs {_fmt(trade.charges)})")
    markers = [Marker("ENTRY", trade.entry_time, trade.entry_price, entry_text, panel, trade.direction),
               Marker("EXIT", trade.exit_time, trade.exit_price, exit_text, panel, trade.direction)]
    if options:
        for kind, at, snap, text in (("ENTRY", trade.entry_time, trade.details.get("entry"), entry_text),
                                     ("EXIT", trade.exit_time, trade.details.get("exit"), exit_text)):
            price = _futures_at(snap)
            if price is not None:
                markers.append(Marker(kind, at, price, f"{text}<br>(futures {_fmt(price)})", "price",  # type: ignore[arg-type]
                                      trade.direction))
    return markers


def position_markers(position: Position, options: bool = False) -> list[Marker]:
    """ENTRY marker of an OPEN position."""
    text = (f"<b>ENTRY</b> (open) {position.symbol} x{abs(position.quantity)}<br>"
            f"{_ist(position.opened_at)} at {_fmt(position.avg_price)}<br>"
            f"Unrealised P&L Rs {_fmt(unrealised_pnl(position)) if position.last_price else 'unknown'}")
    return [Marker("ENTRY", position.opened_at, position.avg_price, text, "premium" if options else "price",
                   "LONG" if position.quantity >= 0 else "SHORT")]


def stop_target_lines(stop: float | None, target: float | None, start: datetime, end: datetime,
                      panel: Panel = "price", live: bool = False) -> list[Line]:
    """Flat stop-loss and target lines from entry to exit (0 / None = the track has none)."""
    lines = []
    if stop:
        lines.append(Line("STOP", f"Stop-loss {_fmt(stop)}", [(start, stop), (end, stop)], panel, live=live))
    if target:
        lines.append(Line("TARGET", f"Target {_fmt(target)}", [(start, target), (end, target)], panel, live=live))
    return lines


def c2_stop_lines(plan: dict[str, Any], end: datetime, live: bool = False) -> list[Line]:
    """options_c2 / options_c4: the stop as recorded, move by move.

    * Premium panel, STEPPED: the hard cap from entry, then every breakeven / trailing
      move (each level holds until the next move or the exit).
    * Futures panel: the ATR futures stop and the signal-candle stop, from entry until
      the stop moved to breakeven (after that only the premium stop counts)."""
    moves = sorted(plan.get("stop_moves") or [], key=lambda m: _as_utc(m["at"]))
    entry = _as_utc(plan.get("entry_time") or (moves[0]["at"] if moves else end))
    end = ensure_utc(end)
    steps: list[tuple[datetime, float]] = []
    cap = plan.get("hard_cap_premium")
    if isinstance(cap, (int, float)) and cap > 0:
        steps.append((entry, float(cap)))
    breakeven_at: datetime | None = None
    for move in moves:
        at = _as_utc(move["at"])
        if move.get("kind") == "premium" and at <= end:
            steps.append((at, float(move["level"])))
            if breakeven_at is None:
                breakeven_at = at
    lines: list[Line] = []
    if steps:
        steps.append((end, steps[-1][1]))
        lines.append(Line("STOP_STEPS", "Stop (hard cap -> breakeven -> trail)", steps, "premium",
                          stepped=True, live=live))
    futures_end = min(breakeven_at, end) if breakeven_at is not None else end
    for kind, label, level in (("FUTURES_STOP", "Futures ATR stop", plan.get("futures_stop")),
                               ("CANDLE_STOP", "Signal-candle stop", _candle_level(moves))):
        if isinstance(level, (int, float)) and level > 0:
            lines.append(Line(kind, f"{label} {_fmt(level)}", [(entry, float(level)), (futures_end, float(level))],
                              "price", live=live))
    return lines


def _candle_level(moves: list[dict[str, Any]]) -> float | None:
    for move in moves:
        if move.get("kind") == "candle":
            return float(move["level"])
    return None


def _as_utc(value: Any) -> datetime:
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    return ensure_utc(value)


def trade_lines(trade: PaperTrade, options: bool = False) -> list[Line]:
    panel: Panel = "premium" if options else "price"
    plan = trade.details.get("plan") if trade.track in AUTO_STOP_TRACKS else None
    if plan:
        return c2_stop_lines(plan, trade.exit_time)
    return stop_target_lines(trade.stop_loss, trade.target, trade.entry_time, trade.exit_time, panel)


def position_lines(position: Position, now: datetime, options: bool = False) -> list[Line]:
    """CURRENT stop-loss / target of an open position, from entry to now."""
    panel: Panel = "premium" if options else "price"
    plan = position.details.get("plan") if position.track in AUTO_STOP_TRACKS else None
    if plan:
        return c2_stop_lines(plan, now, live=True)
    return stop_target_lines(position.stop_loss, position.target, position.opened_at, now, panel, live=True)


def unrealised_pnl(position: Position) -> float | None:
    """Price move x quantity at the last price (before exit charges). Short: quantity < 0."""
    if position.last_price is None or position.quantity == 0:
        return None
    return round((position.last_price - position.avg_price) * position.quantity, 2)


# ---------------------------------------------------------------- what happened that day

@dataclass
class DayActivity:
    track: str
    day: date
    signals: list[Signal] = field(default_factory=list)
    trades: list[PaperTrade] = field(default_factory=list)
    positions: list[Position] = field(default_factory=list)  # OPEN, opened that day


def day_activity(repos: Any, track: str, day: date) -> DayActivity:
    """The track's signals, closed trades and open positions of one day (indexed, limited)."""
    start, end = day_window(day)
    last = end - timedelta(milliseconds=1)
    signals = repos.signals.find_between(start, last, track=track, limit=MAX_SIGNALS)
    trades = repos.paper_trades.find_between(start, last, track=track, limit=MAX_TRADES)
    positions = [p for p in repos.positions.find_open(track)
                 if start <= ensure_utc(p.opened_at) < end and p.quantity != 0]
    return DayActivity(track, day, signals, trades, positions)


@dataclass
class TradeRow:
    """One row of the "Trades today" table; `key` selects its chart."""

    key: str
    status: Literal["OPEN", "CLOSED"]
    symbol: str
    side: str
    quantity: int
    entry_time: datetime
    entry_price: float
    exit_time: datetime | None
    exit_price: float | None
    exit_reason: str
    pnl: float | None  # closed: net P&L; open: unrealised (before exit charges)
    stop: float | None = None  # options_c2 / c4: the last stop level
    target: float | None = None
    slippage: float | None = None  # rupees lost to slippage (open position: entry only)
    held: float | None = None  # minutes

    def as_dict(self) -> dict[str, Any]:
        return {"Status": self.status, "Symbol": contract_name(self.symbol), "Exchange": exchange_of(self.symbol),
                "Side": self.side, "Qty": self.quantity,
                "Entry": _ist(self.entry_time)[:5], "Entry price": self.entry_price,
                "SL": self.stop, "Target": self.target,
                "Exit": _ist(self.exit_time)[:5] if self.exit_time else "",
                "Exit price": self.exit_price, "Exit reason": self.exit_reason,
                "P&L (Rs)": self.pnl, "Slippage (Rs)": self.slippage, "Held (min)": self.held}


def trade_key(trade: PaperTrade) -> str:
    return f"trade:{trade.trade_id}"


def position_key(position: Position) -> str:
    return f"open:{position.symbol}"


def _minutes(start: datetime, end: datetime) -> float:
    return round((ensure_utc(end) - ensure_utc(start)).total_seconds() / 60, 1)


def trade_rows(activity: DayActivity, now: datetime | None = None) -> list[TradeRow]:
    rows = [TradeRow(trade_key(t), "CLOSED", t.symbol, t.direction, t.quantity, t.entry_time,
                     t.entry_price, t.exit_time, t.exit_price, t.exit_reason, t.net_pnl,
                     stop=current_stop(t.stop_loss, t.details.get("plan")), target=t.target or None,
                     slippage=t.slippage_cost, held=_minutes(t.entry_time, t.exit_time)) for t in activity.trades]
    rows += [TradeRow(position_key(p), "OPEN", p.symbol, "LONG" if p.quantity > 0 else "SHORT",
                      abs(p.quantity), p.opened_at, p.avg_price, None, p.last_price, "open (unrealised)",
                      unrealised_pnl(p), stop=current_stop(p.stop_loss, p.details.get("plan")),
                      target=p.target or None, slippage=position_fill(p, None, SIGNAL_INTERVAL).slippage,
                      held=_minutes(p.opened_at, now) if now else None) for p in activity.positions]
    return sorted(rows, key=lambda r: ensure_utc(r.entry_time))


# ---------------------------------------------------------------- one chart

@dataclass
class ChartData:
    track: str
    day: date
    symbol: str  # equity: the stock; options: the FUTURES symbol (signal source)
    interval: str  # of the option PREMIUM panel; the price panel is always 5-min (the strategy's)
    candles: pd.DataFrame  # 5-min, with indicators, only the chosen day
    markers: list[Marker] = field(default_factory=list)
    lines: list[Line] = field(default_factory=list)
    option_symbol: str | None = None
    premium: pd.DataFrame | None = None  # option candles of the day (None: not an options chart)
    notes: list[str] = field(default_factory=list)
    open_pnl: dict[str, float | None] = field(default_factory=dict)  # open positions: unrealised P&L
    rsi_band: tuple[float, float] = (55.0, 70.0)
    rsi_band_short: tuple[float, float] | None = None
    volume_multiplier: float = 1.5
    trade_times: dict[str, tuple[datetime, datetime]] = field(default_factory=dict)  # trade key -> entry, exit / now
    fills: dict[str, list[Fill]] = field(default_factory=dict)  # trade key -> fills vs market

    expiry_day: bool = False  # options tracks: this day was an options expiry day
    no_data: bool = False  # nothing at all for this day (yet): show NO_DATA, not an empty chart

    @property
    def is_options(self) -> bool:
        return is_options(self.track)

    def focus(self, wanted: str | None) -> str | None:
        """The trade to show: the wanted one if it is on this chart, else the latest."""
        if wanted in self.trade_times:
            return wanted
        return max(self.trade_times, key=lambda k: self.trade_times[k][0]) if self.trade_times else None

    def counts(self) -> dict[str, int]:
        """For scripts/check_charts.py and the tests."""
        kinds = [m.kind for m in self.markers]
        return {"candles": len(self.candles),
                "premium_candles": 0 if self.premium is None else len(self.premium),
                "signals": kinds.count("SIGNAL"), "skipped": kinds.count("SKIPPED"),
                "entries": kinds.count("ENTRY"), "exits": kinds.count("EXIT"),
                "sl_lines": sum(line.kind in STOP_KINDS for line in self.lines),
                "target_lines": sum(line.kind == "TARGET" for line in self.lines)}


NO_DATA = "No data for this date yet."
STOP_KINDS = ("STOP", "STOP_STEPS", "FUTURES_STOP", "CANDLE_STOP")


def expiry_day_note(trades: list[PaperTrade]) -> str:
    same_day = sorted({t.symbol for t in trades if bought_same_day_expiry(t)})
    bought = f"contracts bought that expired the same day: {', '.join(same_day)}" if same_day else \
        "no contract that expired the same day was bought"
    return f"EXPIRY DAY: NIFTY weekly options expired on this day; {bought}."


def build_chart(repos: Any, settings: Settings, track: str, symbol: str, day: date,
                interval: str = "FIVE_MINUTE", option_symbol: str | None = None,
                activity: DayActivity | None = None, now: datetime | None = None) -> ChartData:
    """Everything one chart needs. Equity: `symbol` = the stock. Options: `symbol` = the
    NIFTY futures (signals) and `option_symbol` = the contract (premium panel).
    The price panel always uses 5-min candles: the strategy's own timeframe, so the
    EMA / VWAP / RSI values are the ones the strategy saw. `interval` (5-min or 1-min)
    is used for the option premium panel."""
    cfg = strategy_config(settings, track)
    activity = activity or day_activity(repos, track, day)
    options = is_options(track)
    candles = with_indicators(load_candles(repos, symbol, day, SIGNAL_INTERVAL), cfg, day)
    data = ChartData(track=track, day=day, symbol=symbol, interval=interval, candles=candles,
                     option_symbol=option_symbol, rsi_band=(cfg.rsi_long_min, cfg.rsi_long_max),
                     volume_multiplier=cfg.volume_multiplier)
    if options or cfg.allow_short:  # the options tracks always use the mirror SHORT rule (buy a PUT)
        data.rsi_band_short = (cfg.rsi_short_min, cfg.rsi_short_max)
    if candles.empty:
        data.notes.append(f"No 5-min candles stored for {contract_name(symbol)} on {day}.")
    data.markers += signal_markers([s for s in activity.signals if s.symbol == symbol], activity.trades)
    now = ensure_utc(now) if now is not None else None
    if options:
        trades = [t for t in activity.trades if option_symbol is None or t.symbol == option_symbol]
        positions = [p for p in activity.positions if option_symbol is None or p.symbol == option_symbol]
        if option_symbol is not None:
            data.premium = load_candles(repos, option_symbol, day, interval, warmup=0)
            if data.premium.empty:
                data.notes.append(f"No premium candles stored for {contract_name(option_symbol)} on {day} (they are only "
                                  "recorded from 15 Dec 2026, from live ticks). Only the entry and exit "
                                  "points are shown.")
    else:
        trades = [t for t in activity.trades if t.symbol == symbol]
        positions = [p for p in activity.positions if p.symbol == symbol]
    shown = data.premium if options else candles  # the candles of the panel with the trade's prices
    shown_interval = interval if options else SIGNAL_INTERVAL
    reasons = {s.signal_id: s.reason for s in activity.signals}
    for t in trades:
        fills = trade_fills(t, shown, shown_interval)
        _add_trade(data, trade_key(t), (t.entry_time, t.exit_time), fills, trade_markers(t, options),
                   [*level_lines(t, options), *trade_lines(t, options)], reasons.get(t.signal_id or ""))
    for p in positions:
        until = now or ensure_utc(datetime.now(UTC))
        fills = [position_fill(p, shown, shown_interval)]
        _add_trade(data, position_key(p), (p.opened_at, until), fills, position_markers(p, options),
                   [entry_line(p.avg_price, p.opened_at, until, options, live=True),
                    *position_lines(p, until, options)], reasons.get(p.signal_id or ""))
        data.open_pnl[p.symbol] = unrealised_pnl(p)
    if candles.empty and not data.markers and (data.premium is None or data.premium.empty):
        data.no_data, data.notes = True, [NO_DATA]  # e.g. today before the market opens
    elif options and day in expiry_days(repos, day, day, activity.trades):
        data.expiry_day = True
        data.notes.insert(0, expiry_day_note(activity.trades))
    return data


def entry_line(price: float, start: datetime, end: datetime, options: bool, live: bool = False) -> Line:
    return Line("ENTRY", f"Entry {_fmt(price)}", [(start, price), (end, price)], "premium" if options else "price",
                live=live)


def level_lines(trade: PaperTrade, options: bool = False) -> list[Line]:
    """The entry price (entry to exit) and the exit price (from the exit on)."""
    return [entry_line(trade.entry_price, trade.entry_time, trade.exit_time, options),
            Line("EXIT", trade.exit_reason, [(trade.exit_time, trade.exit_price)],
                 "premium" if options else "price")]


def indicator_text(candles: pd.DataFrame, at: datetime) -> str:
    """The indicators of the last candle that had CLOSED at `at` (what the strategy knew then)."""
    if candles.empty:
        return ""
    closed = candles[candles["timestamp"] + timedelta(minutes=5) <= pd.Timestamp(ensure_utc(at))]
    if closed.empty:
        return ""
    row = closed.iloc[-1]
    ratio = row["volume"] / row["volume_avg"] if row["volume_avg"] else None
    parts = [f"{name} {_fmt(float(row[column]), digits)}" for column, name, digits in (
        ("ema_fast", "EMA fast", 2), ("ema_slow", "EMA slow", 2), ("vwap", "VWAP", 2), ("rsi", "RSI", 1))
        if not pd.isna(row[column])]
    if ratio is not None and not pd.isna(ratio):
        parts.append(f"volume {ratio:.1f}x average")
    return f"{_ist(row['timestamp'].to_pydatetime())[:5]} candle: " + ", ".join(parts) if parts else ""


def _add_trade(data: ChartData, key: str, times: tuple[datetime, datetime], fills: list[Fill],
               markers: list[Marker], lines: list[Line], entry_reason: str | None) -> None:
    """Put one trade on the chart; the hover texts also get the reason, slippage and indicators."""
    data.trade_times[key], data.fills[key] = times, fills
    by_kind = {f.kind: f for f in fills}
    for marker in markers:
        fill = by_kind.get(marker.kind)  # type: ignore[call-overload]
        if marker.kind == "ENTRY" and entry_reason:
            marker.text += f"<br>Reason: {entry_reason}"
        if fill is not None:
            own_price = marker.price == fill.price  # not the copy on the futures panel
            marker.alert = fill.outside and own_price
            marker.text += f"<br>{fill.slippage_text().capitalize()}<br>{fill.range_text().capitalize()}"
            if fill.outside:
                marker.text += f"<br><b>{FILL_OUTSIDE}</b>"
        values = indicator_text(data.candles, marker.at)
        marker.text += f"<br>{values}" if values else ""
    for line in lines:
        line.key = key
    data.markers += markers
    data.lines += lines


# ---------------------------------------------------------------- selectors

def futures_symbol(repos: Any, activity: DayActivity) -> str | None:
    """The NIFTY futures the options tracks used that day: from that day's signals, else the
    newest options signal before it, else the trader's heartbeat. Each is one small indexed
    lookup; the candidate is used only if it has candles that day."""
    for s in activity.signals:
        return s.symbol
    _start, end = day_window(activity.day)
    candidates: list[str] = []
    doc = repos.signals.collection.find_one({"track": {"$in": list(OPTIONS_TRACKS)}, "timestamp": {"$lt": end}},
                                            {"_id": 0, "symbol": 1}, sort=[("timestamp", DESCENDING)])
    if doc:
        candidates.append(doc["symbol"])
    beat = repos.system_state.collection.find_one({"key": HEARTBEAT_KEY}, {"_id": 0, "value": 1}) or {}
    for name, value in (beat.get("value") or {}).items():
        if name.startswith("track_") and isinstance(value, dict) and value.get("future"):
            candidates.append(str(value["future"]))
    for symbol in candidates:
        if has_interval(repos, symbol, activity.day, SIGNAL_INTERVAL):
            return symbol
    return candidates[0] if candidates else None


def option_symbols(activity: DayActivity) -> list[str]:
    """Option contracts the track traded (or holds) that day, in time order."""
    seen: list[str] = []
    for row in trade_rows(activity):
        if row.symbol not in seen:
            seen.append(row.symbol)
    return seen


def equity_symbols(activity: DayActivity, universe: list[str]) -> list[str]:
    """Stocks with a signal or trade that day first, then the rest of the universe."""
    first: list[str] = []
    for name in [s.symbol for s in activity.signals] + [r.symbol for r in trade_rows(activity)]:
        if name not in first:
            first.append(name)
    return first + sorted(set(universe) - set(first))


def has_interval(repos: Any, symbol: str, day: date, interval: str) -> bool:
    start, end = day_window(day)
    return repos.candles.collection.find_one({"symbol": symbol, "interval": interval,
                                   "timestamp": {"$gte": start, "$lt": end}}, {"_id": 1}) is not None



FUTURES_PLACEHOLDER = "NIFTY futures"


def charts_for_day(repos: Any, settings: Settings, track: str, day: date, universe: list[str] | None = None,
                   now: datetime | None = None) -> list[ChartData]:
    """Every chart the page would draw for this track and day (same code path as the page):
    equity: each stock with a signal or trade (else the first stock of `universe`);
    options: the futures + each option contract traded or held (else the futures alone)."""
    activity = day_activity(repos, track, day)
    if is_options(track):
        symbol = futures_symbol(repos, activity) or FUTURES_PLACEHOLDER
        contracts: list[str | None] = list(option_symbols(activity)) or [None]
        return [build_chart(repos, settings, track, symbol, day, option_symbol=c, activity=activity, now=now)
                for c in contracts]
    symbols = equity_symbols(activity, [])
    if not symbols and universe:
        symbols = [sorted(universe)[0]]
    if not symbols:
        empty = with_indicators(pd.DataFrame(columns=["timestamp", "open", "high", "low", "close", "volume"]),
                                strategy_config(settings))
        return [ChartData(track=track, day=day, symbol="", interval=SIGNAL_INTERVAL, candles=empty,
                          notes=[NO_DATA], no_data=True)]
    return [build_chart(repos, settings, track, s, day, activity=activity, now=now) for s in symbols]
