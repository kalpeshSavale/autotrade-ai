"""NIFTY futures volume: ONE unit everywhere = QUANTITY (not lots).

What happened (found on 15 Dec 2026): Angel One's two sources use different units for futures:
  * live websocket ticks: volume in QUANTITY (e.g. 20150)
  * history API (getCandleData): the same candle's volume in LOTS (310; 310 x 65 = 20150)
Both were stored as they came. The volume rule (volume > 1.5 x average of 20 candles) then
compared today's quantity with yesterday's lots, so early in the day, and after every
mid-day gap fill, the average was far too low and "volume ok" was true too easily.
The VWAP of a day that mixed both units was wrong as well.

The fix has two parts:
  1. quantity_from_history(): CandleFetcher converts every NFO download to quantity.
  2. fix_stored_lots(): candles saved BEFORE the fix are corrected when they are READ
     (MongoDB itself is not changed). A volume in quantity is always a multiple of the lot
     size; a volume in lots almost never is. Only NIFTY futures up to LOTS_STORED_UNTIL are
     looked at: the bug only exists in candles of that time, when the lot size was 65.
"""

from __future__ import annotations

import math
import re
from datetime import date
from statistics import median

import pandas as pd

from autotrade.timeutils import IST

FUTURES_EXCHANGE = "NFO"
OLD_LOT_SIZE = 65  # NIFTY lot size in December 2026, when lots were stored
LOTS_STORED_UNTIL = date(2026, 12, 31)
NIFTY_FUTURES = re.compile(r"^NIFTY\d{2}(DEC26|JAN27|FEB27)FUT$")


def quantity_from_history(frame: pd.DataFrame, exchange: str, lot_size: int) -> pd.DataFrame:
    """History API candles with the volume in quantity (NFO: lots x lot size; NSE: unchanged)."""
    if exchange != FUTURES_EXCHANGE or lot_size <= 1 or frame.empty:
        return frame
    return frame.assign(volume=frame["volume"] * lot_size)


def day_in_quantity(volumes: list[int], lot: int = OLD_LOT_SIZE) -> list[int]:
    """One day's volumes, all in quantity. The day may be all lots, all quantity, or mixed."""
    in_lots = [v for v in volumes if v % lot]
    if not in_lots:
        return volumes  # every volume is a multiple of the lot size: already quantity
    typical = median(v * lot for v in in_lots)

    def fixed(v: int) -> int:
        if v == 0:
            return 0
        if v % lot:
            return v * lot
        # A multiple of the lot size on a day that has lots: quantity, or lots by coincidence
        # (e.g. 130 lots)? Take whichever reading is closer to the day's typical volume.
        return min((v, v * lot), key=lambda x: abs(math.log(x / typical)))

    return [fixed(v) for v in volumes]


def fix_stored_lots(symbol: str, frame: pd.DataFrame) -> pd.DataFrame:
    """Stored candles (any days) with old lot volumes converted to quantity. Never changes its input."""
    if frame.empty or not NIFTY_FUTURES.match(symbol):
        return frame
    days = pd.to_datetime(frame["timestamp"], utc=True).dt.tz_convert(IST).dt.date
    frame = frame.copy()
    for _, rows in frame.groupby(days[days <= LOTS_STORED_UNTIL]).groups.items():
        frame.loc[rows, "volume"] = day_in_quantity([int(v) for v in frame.loc[rows, "volume"]])
    return frame
