"""Pre-entry "worst case" daily loss check (all tracks that have a stop-loss AND a daily limit).

Before a new paper entry, ask: if this trade goes straight to its stop-loss,
would today's loss go past the track's daily max loss?

    worst case of the new trade = stop distance x quantity      (the stop-loss loss)
                                + estimated round-trip charges  (buy + sell, sell at the stop)
                                + estimated exit slippage       (the exit fill at the stop
                                                                 is assumed to be slippage_pct
                                                                 worse; the entry fill price
                                                                 already includes its slippage)

    blocked if  -(realised P&L today) + worst case  >  daily max loss

"Realised P&L today" is the track's booked net P&L after charges (a profit
earlier in the day leaves more room, exactly like the daily limit itself).

Example (10 Dec 2026, options_c): realised -238.98, worst case ~380 (stop 250 +
charges ~73 + slippage ~56) -> 238.98 + 380 = ~619 > 500 -> SKIP.

Tracks without a stop-loss or without a daily limit (options_c3) do not run
this check. Pure functions: no database, no broker.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel

from autotrade.execution.costs import ChargeRates, round_trip_charges

Direction = Literal["LONG", "SHORT"]

# The skip-reason text starts with this; skip_codes.py maps it to "daily_loss_precheck".
PRECHECK_WORDS = "daily loss pre-check"


class WorstCaseCheck(BaseModel):
    realised_pnl_today: float  # booked net P&L today (negative = loss)
    stop_loss_rupees: float  # stop distance x quantity
    charges: float  # estimated round-trip charges, exit at the stop
    slippage: float  # estimated exit slippage at the stop
    daily_max_loss: float  # positive rupees

    @property
    def worst_case(self) -> float:
        return round(self.stop_loss_rupees + self.charges + self.slippage, 2)

    @property
    def loss_if_stopped(self) -> float:
        """Today's total loss if the new trade hits its stop (positive = loss)."""
        return round(-self.realised_pnl_today + self.worst_case, 2)

    @property
    def blocked(self) -> bool:
        return self.loss_if_stopped > self.daily_max_loss

    def reason(self) -> str:
        return (f"{PRECHECK_WORDS}: realised today Rs {self.realised_pnl_today:+,.2f}, worst case of "
                f"this trade Rs {self.worst_case:,.2f} (stop Rs {self.stop_loss_rupees:,.2f} + charges "
                f"Rs {self.charges:,.2f} + slippage Rs {self.slippage:,.2f}) -> possible loss today "
                f"Rs {self.loss_if_stopped:,.2f} would exceed the daily max loss Rs {self.daily_max_loss:,.2f}")


def worst_case_check(direction: Direction, entry_price: float, stop_price: float, quantity: int,
                     realised_pnl_today: float, daily_max_loss: float, rates: ChargeRates,
                     slippage_pct: float) -> WorstCaseCheck:
    """Work out the numbers. `entry_price` is the real (simulated) fill price."""
    if quantity <= 0 or entry_price <= 0 or stop_price <= 0:
        raise ValueError("quantity and prices must be positive")
    stop_loss_rupees = abs(entry_price - stop_price) * quantity
    if direction == "LONG":  # buy now, sell at the stop
        charges = round_trip_charges(quantity, entry_price, stop_price, rates).total
    else:  # sell now, buy back at the stop
        charges = round_trip_charges(quantity, stop_price, entry_price, rates).total
    slippage = stop_price * quantity * slippage_pct / 100
    return WorstCaseCheck(realised_pnl_today=round(realised_pnl_today, 2),
                          stop_loss_rupees=round(stop_loss_rupees, 2), charges=round(charges, 2),
                          slippage=round(slippage, 2), daily_max_loss=daily_max_loss)
