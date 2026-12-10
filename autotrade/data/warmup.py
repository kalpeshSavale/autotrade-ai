"""Past candles to warm up the indicators before live trading starts.

EMAs, RSI and the volume average need a few dozen candles before they mean
anything, so at start-up we load the last few trading days of 5-minute
candles (plus today's closed candles if we start after 09:15).

MongoDB FIRST: candles saved on earlier runs are read from MongoDB. Only the
part that is missing there is downloaded from Angel One (usually just
today's candles, or nothing at all). This keeps us well below Angel One's
request limits.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Any

import pandas as pd
from pydantic import BaseModel, ConfigDict

from autotrade.broker.instruments import Instrument
from autotrade.data.candles import CANDLE_COLUMNS, CandleFetcher, empty_candle_frame
from autotrade.timeutils import IST, ensure_utc, ist_today

# 3 trading days can span a long weekend plus holidays, so look back 10 calendar days.
LOOKBACK_CALENDAR_DAYS = 10
FIRST_CANDLE = time(9, 15)  # IST
LAST_CANDLE = time(15, 25)  # IST, the 15:25-15:30 candle
# A stored day counts as complete if it has the first and last candle and at
# least this many of the 75 candles (a few missing in the middle is fine).
MIN_CANDLES_FULL_DAY = 70


def select_warmup(frame: pd.DataFrame, now: datetime, trading_days: int = 3,
                  interval_minutes: int = 5) -> pd.DataFrame:
    """Keep closed candles of the last `trading_days` days before today, plus today's."""
    if frame.empty:
        return frame
    now = ensure_utc(now)
    closed = frame["timestamp"] + timedelta(minutes=interval_minutes) <= pd.Timestamp(now)
    frame = frame[closed]
    dates = frame["timestamp"].dt.tz_convert(IST).dt.date
    today = ist_today(now)
    earlier_days = sorted(d for d in set(dates) if d < today)[-trading_days:]
    keep = dates.isin(set(earlier_days) | {today})
    return frame[keep].reset_index(drop=True)


def warmup_frame(
    fetcher: CandleFetcher,
    instrument: Instrument,
    now: datetime,
    trading_days: int = 3,
    interval_minutes: int = 5,
) -> pd.DataFrame:
    """Download everything from Angel One (no MongoDB). Used for background retries."""
    now = ensure_utc(now)
    frame = fetcher.fetch(instrument, now - timedelta(days=LOOKBACK_CALENDAR_DAYS), now, "FIVE_MINUTE")
    return select_warmup(frame, now, trading_days, interval_minutes)


def expected_days(today: date, trading_days: int, holidays: set[date] | frozenset[date] = frozenset()
                  ) -> list[date]:
    """The last `trading_days` weekdays before `today` that are not known holidays (oldest first)."""
    days: list[date] = []
    day = today
    for _ in range(LOOKBACK_CALENDAR_DAYS + len(holidays)):
        if len(days) == trading_days:
            break
        day -= timedelta(days=1)
        if day.weekday() < 5 and day not in holidays:
            days.append(day)
    return sorted(days)


def _ist(day: date, at: time) -> pd.Timestamp:
    return pd.Timestamp(datetime.combine(day, at, IST)).tz_convert("UTC")


def _day_complete(times: set[pd.Timestamp], day: date, count: int) -> bool:
    return (count >= MIN_CANDLES_FULL_DAY and _ist(day, FIRST_CANDLE) in times
            and _ist(day, LAST_CANDLE) in times)


def missing_from(stored: pd.DataFrame, now: datetime, trading_days: int = 3,
                 holidays: set[date] | frozenset[date] = frozenset(),
                 interval_minutes: int = 5) -> datetime | None:
    """Earliest time from which candles must be DOWNLOADED, or None if MongoDB
    already has everything we need."""
    now = ensure_utc(now)
    today = ist_today(now)
    times = set(pd.to_datetime(stored["timestamp"], utc=True)) if not stored.empty else set()
    per_day: dict[date, int] = {}
    for ts in times:
        d = ts.tz_convert(IST).date()
        per_day[d] = per_day.get(d, 0) + 1

    for day in expected_days(today, trading_days, holidays):  # oldest first
        if not _day_complete(times, day, per_day.get(day, 0)):
            return _ist(day, FIRST_CANDLE).to_pydatetime()

    # Today: every candle that has already closed must be there.
    step = pd.Timedelta(minutes=interval_minutes)
    slot = _ist(today, FIRST_CANDLE)
    last = _ist(today, LAST_CANDLE)
    while slot <= last and slot + step <= pd.Timestamp(now):
        if slot not in times:
            return slot.to_pydatetime()
        slot += step
    return None


