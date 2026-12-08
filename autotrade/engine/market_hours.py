"""NSE cash-market hours in India time (IST), as UTC datetimes.

Normal session: 09:15 to 15:30 IST, Monday to Friday. Exchange holidays are
not listed here; on a holiday the feed simply sends no ticks and the runner
prints a warning.
"""

from __future__ import annotations

from datetime import date, datetime, time

from autotrade.timeutils import IST, UTC, ensure_utc, ist_today

MARKET_OPEN = time(9, 15)
MARKET_CLOSE = time(15, 30)


def ist_datetime(day: date, at: time) -> datetime:
    """The moment `at` IST on `day`, returned in UTC."""
    return datetime.combine(day, at, IST).astimezone(UTC)


def market_open_at(now: datetime) -> datetime:
    return ist_datetime(ist_today(now), MARKET_OPEN)


def market_close_at(now: datetime) -> datetime:
    return ist_datetime(ist_today(now), MARKET_CLOSE)


def is_weekend(now: datetime) -> bool:
    return ensure_utc(now).astimezone(IST).weekday() >= 5  # 5 = Saturday, 6 = Sunday


def ist_clock(value: datetime, seconds: bool = False) -> str:
    """'09:20' (or '09:20:05') in India time, for console output."""
    return ensure_utc(value).astimezone(IST).strftime("%H:%M:%S" if seconds else "%H:%M")
