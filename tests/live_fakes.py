"""Test helpers for the live paper trader: fake prices, ticks, history API and feed.

Nothing here touches the network or a real broker.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Any, Callable

import pandas as pd

from autotrade.broker.instruments import Instrument
from autotrade.data.candles import CANDLE_COLUMNS, empty_candle_frame
from autotrade.db.models import Signal
from autotrade.strategy.base import Strategy, closed_candles
from autotrade.timeutils import IST, UTC, ensure_utc

DAY = date(2026, 12, 9)  # a Wednesday
TOKENS = {"3045": "SBIN", "1594": "INFY", "11536": "TCS"}
INSTRUMENTS = {sym: Instrument(symbol=sym, trading_symbol=f"{sym}-EQ", token=tok)
               for tok, sym in TOKENS.items()}

PriceFn = Callable[[str, datetime], float]


def ist(hour: int, minute: int, second: int = 0, day: date = DAY) -> datetime:
    return datetime.combine(day, time(hour, minute, second), IST)


def quote(token: str, price: float, cum_volume: int, at: datetime, mode: int = 2) -> dict[str, Any]:
    """A message shaped like SmartWebSocketV2's parsed QUOTE packet (price in paise)."""
    return {
        "subscription_mode": mode, "exchange_type": 1, "token": token,
        "last_traded_price": int(round(price * 100)),
        "volume_trade_for_the_day": cum_volume,
        "exchange_timestamp": int(ensure_utc(at).timestamp() * 1000),
    }


class ScriptedStrategy(Strategy):
    """Emits exactly the signals it is told to: {(symbol, candle start): "LONG"/"SHORT"}."""

    name = "scripted"

    def __init__(self, script: dict[tuple[str, datetime], str]) -> None:
        self.script = {(s, ensure_utc(t)): side for (s, t), side in script.items()}

    def generate_signals(self, symbol: str, candles: pd.DataFrame, now: datetime | None = None) -> list[Signal]:
        out = []
        for row in closed_candles(candles, now).itertuples(index=False):
            ts = row.timestamp.to_pydatetime()
            side = self.script.get((symbol, ts))
            if side:
                out.append(Signal(symbol=symbol, timestamp=ts, strategy=self.name, side=side,
                                  price=float(row.close), reason="scripted test signal"))
        return out


def candle_from_prices(price: PriceFn, symbol: str, start: datetime, volume: int = 15000) -> dict[str, Any]:
    """OHLC of one 5-minute bucket, sampling the price every 10 seconds."""
    samples = [price(symbol, start + timedelta(seconds=10 * k)) for k in range(30)]
    return {"timestamp": pd.Timestamp(ensure_utc(start)), "open": samples[0], "high": max(samples),
            "low": min(samples), "close": samples[-1], "volume": volume}


class FakeFetcher:
    """Stands in for CandleFetcher: builds history candles from a price function."""

    def __init__(self, price: PriceFn, fail_for: set[str] | None = None) -> None:
        self.price = price
        self.fail_for = fail_for or set()
        self.calls: list[tuple[str, datetime, datetime]] = []

    def fetch(self, instrument: Instrument, start: datetime, end: datetime,
              interval: str = "FIVE_MINUTE") -> pd.DataFrame:
        start, end = ensure_utc(start), ensure_utc(end)
        self.calls.append((instrument.symbol, start, end))
        if instrument.symbol in self.fail_for:
            raise RuntimeError("history API unavailable")
        rows = []
        day = start.astimezone(IST).date()
        while day <= end.astimezone(IST).date():
            if day.weekday() < 5:
                bucket = datetime.combine(day, time(9, 15), IST).astimezone(UTC)
                close = datetime.combine(day, time(15, 30), IST).astimezone(UTC)
                while bucket < close:
                    if start <= bucket <= end:
                        rows.append(candle_from_prices(self.price, instrument.symbol, bucket))
                    bucket += timedelta(minutes=5)
            day += timedelta(days=1)
        if not rows:
            return empty_candle_frame()
        frame = pd.DataFrame(rows, columns=CANDLE_COLUMNS)
        frame["timestamp"] = pd.to_datetime(frame["timestamp"], utc=True)
        return frame


class FakeFeed:
    """Stands in for MarketFeed. Tests push messages through LiveSession directly."""

    def __init__(self) -> None:
        self.alive = True
        self.connects = 0
        self.stops = 0
        self.queued: list[list[dict[str, Any]]] = []

    def start(self) -> None:
        self.connects += 1

    def stop(self) -> None:
        self.stops += 1

    def reconnect(self) -> None:
        self.stop()
        self.start()

    def drain(self, timeout: float = 0.5) -> list[dict[str, Any]]:
        return self.queued.pop(0) if self.queued else []
