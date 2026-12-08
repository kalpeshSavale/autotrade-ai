"""Past candles to warm up the indicators before live trading starts.

EMAs, RSI and the volume average need a few dozen candles before they mean
anything, so at start-up we download the last few trading days of 5-minute
candles (plus today's closed candles if we start after 09:15).
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pandas as pd

from autotrade.broker.instruments import Instrument
from autotrade.data.candles import CandleFetcher
from autotrade.timeutils import IST, ensure_utc, ist_today

# 3 trading days can span a long weekend plus holidays, so look back 10 calendar days.
LOOKBACK_CALENDAR_DAYS = 10


def warmup_frame(
    fetcher: CandleFetcher,
    instrument: Instrument,
    now: datetime,
    trading_days: int = 3,
    interval_minutes: int = 5,
) -> pd.DataFrame:
    """Closed 5-minute candles of the last `trading_days` full days before today,
    plus today's candles that have already closed."""
    now = ensure_utc(now)
    frame = fetcher.fetch(instrument, now - timedelta(days=LOOKBACK_CALENDAR_DAYS), now, "FIVE_MINUTE")
    if frame.empty:
        return frame
    closed = frame["timestamp"] + timedelta(minutes=interval_minutes) <= pd.Timestamp(now)
    frame = frame[closed]
    dates = frame["timestamp"].dt.tz_convert(IST).dt.date
    today = ist_today(now)
    earlier_days = sorted(d for d in set(dates) if d < today)[-trading_days:]
    keep = dates.isin(set(earlier_days) | {today})
    return frame[keep].reset_index(drop=True)
