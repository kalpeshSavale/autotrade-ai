"""The Strategy interface every trading strategy follows.

A strategy reads candles and returns Signal objects (trade ideas). It never
places orders: execution and risk checks happen elsewhere.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime, timedelta

import pandas as pd

from autotrade.db.models import Signal
from autotrade.timeutils import ensure_utc


def closed_candles(candles: pd.DataFrame, now: datetime | None, interval_minutes: int = 5) -> pd.DataFrame:
    """Drop candles that have not finished yet.

    A candle starting at 10:00 is only closed at 10:05 (for 5-minute candles).
    If `now` is None, all candles are treated as closed (e.g. backtests).
    """
    if now is None or candles.empty:
        return candles
    close_times = pd.to_datetime(candles["timestamp"], utc=True) + timedelta(minutes=interval_minutes)
    return candles[close_times <= pd.Timestamp(ensure_utc(now))]


class Strategy(ABC):
    """Base class. Subclasses set `name` and implement generate_signals."""

    name: str = "base"
    interval_minutes: int = 5

    @abstractmethod
    def generate_signals(
        self, symbol: str, candles: pd.DataFrame, now: datetime | None = None
    ) -> list[Signal]:
        """Return every signal in `candles` (oldest first), using closed candles only."""

    def latest_signal(
        self, symbol: str, candles: pd.DataFrame, now: datetime | None = None
    ) -> Signal | None:
        """The signal on the most recent CLOSED candle, if there is one.

        This is what a live loop calls every 5 minutes.
        """
        closed = closed_candles(candles, now, self.interval_minutes)
        if closed.empty:
            return None
        last_ts = ensure_utc(pd.Timestamp(closed["timestamp"].iloc[-1]).to_pydatetime())
        signals = self.generate_signals(symbol, closed, now=None)
        return next((s for s in signals if s.timestamp == last_ts), None)

    def evaluate_latest(
        self, symbol: str, candles: pd.DataFrame, now: datetime | None = None
    ) -> tuple[Signal | None, dict[str, bool] | None]:
        """latest_signal() plus a dict of which entry conditions were true on that
        candle (for the per-batch diagnostic line). Strategies that don't report
        their conditions return None for the dict."""
        return self.latest_signal(symbol, candles, now), None
