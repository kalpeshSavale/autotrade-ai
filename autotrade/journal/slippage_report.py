"""What would past EQUITY paper trades have earned with a realistic slippage? (report only)

From 10 to 15 Dec 2026 PAPER_SLIPPAGE_PCT was 0.5% per fill instead of 0.05%. This
re-prices each affected trade: the SAME market prices, times and quantity, but entry and
exit fills at `slippage_pct`, and charges adjusted for the new order values.

Nothing is written: stored trades stay as they are.

It is an estimate. The stop-loss and target are set from the entry FILL, so with less
slippage they would have been slightly lower (LONG) and some trades could have been closed
at another moment or not stopped at all. The risk limits could also have allowed or
skipped other trades. Trades whose market price was not stored are counted as "unknown".
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Any

from pydantic import BaseModel

from autotrade.db.models import PaperTrade
from autotrade.execution.costs import ChargeRates, round_trip_charges
from autotrade.execution.fills import apply_slippage, entry_action, exit_action
from autotrade.timeutils import IST

ROUNDING_PCT = 0.02  # fills are rounded to paise: smaller differences are not "too much slippage"


class RepricedTrade(BaseModel):
    trade: PaperTrade
    old_slippage_pct: float  # per fill, the larger of entry and exit
    new_entry: float
    new_exit: float
    new_net: float


class SlippageReport(BaseModel):
    first_day: date
    last_day: date
    slippage_pct: float
    trades: int = 0
    unknown: int = 0
    affected: list[RepricedTrade] = []


def _slippage_pct(market: float, fill: float) -> float:
    return abs(fill - market) / market * 100


def reprice(trade: PaperTrade, slippage_pct: float, rates: ChargeRates) -> RepricedTrade | None:
    """The trade with `slippage_pct` per fill; None if its market prices are not stored."""
    market_in, market_out = trade.planned_entry_price, trade.planned_exit_price
    if not market_in or not market_out:
        return None
    side = trade.direction
    new_entry = apply_slippage(market_in, entry_action(side), slippage_pct)
    new_exit = apply_slippage(market_out, exit_action(side), slippage_pct)

    def charges(entry: float, exit_: float) -> float:
        buy, sell = (entry, exit_) if side == "LONG" else (exit_, entry)
        return round_trip_charges(trade.quantity, buy, sell, rates).total

    move = new_exit - new_entry if side == "LONG" else new_entry - new_exit
    # Keep the charges that were booked and only add the difference caused by the new prices.
    new_charges = trade.charges + charges(new_entry, new_exit) - charges(trade.entry_price, trade.exit_price)
    return RepricedTrade(
        trade=trade, new_entry=new_entry, new_exit=new_exit,
        new_net=round(move * trade.quantity - new_charges, 2),
        old_slippage_pct=round(max(_slippage_pct(market_in, trade.entry_price),
                                   _slippage_pct(market_out, trade.exit_price)), 3))


def build_slippage_report(repos: Any, first: date, last: date, slippage_pct: float,
                          rates: ChargeRates) -> SlippageReport:
    begin = datetime.combine(first, time(0), IST)
    end = datetime.combine(last + timedelta(days=1), time(0), IST) - timedelta(microseconds=1)
    report = SlippageReport(first_day=first, last_day=last, slippage_pct=slippage_pct)
    for trade in repos.paper_trades.find_between(begin, end):  # equity_a only
        report.trades += 1
        new = reprice(trade, slippage_pct, rates)
        if new is None:
            report.unknown += 1
        elif new.old_slippage_pct > slippage_pct + ROUNDING_PCT:
            report.affected.append(new)
    return report


def format_slippage_report(r: SlippageReport) -> str:
    out = [f"=== EQUITY SLIPPAGE CHECK | {r.first_day:%d %b %Y} - {r.last_day:%d %b %Y} (IST) | "
           f"report only, nothing is changed ===",
           f"Equity trades: {r.trades}; filled with much more than {r.slippage_pct:g}% slippage: {len(r.affected)}"
           + (f"; {r.unknown} unknown (no market price stored)" if r.unknown else "")]
    if not r.affected:
        return "\n".join(out)
    out.append(f"{'day':<7}{'symbol':<12}{'side':<6}{'qty':>5}{'slip %':>8}  {'exit':<12}"
               f"{'net stored':>11}{'net at ' + format(r.slippage_pct, 'g') + '%':>14}")
    by_day: dict[date, list[RepricedTrade]] = {}
    for a in r.affected:
        t, day = a.trade, a.trade.exit_time.astimezone(IST).date()
        by_day.setdefault(day, []).append(a)
        out.append(f"{day:%d %b} {t.symbol:<12}{t.direction:<6}{t.quantity:>5}{a.old_slippage_pct:>8.2f}  "
                   f"{t.exit_reason:<12}{t.net_pnl:>+11,.2f}{a.new_net:>+14,.2f}")
    for day, items in [*by_day.items(), (None, r.affected)]:
        old, new = sum(a.trade.net_pnl for a in items), sum(a.new_net for a in items)
        label = f"{day:%d %b}" if day else "TOTAL"
        out.append(f"{label}: {len(items)} trades, net Rs {old:+,.2f} stored -> Rs {new:+,.2f} at "
                   f"{r.slippage_pct:g}% ({new - old:+,.2f})")
    out.append("Estimate: same entries, exits and times, only the fills and charges re-priced. With less "
               "slippage the stop-losses would also have been a little lower, so some exits could differ.")
    return "\n".join(out)
