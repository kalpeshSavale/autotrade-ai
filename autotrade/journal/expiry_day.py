"""Options expiry days in the reports and charts (read-only).

Two different questions, kept apart on purpose:
  * was the TRADING DAY an options expiry day?
  * did the contract we BOUGHT expire that same day? (the risky kind)

How an expiry day is recognised, from what the trader saved:
  1. the flag "expiry_day" on the run, the signal or the trade (saved since 15 Dec 2026)
  2. older records: the day is the options expiry that an earlier run or trade used
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any, Iterable

from autotrade.db.models import PaperTrade
from autotrade.options.snapshot import EXPIRY_DAY
from autotrade.timeutils import IST, ensure_utc

LOOK_BACK = timedelta(days=45)  # runs before the period also know the coming expiry dates
SAME_DAY = "same-day expiry contract"
LATER_CONTRACT = "expiry day, later contract"
OTHER_DAY = "other days"


def _as_date(value: Any) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10]) if value else None
    except ValueError:
        return None


def entry_day(trade: PaperTrade) -> date:
    return ensure_utc(trade.entry_time).astimezone(IST).date()


def contract_expiry(trade: PaperTrade) -> date | None:
    return _as_date(trade.details.get("expiry"))


def bought_same_day_expiry(trade: PaperTrade) -> bool:
    return contract_expiry(trade) == entry_day(trade)


def expiry_days(repos: Any, first: date, last: date, trades: Iterable[PaperTrade] = ()) -> set[date]:
    """The options expiry days from `first` to `last` that the saved records know about."""
    found: set[date] = set()
    for run in repos.runs.find_between((first - LOOK_BACK).isoformat(), last.isoformat()):
        for info in (run.tracks or {}).values():
            if not isinstance(info, dict):
                continue
            found.add(_as_date(info.get("options_expiry")) or date.min)
            if info.get(EXPIRY_DAY):
                found.add(_as_date(run.trade_date) or date.min)
    for trade in trades:
        found.add(contract_expiry(trade) or date.min)
        if (trade.details.get("entry") or {}).get(EXPIRY_DAY):
            found.add(entry_day(trade))
    return {day for day in found if first <= day <= last}


def trade_label(trade: PaperTrade, days: set[date]) -> str:
    """SAME_DAY, LATER_CONTRACT or OTHER_DAY for one options trade."""
    if bought_same_day_expiry(trade):
        return SAME_DAY
    return LATER_CONTRACT if entry_day(trade) in days else OTHER_DAY


def days_text(days: Iterable[date]) -> str:
    return ", ".join(f"{d:%a %d %b %Y}" for d in sorted(days)) or "none"
