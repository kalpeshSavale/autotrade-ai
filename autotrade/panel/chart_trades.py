"""One trade on the chart (READ ONLY, pure functions): its price lines, its fills compared with
the market, and which part of the day the chart opens with.

Fill vs market: every paper fill is compared with the high and low of the candle in which it
happened (the same candles the chart shows). A fill outside that range is marked red. That is
not always a mistake: a buy fills at the market price PLUS slippage (or at the best ask), so it
can be slightly above the highest traded price. A large gap is worth a look.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Any, Literal

import pandas as pd

from autotrade.db.models import PaperTrade, Position
from autotrade.timeutils import IST, ensure_utc

ZOOMS = ("30m", "1h", "Day")
DEFAULT_ZOOM = "1h"
MIN_LINE = timedelta(minutes=30)  # 6 five-minute candles
MARGIN = timedelta(minutes=10)  # free space on each side of a long trade
OUTSIDE = "fill outside market range"
TOLERANCE = 0.005  # prices are rounded to paise
MINUTES = {"FIVE_MINUTE": 5, "ONE_MINUTE": 1}


@dataclass
class Fill:
    """One paper fill next to the market."""

    kind: Literal["ENTRY", "EXIT"]
    at: datetime
    price: float
    market: float | None  # price before slippage
    slippage: float | None  # rupees for the whole quantity; above 0 = it cost money
    slippage_pct: float | None  # of the market price; above 0 = it cost money
    low: float | None = None  # of the candle in which the fill happened
    high: float | None = None
    minutes: int = 5

    @property
    def outside(self) -> bool:
        return (self.low is not None and self.high is not None
                and not self.low - TOLERANCE <= self.price <= self.high + TOLERANCE)

    def slippage_text(self) -> str:
        if self.slippage is None or self.slippage_pct is None:
            return "slippage not recorded"
        return f"slippage Rs {self.slippage:,.2f} ({self.slippage_pct:.2f}%)"

    def range_text(self) -> str:
        if self.low is None or self.high is None:
            return "no candle stored for this moment"
        return f"{self.minutes}-min candle low {self.low:,.2f}, high {self.high:,.2f}"

    def text(self) -> str:
        market = f" · market {self.market:,.2f}" if self.market is not None else ""
        at = ensure_utc(self.at).astimezone(IST)
        return (f"{self.kind.capitalize()} {at:%H:%M:%S} · fill {self.price:,.2f}{market} · "
                f"{self.slippage_text()} · {self.range_text()}")


def candle_at(candles: pd.DataFrame | None, at: datetime, minutes: int) -> pd.Series | None:
    """The candle during which `at` happened (None if it is not stored)."""
    if candles is None or candles.empty:
        return None
    start = pd.Timestamp(ensure_utc(at)).floor(f"{minutes}min")
    rows = candles[candles["timestamp"] == start]
    return None if rows.empty else rows.iloc[-1]


def make_fill(kind: Literal["ENTRY", "EXIT"], at: datetime, price: float, market: float | None, quantity: int,
              buying: bool, candles: pd.DataFrame | None, interval: str) -> Fill:
    minutes = MINUTES.get(interval, 5)
    fill = Fill(kind, at, price, market, None, None, minutes=minutes)
    if market:
        worse = price - market if buying else market - price
        fill.slippage, fill.slippage_pct = round(worse * quantity, 2), round(worse / market * 100, 3)
    candle = candle_at(candles, at, minutes)
    if candle is not None:
        fill.low, fill.high = float(candle["low"]), float(candle["high"])
    return fill


def trade_fills(trade: PaperTrade, candles: pd.DataFrame | None, interval: str) -> list[Fill]:
    long = trade.direction == "LONG"
    return [make_fill("ENTRY", trade.entry_time, trade.entry_price, trade.planned_entry_price, trade.quantity,
                      long, candles, interval),
            make_fill("EXIT", trade.exit_time, trade.exit_price, trade.planned_exit_price, trade.quantity,
                      not long, candles, interval)]


def position_fill(position: Position, candles: pd.DataFrame | None, interval: str) -> Fill:
    planned = position.details.get("planned_entry_price")
    return make_fill("ENTRY", position.opened_at, position.avg_price,
                     float(planned) if isinstance(planned, (int, float)) else None, abs(position.quantity),
                     position.quantity > 0, candles, interval)


# ---------------------------------------------------------------- stop / target for the table

def current_stop(stop: float | None, plan: dict[str, Any] | None) -> float | None:
    """The last premium stop (options_c2 / c4: breakeven or trailing stop, before that the hard cap)."""
    if plan:
        level = plan.get("premium_stop") or plan.get("hard_cap_premium")
        return float(level) if level else None
    return stop or None  # 0 = this track has no stop


# ---------------------------------------------------------------- what the chart shows first

def visible_window(zoom: str, start: datetime | None, end: datetime | None, candles: pd.DataFrame,
                   anchor: datetime | None = None, day: Any = None) -> tuple[datetime, datetime]:
    """(from, to) in UTC. `start`/`end`: the selected trade (None: the hour around `anchor`,
    else the latest candles). A trade longer than the zoom is always shown completely."""
    if not candles.empty:
        first = candles["timestamp"].iloc[0].to_pydatetime()
        last = candles["timestamp"].iloc[-1].to_pydatetime() + timedelta(minutes=5)
    else:
        base = day or ensure_utc(start or anchor or datetime.now(IST)).astimezone(IST).date()
        first, last = (ensure_utc(datetime.combine(base, t, IST)) for t in (time(9, 15), time(15, 30)))
    if zoom == "Day":
        return first - timedelta(minutes=5), max(last, ensure_utc(end) if end else last) + timedelta(minutes=5)
    span = timedelta(minutes=30 if zoom == "30m" else 60)
    if start is not None:
        begin, finish = ensure_utc(start), ensure_utc(end or start)
        span = max(span, finish - begin + 2 * MARGIN)
        middle = begin + (finish - begin) / 2
    elif anchor is not None:
        middle = ensure_utc(anchor)
    else:
        return last - span, last + timedelta(minutes=5)
    return middle - span / 2, middle + span / 2


def stretched(points: list[tuple[datetime, float]], minimum: timedelta = MIN_LINE) -> list[tuple[datetime, float]]:
    """The last level goes on to the right until the line is at least `minimum` long, so it can
    be seen even when entry and exit are in the same candle. Steps stay where they are."""
    if not points:
        return points
    until = ensure_utc(points[0][0]) + minimum
    return points if ensure_utc(points[-1][0]) >= until else [*points, (until, points[-1][1])]
