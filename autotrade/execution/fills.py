"""Price rules for simulated fills. Pure functions: no database, no broker.

* Slippage always moves the price AGAINST us (we buy a bit higher and sell a
  bit lower than the market price we saw).
* Candle mode: if one candle touches BOTH the stop-loss and the target, we
  cannot know which came first, so we assume the STOP-LOSS hit first (the
  pessimistic choice).
* If the candle opens already beyond the stop-loss (a gap), we exit at the
  open, which is worse than the stop-loss price - just like a real market.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel

Direction = Literal["LONG", "SHORT"]
Action = Literal["BUY", "SELL"]
ExitReason = Literal["STOP_LOSS", "TARGET"]


def entry_action(direction: Direction) -> Action:
    return "BUY" if direction == "LONG" else "SELL"


def exit_action(direction: Direction) -> Action:
    return "SELL" if direction == "LONG" else "BUY"


def apply_slippage(price: float, action: Action, slippage_pct: float) -> float:
    """Market price -> our (slightly worse) fill price, rounded to paise."""
    factor = 1 + slippage_pct / 100 if action == "BUY" else 1 - slippage_pct / 100
    return round(price * factor, 2)


class ExitHit(BaseModel):
    reason: ExitReason
    price: float  # market price at the exit, BEFORE slippage


def candle_exit(
    direction: Direction, stop_loss: float, target: float,
    open_: float, high: float, low: float,
) -> ExitHit | None:
    """Did this candle hit the stop-loss or the target? Stop-loss wins ties."""
    if direction == "LONG":
        if low <= stop_loss:
            return ExitHit(reason="STOP_LOSS", price=min(open_, stop_loss))
        if high >= target:
            return ExitHit(reason="TARGET", price=max(open_, target))
        return None
    if high >= stop_loss:
        return ExitHit(reason="STOP_LOSS", price=max(open_, stop_loss))
    if low <= target:
        return ExitHit(reason="TARGET", price=min(open_, target))
    return None


def tick_exit(direction: Direction, stop_loss: float, target: float, price: float) -> ExitHit | None:
    """Live mode: check one traded price against stop-loss and target."""
    if direction == "LONG":
        if price <= stop_loss:
            return ExitHit(reason="STOP_LOSS", price=price)
        if price >= target:
            return ExitHit(reason="TARGET", price=price)
        return None
    if price >= stop_loss:
        return ExitHit(reason="STOP_LOSS", price=price)
    if price <= target:
        return ExitHit(reason="TARGET", price=price)
    return None
