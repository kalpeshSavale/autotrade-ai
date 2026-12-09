"""MFE / MAE and slippage for a finished paper trade (used by both tracks).

MFE (maximum favourable excursion): how far the price moved IN FAVOUR of the
trade at best while it was open. MAE (maximum adverse excursion): how far it
moved AGAINST the trade at worst. Both are positive sizes, measured from the
actual entry price, in % of the entry price and in rupees for the whole
quantity.

Example, LONG 100 shares bought at 200.00; while open the highest price seen
was 203.00 and the lowest 198.50:
    MFE = 3.00 per share = 1.5% = Rs 300;  MAE = 1.50 per share = 0.75% = Rs 150
For a SHORT, the lowest price is the favourable side.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from autotrade.timeutils import ensure_utc

Direction = Literal["LONG", "SHORT"]


@dataclass
class PriceRange:
    """Highest and lowest price seen while a position is open."""

    high: float
    low: float

    @classmethod
    def starting_at(cls, *prices: float | None) -> "PriceRange":
        values = [p for p in prices if p is not None and p > 0]
        return cls(high=max(values), low=min(values))

    def add(self, *prices: float | None) -> None:
        for price in prices:
            if price is not None and price > 0:
                self.high = max(self.high, price)
                self.low = min(self.low, price)


def excursion(direction: Direction, entry_price: float, seen: PriceRange, quantity: int) -> dict[str, float]:
    """MFE/MAE fields for a PaperTrade."""
    if direction == "LONG":
        best, worst = seen.high, seen.low
        favourable, adverse = best - entry_price, entry_price - worst
    else:
        best, worst = seen.low, seen.high
        favourable, adverse = entry_price - best, worst - entry_price
    favourable, adverse = max(favourable, 0.0), max(adverse, 0.0)
    return {
        "best_price": round(best, 2), "worst_price": round(worst, 2),
        "mfe_pct": round(favourable / entry_price * 100, 4), "mfe_rupees": round(favourable * quantity, 2),
        "mae_pct": round(adverse / entry_price * 100, 4), "mae_rupees": round(adverse * quantity, 2),
    }


def slippage_fields(direction: Direction, quantity: int, planned_entry: float | None, entry: float,
                    planned_exit: float | None, exit_: float) -> dict[str, Any]:
    """Planned (market) vs actual fill prices. slippage_cost > 0 means slippage cost money."""
    out: dict[str, Any] = {"planned_entry_price": planned_entry, "planned_exit_price": planned_exit}
    sign = 1 if direction == "LONG" else -1  # LONG: paying more on entry / getting less on exit hurts
    cost = 0.0
    if planned_entry is not None:
        out["entry_slippage"] = round(entry - planned_entry, 4)
        cost += sign * (entry - planned_entry) * quantity
    if planned_exit is not None:
        out["exit_slippage"] = round(exit_ - planned_exit, 4)
        cost += sign * (planned_exit - exit_) * quantity
    if planned_entry is not None or planned_exit is not None:
        out["slippage_cost"] = round(cost, 2)
    return out


def seconds_between(start: datetime, end: datetime) -> float:
    return round((ensure_utc(end) - ensure_utc(start)).total_seconds(), 3)
