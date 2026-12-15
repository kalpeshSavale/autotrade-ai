"""Pre-entry "worst case" daily loss check (all tracks that have a stop-loss AND a daily limit).

Before a new paper entry, ask: if this trade AND every position the track already
has open go straight to their stop-losses, would today's loss go past the track's
daily max loss?

    worst case of the new trade = stop distance x quantity      (the stop-loss loss)
                                + estimated round-trip charges  (buy + sell, sell at the stop)
                                + estimated exit slippage       (the exit at the stop fills
                                                                 worse than the stop price;
                                                                 the entry fill price already
                                                                 includes its own slippage)

    open risk = the same worst case, added up for every position that is still open

    blocked if  -(realised P&L today) + open risk + worst case  >  daily max loss

Why open risk counts (15 Dec 2026, equity_a): each entry was checked as if it were
alone. With 3 positions open at the same time, all of them hit their stops and the
day ended at Rs -502.11, past the Rs 400 limit. The open positions' losses were
already possible when the last entries were made, but nobody added them up.

An open position counts from its ENTRY price to its stop plus round-trip charges
(its entry charges are only booked when it closes), never its current profit.
The options tracks hold at most 1 position and never enter while one is open, so
their open risk at an entry is always 0.

Exit slippage, two ways:
* options_c: OPTIONS_SL_SLIPPAGE_BUFFER_PCT of the stop amount (default 20%:
  Rs 250 stop -> Rs 50 margin). On 10 Dec 2026 the second stop-loss filled
  Rs 0.85 below its stop price = Rs 55 extra on a Rs 250 stop (22%).
* equity: PAPER_SLIPPAGE_PCT of the stop price (unchanged).

"Realised P&L today" is the track's booked net P&L after charges (a profit
earlier in the day leaves more room, exactly like the daily limit itself).

Example (10 Dec 2026, options_c, second trade): realised -238.98, entry 164.80,
stop 160.95, 65 qty -> worst case = 250.25 + charges ~72 + margin 50.05 = ~372
-> 238.98 + 372 = ~611 > 500 -> SKIP. (That trade really lost Rs 377.39.)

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
    open_risk: float = 0.0  # worst case of all positions already open in this track
    open_positions: int = 0

    @property
    def worst_case(self) -> float:
        return round(self.stop_loss_rupees + self.charges + self.slippage, 2)

    @property
    def loss_if_stopped(self) -> float:
        """Today's total loss if the new trade and all open ones hit their stops (positive = loss)."""
        return round(-self.realised_pnl_today + self.open_risk + self.worst_case, 2)

    @property
    def blocked(self) -> bool:
        return self.loss_if_stopped > self.daily_max_loss

    def reason(self) -> str:
        already_open = (f"worst case of {self.open_positions} open position(s) Rs {self.open_risk:,.2f}, "
                        if self.open_positions else "")
        return (f"{PRECHECK_WORDS}: realised today Rs {self.realised_pnl_today:+,.2f}, {already_open}worst case of "
                f"this trade Rs {self.worst_case:,.2f} (stop Rs {self.stop_loss_rupees:,.2f} + charges "
                f"Rs {self.charges:,.2f} + slippage Rs {self.slippage:,.2f}) -> possible loss today "
                f"Rs {self.loss_if_stopped:,.2f} would exceed the daily max loss Rs {self.daily_max_loss:,.2f}")


def worst_case_check(direction: Direction, entry_price: float, stop_price: float, quantity: int,
                     realised_pnl_today: float, daily_max_loss: float, rates: ChargeRates,
                     slippage_pct: float, stop_buffer_pct: float | None = None,
                     open_risk: float = 0.0, open_positions: int = 0) -> WorstCaseCheck:
    """Work out the numbers. `entry_price` is the real (simulated) fill price.
    `open_risk`: worst case (rupees) of the `open_positions` already open in this track.

    Exit slippage = `stop_buffer_pct` % of the stop amount if given (options),
    otherwise `slippage_pct` % of the stop price x quantity (equity)."""
    if quantity <= 0 or entry_price <= 0 or stop_price <= 0:
        raise ValueError("quantity and prices must be positive")
    stop_loss_rupees = abs(entry_price - stop_price) * quantity
    if direction == "LONG":  # buy now, sell at the stop
        charges = round_trip_charges(quantity, entry_price, stop_price, rates).total
    else:  # sell now, buy back at the stop
        charges = round_trip_charges(quantity, stop_price, entry_price, rates).total
    if stop_buffer_pct is not None:
        slippage = stop_loss_rupees * stop_buffer_pct / 100
    else:
        slippage = stop_price * quantity * slippage_pct / 100
    return WorstCaseCheck(realised_pnl_today=round(realised_pnl_today, 2),
                          stop_loss_rupees=round(stop_loss_rupees, 2), charges=round(charges, 2),
                          slippage=round(slippage, 2), daily_max_loss=daily_max_loss,
                          open_risk=round(open_risk, 2), open_positions=open_positions)