def new_holidays(fetched: pd.DataFrame, start: datetime, now: datetime) -> set[date]:
    """Weekdays in the downloaded range with NO candles although later days have
    candles: the market was closed (a holiday). Remembered so we don't ask again."""
    if fetched.empty:
        return set()
    dates = set(fetched["timestamp"].dt.tz_convert(IST).dt.date)
    last_with_data = max(dates)
    found, day = set(), ensure_utc(start).astimezone(IST).date()
    while day < last_with_data and day < ist_today(now):
        if day.weekday() < 5 and day not in dates:
            found.add(day)
        day += timedelta(days=1)
    return found


class WarmupLoad(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    frame: Any  # pd.DataFrame: candles to give the engine
    from_db: int  # candles that came from MongoDB
    downloaded: Any  # pd.DataFrame: candles downloaded now (to save to MongoDB)
    requested: bool  # True if Angel One was asked at all
    holidays: set[date] = set()
    # Gentle catch-up: today's small gap was NOT downloaded now; fill it from this
    # time in the background (one symbol at a time). None = nothing deferred.
    deferred_from: datetime | None = None


def load_warmup(
    stored: pd.DataFrame,
    fetcher: CandleFetcher,
    instrument: Instrument,
    now: datetime,
    trading_days: int = 3,
    holidays: set[date] | frozenset[date] = frozenset(),
    interval_minutes: int = 5,
    defer_under: timedelta | None = None,
) -> WarmupLoad:
    """Combine candles from MongoDB (`stored`) with ONLY the missing ones from Angel One.

    `defer_under`: if the only missing part is TODAY's last few candles and that gap
    is shorter than this (e.g. 30 minutes after a restart), nothing is downloaded now:
    the gap is returned as `deferred_from` for a gentle background fill."""
    now = ensure_utc(now)
    stored = stored[CANDLE_COLUMNS] if not stored.empty else empty_candle_frame()
    start = missing_from(stored, now, trading_days, holidays, interval_minutes)
    downloaded, found_holidays = empty_candle_frame(), set()
    if (start is not None and defer_under is not None and ist_today(start) == ist_today(now)
            and now - ensure_utc(start) < defer_under):
        frame = select_warmup(stored.reset_index(drop=True), now, trading_days, interval_minutes)
        return WarmupLoad(frame=frame, from_db=len(stored), downloaded=downloaded, requested=False,
                          deferred_from=ensure_utc(start))
    if start is not None:
        downloaded = fetcher.fetch(instrument, start, now, "FIVE_MINUTE")
        # Never keep (or save) the candle that is still forming: it would look
        # complete in MongoDB on the next start.
        if not downloaded.empty:
            closed = downloaded["timestamp"] + timedelta(minutes=interval_minutes) <= pd.Timestamp(now)
            downloaded = downloaded[closed].reset_index(drop=True)
        found_holidays = new_holidays(downloaded, start, now)
    parts = [f for f in (stored, downloaded) if not f.empty]
    merged = pd.concat(parts, ignore_index=True) if parts else empty_candle_frame()
    if not merged.empty:
        merged["timestamp"] = pd.to_datetime(merged["timestamp"], utc=True)
        # Downloaded candles come last, so they win over stored ones with the same time.
        merged = merged.drop_duplicates(subset="timestamp", keep="last").sort_values("timestamp")
    frame = select_warmup(merged.reset_index(drop=True), now, trading_days, interval_minutes)
    return WarmupLoad(frame=frame, from_db=len(stored), downloaded=downloaded,
                      requested=start is not None, holidays=found_holidays)
