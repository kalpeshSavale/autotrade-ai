"""Turns live SmartWebSocketV2 QUOTE ticks into 5-minute candles.

What a QUOTE tick gives us (per symbol):
  * last_traded_price          in PAISE  (245010 = Rs 2450.10)
  * volume_trade_for_the_day   CUMULATIVE shares traded so far today
  * exchange_timestamp         milliseconds since 1970 (UTC)

How candles are built:
  * Each tick goes into the 5-minute bucket its exchange time falls in
    (09:15-09:20, 09:20-09:25, ...). Only ticks between 09:15 and 15:30 IST count.
  * open = first price, high/low = extremes, close = last price in the bucket.
  * volume = cumulative day volume at the end of this candle MINUS the
    cumulative volume at the end of the previous candle.
  * A candle is closed when its 5 minutes are over (plus a few seconds of
    grace for late ticks), even if no new tick arrives. `close_due(now)` is
    called by the runner every half second to do this.
  * A tick that arrives for a candle that is already closed is ignored. Its
    volume is not lost: the next candle's volume difference includes it.

"Partial" candles: if the program starts (or restarts) in the middle of a
candle, we missed its first ticks, so its open and volume are wrong. Such
candles are marked partial=True so the runner can replace them with the
real candle from Angel One's history API.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Any

from pydantic import BaseModel, Field

from autotrade.db.models import Candle, UtcDatetime
from autotrade.engine.market_hours import MARKET_CLOSE, MARKET_OPEN, ist_datetime
from autotrade.timeutils import IST, UTC, ensure_utc, ist_today

PAISE_PER_RUPEE = 100
QUOTE_MODES = (2, 3)  # QUOTE and SNAP_QUOTE packets both carry volume
SECONDS_LIMIT = 10**11  # timestamps below this are in seconds, above in milliseconds


class QuoteTick(BaseModel):
    """One live price update, converted to rupees and UTC."""

    symbol: str
    price: float = Field(gt=0)  # rupees
    cumulative_volume: int = Field(ge=0)  # shares traded today so far
    timestamp: UtcDatetime  # exchange time


class AggregatedCandle(BaseModel):
    candle: Candle
    partial: bool = False  # True if we did not see the start of this candle
    ticks: int = 0


def parse_quote(message: Any, token_to_symbol: dict[str, str],
                exchange_type: int | None = None) -> QuoteTick | None:
    """Convert one websocket message into a QuoteTick. Returns None for
    anything we can't use (unknown token, LTP-only packet, missing values).
    `exchange_type`: only accept messages from this exchange segment (1 = NSE
    cash market). Tokens are only unique WITHIN a segment, so an NFO option
    could otherwise be mistaken for an equity with the same token number."""
    if not isinstance(message, dict):
        return None
    if exchange_type is not None and message.get("exchange_type", exchange_type) != exchange_type:
        return None
    if message.get("subscription_mode") not in QUOTE_MODES:
        return None
    symbol = token_to_symbol.get(str(message.get("token", "")).strip())
    paise = message.get("last_traded_price")
    volume = message.get("volume_trade_for_the_day")
    millis = message.get("exchange_timestamp")
    if symbol is None or not all(isinstance(v, (int, float)) for v in (paise, volume, millis)):
        return None
    if paise <= 0 or volume < 0 or millis <= 0:
        return None
    # Angel One sends milliseconds. Safety net: a value this small can only be
    # seconds (milliseconds would mean early 1973), so accept that too.
    seconds = millis / 1000 if millis >= SECONDS_LIMIT else millis
    return QuoteTick(
        symbol=symbol,
        price=round(paise / PAISE_PER_RUPEE, 2),
        cumulative_volume=int(volume),
        timestamp=datetime.fromtimestamp(seconds, UTC),
    )


@dataclass
class _Building:
    """A candle that is still being filled with ticks."""

    symbol: str
    start: datetime
    open: float
    high: float
    low: float
    close: float
    baseline_volume: int  # cumulative volume when this candle started
    last_volume: int  # cumulative volume at the latest tick
    partial: bool
    ticks: int = 1


class CandleAggregator:
    def __init__(
        self,
        started_at: datetime,
        interval_minutes: int = 5,
        close_grace_seconds: float = 3.0,
        session_open: time = MARKET_OPEN,
        session_close: time = MARKET_CLOSE,
    ) -> None:
        """`started_at`: when we started listening to ticks (used to spot partial candles)."""
        self.started_at = ensure_utc(started_at)
        self.interval = timedelta(minutes=interval_minutes)
        self.grace = timedelta(seconds=close_grace_seconds)
        self.session_open = session_open
        self.session_close = session_close
        self._building: dict[str, _Building] = {}
        self._finished: list[AggregatedCandle] = []
        self._baseline: dict[str, int] = {}  # cumulative volume at end of last closed candle
        self._last_closed_start: dict[str, datetime] = {}
        self.ticks_used = 0
        self.ticks_ignored = 0

    # ------------------------------------------------------------ public API

    def bucket_start(self, at: datetime) -> datetime:
        """Start of the candle `at` falls in. 5-minute buckets line up with
        09:15 IST because India's +05:30 offset is a whole number of 5 minutes."""
        seconds = int(self.interval.total_seconds())
        epoch = int(ensure_utc(at).timestamp())
        return datetime.fromtimestamp(epoch - epoch % seconds, UTC)

    def in_session(self, at: datetime) -> bool:
        t = ensure_utc(at).astimezone(IST).time()
        return self.session_open <= t < self.session_close

    def add_tick(self, tick: QuoteTick) -> None:
        if not self.in_session(tick.timestamp):
            self.ticks_ignored += 1  # pre-open or after-close ticks
            return
        start = self.bucket_start(tick.timestamp)
        building = self._building.get(tick.symbol)
        closed_start = self._last_closed_start.get(tick.symbol)
        if (building is not None and start < building.start) or (
            closed_start is not None and start <= closed_start
        ):
            self.ticks_ignored += 1  # late tick for a candle that's already done
            return
        if building is not None and start > building.start:
            self._finish(building)
            building = None
        if building is None:
            self._building[tick.symbol] = self._new_candle(tick, start)
        else:
            building.high = max(building.high, tick.price)
            building.low = min(building.low, tick.price)
            building.close = tick.price
            building.last_volume = max(building.last_volume, tick.cumulative_volume)
            building.ticks += 1
        self.ticks_used += 1

    def close_due(self, now: datetime) -> list[AggregatedCandle]:
        """Every candle whose 5 minutes (plus grace) are over, oldest first, then by symbol."""
        now = ensure_utc(now)
        for building in list(self._building.values()):
            if building.start + self.interval + self.grace <= now:
                self._finish(building)
        due = [c for c in self._finished if c.candle.timestamp + self.interval + self.grace <= now]
        self._finished = [c for c in self._finished if c not in due]
        return sorted(due, key=lambda c: (c.candle.timestamp, c.candle.symbol))

    # ------------------------------------------------------------ internals

    def _new_candle(self, tick: QuoteTick, start: datetime) -> _Building:
        baseline = self._baseline.get(tick.symbol)
        if baseline is None or tick.cumulative_volume < baseline:
            # First candle for this symbol (or the day's volume counter restarted).
            open_at = ist_datetime(ist_today(tick.timestamp), self.session_open)
            # Listening since before the open: the day's volume starts at 0.
            # Joined mid-day: we can only count volume from this tick onwards.
            baseline = 0 if self.started_at <= open_at else tick.cumulative_volume
        return _Building(
            symbol=tick.symbol, start=start, open=tick.price, high=tick.price, low=tick.price,
            close=tick.price, baseline_volume=baseline,
            last_volume=max(baseline, tick.cumulative_volume),
            partial=self.started_at > start,
        )

    def _finish(self, building: _Building) -> None:
        candle = Candle(
            symbol=building.symbol, timestamp=building.start, open=building.open,
            high=building.high, low=building.low, close=building.close,
            volume=max(0, building.last_volume - building.baseline_volume),
        )
        self._finished.append(AggregatedCandle(candle=candle, partial=building.partial,
                                               ticks=building.ticks))
        self._baseline[building.symbol] = building.last_volume
        self._last_closed_start[building.symbol] = building.start
        del self._building[building.symbol]
