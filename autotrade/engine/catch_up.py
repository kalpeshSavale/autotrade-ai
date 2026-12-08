"""Filling the engine's candle history from Angel One's history API.

* warm_up(): at start-up, load the last 3 trading days for every symbol.
* GapFiller: during the day, when a live candle is "partial" (we started in
  the middle of it) or candles are missing (the feed was down), download the
  real candles and use them instead.

Both only READ market data through CandleFetcher (which uses the read-only gateway).
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Callable

import pandas as pd
from pydantic import BaseModel, Field

from autotrade.broker.instruments import Instrument
from autotrade.data.candle_aggregator import AggregatedCandle
from autotrade.data.candles import CandleFetcher
from autotrade.data.warmup import warmup_frame
from autotrade.db.models import Candle
from autotrade.engine.market_hours import MARKET_OPEN, ist_datetime
from autotrade.engine.reporter import EventReporter
from autotrade.engine.trading_engine import TradingEngine
from autotrade.errors import LiveTradingDisabledError
from autotrade.timeutils import ist_today

logger = logging.getLogger(__name__)


class WarmupResult(BaseModel):
    loaded: dict[str, int] = Field(default_factory=dict)  # symbol -> candles loaded
    failed: dict[str, str] = Field(default_factory=dict)  # symbol -> error message


def warm_up(
    engine: TradingEngine,
    fetcher: CandleFetcher,
    instruments: list[Instrument],
    now: datetime,
    reporter: EventReporter,
    trading_days: int = 3,
    progress: Callable[[str], None] | None = None,
) -> WarmupResult:
    """Download and load past candles for every symbol. Failures are reported, not fatal."""
    result = WarmupResult()
    for number, instrument in enumerate(instruments, start=1):
        try:
            frame = warmup_frame(fetcher, instrument, now, trading_days)
            engine.load_history(instrument.symbol, frame)
            engine.repos.candles.upsert_dataframe(instrument.symbol, frame)
            result.loaded[instrument.symbol] = len(frame)
        except LiveTradingDisabledError:
            raise
        except Exception as exc:
            result.failed[instrument.symbol] = f"{type(exc).__name__}: {exc}"[:200]
        if progress is not None and (number % 10 == 0 or number == len(instruments)):
            progress(f"  warm-up {number}/{len(instruments)} symbols done")
    counts = sorted(result.loaded.values())
    reporter.info(f"Warm-up done: {len(result.loaded)} symbols loaded "
                  f"({counts[0] if counts else 0}-{counts[-1] if counts else 0} candles each)",
                  loaded=len(result.loaded), failed=sorted(result.failed))
    for symbol, error in result.failed.items():
        reporter.warning(f"warm-up failed for {symbol} ({error}); it will have no signals until "
                         f"enough live candles arrive", symbol=symbol)
    return result


def _to_candles(symbol: str, frame: pd.DataFrame) -> list[Candle]:
    return [Candle(symbol=symbol, timestamp=row.timestamp.to_pydatetime(), open=row.open,
                   high=row.high, low=row.low, close=row.close, volume=int(row.volume))
            for row in frame.itertuples(index=False)]


class GapFiller:
    """Replace partial live candles and fill missing ones with history-API candles."""

    def __init__(
        self,
        fetcher: CandleFetcher,
        instruments: dict[str, Instrument],
        reporter: EventReporter,
        interval_minutes: int = 5,
    ) -> None:
        self.fetcher = fetcher
        self.instruments = instruments
        self.reporter = reporter
        self.interval = timedelta(minutes=interval_minutes)

    def gap_start(self, engine: TradingEngine, candle: Candle) -> datetime | None:
        """First missing candle time before `candle`, or None if nothing is missing."""
        session_open = ist_datetime(ist_today(candle.timestamp), MARKET_OPEN)
        last = engine.last_history_time(candle.symbol)
        expected = session_open if last is None else max(last + self.interval, session_open)
        return expected if expected < candle.timestamp else None

    def fill(self, engine: TradingEngine, closed: list[AggregatedCandle]) -> tuple[list[Candle], set[str]]:
        """Returns (candles to give the engine, symbols whose candle is still partial)."""
        result: list[Candle] = []
        still_partial: set[str] = set()
        work = [(agg, self.gap_start(engine, agg.candle)) for agg in closed]
        needed = [(agg, gap) for agg, gap in work if agg.partial or gap is not None]
        if needed:
            self.reporter.info(f"{' ' * 8}Catching up {len(needed)} partial/missing candle(s) "
                               f"from Angel One history...", symbols=[a.candle.symbol for a, _ in needed])
        fixes = {id(agg): self._fetch(engine, agg, gap) for agg, gap in needed}
        for agg, _ in work:
            fixed = fixes.get(id(agg))
            if fixed is not None:
                result.append(fixed)
            else:
                result.append(agg.candle)
                if agg.partial:
                    still_partial.add(agg.candle.symbol)
        return result, still_partial

    def _fetch(self, engine: TradingEngine, agg: AggregatedCandle, gap: datetime | None) -> Candle | None:
        candle = agg.candle
        instrument = self.instruments.get(candle.symbol)
        if instrument is None:
            return None
        start = gap or candle.timestamp
        try:
            frame = self.fetcher.fetch(instrument, start, candle.timestamp + timedelta(minutes=1))
        except LiveTradingDisabledError:
            raise
        except Exception as exc:
            logger.warning("Catch-up fetch failed for %s: %s", candle.symbol, exc)
            return None
        candles = _to_candles(candle.symbol, frame)
        engine.add_history(c for c in candles if c.timestamp < candle.timestamp)
        return next((c for c in candles if c.timestamp == candle.timestamp), None)


def refresh_open_prices(engine: TradingEngine, gateway: object, instruments: dict[str, Instrument]) -> int:
    """After a restart, fetch the latest price (LTP, read-only) of each reloaded
    open position, so a square-off before the first tick uses a fresh price.
    Returns how many prices were updated."""
    updated = 0
    for symbol in list(engine.executor.open_positions):
        instrument = instruments.get(symbol)
        if instrument is None:
            continue
        try:
            response = gateway.ltp_data(instrument.exchange, instrument.trading_symbol,  # type: ignore[attr-defined]
                                        instrument.token)
            ltp = float(response["data"]["ltp"])
        except LiveTradingDisabledError:
            raise
        except Exception as exc:
            logger.warning("Could not refresh price of %s: %s", symbol, exc)
            continue
        if ltp > 0:
            engine.executor.mark_price(symbol, ltp)
            updated += 1
    return updated
