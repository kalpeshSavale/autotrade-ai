"""Filling the engine's candle history from Angel One's history API.

* warm_up(): at start-up, load the last 3 trading days for every symbol:
  from MongoDB first, downloading only what is missing there. Symbols that
  still fail are handed to a WarmupRetrier (see warmup_retry.py), which keeps
  trying in the background instead of giving up.
* GapFiller: during the day, when a live candle is "partial" (we started in
  the middle of it) or candles are missing (the feed was down), download the
  real candles and use them instead.

GENTLE CATCH-UP (10 Dec 2026 fix). After each restart the first candle batch
asked Angel One for ALL 50 symbols at once ("Catching up 50 partial/missing
candles"), hit the rate limit, and the main loop was busy retrying for 10
minutes (13:15-13:25). Now, when the gap since the last saved candle is SHORTER
than CATCH_UP_BACKGROUND_UNDER_MINUTES (30):
  * no bulk download: the live candle (built from ticks) is used as it is;
  * the gap is filled one symbol at a time in the background (WarmupRetrier);
  * that symbol takes no signals until its gap is filled.
Longer gaps (e.g. the feed was down for an hour) are still downloaded at once,
but the download happens OUTSIDE the lock the exit (tick) thread needs.

Both only READ market data through CandleFetcher (which uses the read-only gateway).
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from contextlib import nullcontext
from typing import Any, Callable

import pandas as pd
from pydantic import BaseModel, Field

from autotrade.broker.api_budget import calling_as
from autotrade.broker.instruments import Instrument
from autotrade.data.candle_aggregator import AggregatedCandle
from autotrade.data.candles import CandleFetcher
from autotrade.data.warmup import LOOKBACK_CALENDAR_DAYS, load_warmup
from autotrade.db.guard import DatabaseUnavailable
from autotrade.db.models import Candle
from autotrade.engine.market_hours import MARKET_OPEN, ist_clock, ist_datetime
from autotrade.engine.reporter import EventReporter, plural
from autotrade.engine.trading_engine import TradingEngine
from autotrade.errors import LiveTradingDisabledError
from autotrade.log_redaction import short_error
from autotrade.timeutils import ensure_utc, ist_today

logger = logging.getLogger(__name__)


HOLIDAYS_KEY = "market_holidays"  # system_state: weekdays the market was closed


class WarmupResult(BaseModel):
    loaded: dict[str, int] = Field(default_factory=dict)  # symbol -> candles loaded
    failed: dict[str, str] = Field(default_factory=dict)  # symbol -> error message
    deferred: dict[str, datetime] = Field(default_factory=dict)  # symbol -> small gap start (background)
    from_db: int = 0  # candles read from MongoDB
    downloaded: int = 0  # candles downloaded from Angel One
    requests: int = 0  # symbols for which Angel One was asked
    holidays: list[str] = Field(default_factory=list)  # newly found holidays (ISO dates)


def _known_holidays(engine: TradingEngine) -> set[date]:
    try:
        values = engine.repos.system_state.get(HOLIDAYS_KEY, []) or []
        return {date.fromisoformat(v) for v in values}
    except (DatabaseUnavailable, ValueError, TypeError):
        return set()


def _stored_candles(engine: TradingEngine, symbol: str, now: datetime) -> pd.DataFrame:
    try:
        return engine.repos.candles.find_dataframe(symbol, now - timedelta(days=LOOKBACK_CALENDAR_DAYS), now)
    except DatabaseUnavailable:
        return pd.DataFrame()


def warm_up(
    engine: TradingEngine,
    fetcher: CandleFetcher,
    instruments: list[Instrument],
    now: datetime,
    reporter: EventReporter,
    trading_days: int = 3,
    progress: Callable[[str], None] | None = None,
    defer_under: timedelta | None = None,
) -> WarmupResult:
    """Load past candles for every symbol: MongoDB first, then only the missing
    part from Angel One. Failures are reported, not fatal (see WarmupRetrier).
    `defer_under`: today's gaps shorter than this are NOT downloaded now; they are
    listed in result.deferred for the background (gentle catch-up)."""
    result = WarmupResult()
    holidays = _known_holidays(engine)
    found: set[date] = set()
    for number, instrument in enumerate(instruments, start=1):
        try:
            stored = _stored_candles(engine, instrument.symbol, now)
            load = load_warmup(stored, fetcher, instrument, now, trading_days, holidays | found,
                               defer_under=defer_under)
            engine.load_history(instrument.symbol, load.frame)
            if load.deferred_from is not None:
                result.deferred[instrument.symbol] = load.deferred_from
            if not load.downloaded.empty:
                engine.repos.candles.upsert_dataframe(instrument.symbol, load.downloaded)
            result.loaded[instrument.symbol] = len(load.frame)
            result.from_db += load.from_db
            result.downloaded += len(load.downloaded)
            result.requests += int(load.requested)
            found |= load.holidays
        except LiveTradingDisabledError:
            raise
        except Exception as exc:
            result.failed[instrument.symbol] = short_error(exc)
        if progress is not None and (number % 10 == 0 or number == len(instruments)):
            progress(f"  warm-up {number}/{len(instruments)} symbols done")
    if found - holidays:
        result.holidays = sorted(d.isoformat() for d in found - holidays)
        engine.repos.system_state.set(HOLIDAYS_KEY, sorted(d.isoformat() for d in holidays | found))
    counts = sorted(result.loaded.values())
    reporter.info(f"Warm-up done: {len(result.loaded)} symbols loaded "
                  f"({counts[0] if counts else 0}-{counts[-1] if counts else 0} candles each; "
                  f"{result.from_db} from MongoDB, {result.downloaded} downloaded from Angel One "
                  f"in {result.requests} request(s))",
                  loaded=len(result.loaded), failed=sorted(result.failed),
                  from_db=result.from_db, downloaded=result.downloaded, requests=result.requests)
    if result.deferred:
        oldest = min(result.deferred.values())
        reporter.info(f"Gentle catch-up: {plural(len(result.deferred), 'symbol')} miss only today's "
                      f"last few candles (since {ist_clock(oldest)}); filled one symbol at a time in "
                      f"the background, no signals for a symbol until its gap is filled",
                      symbols=sorted(result.deferred))
    for symbol, error in result.failed.items():
        reporter.warning(f"warm-up failed for {symbol} ({error}); retrying in the background. "
                         f"No signals for it until its history is loaded", symbol=symbol)
    return result


def gap_load(fetcher: CandleFetcher, start: datetime, interval_minutes: int = 5
             ) -> Callable[[Instrument, datetime], pd.DataFrame]:
    """Load function for a background gap fill: closed candles from `start` until now."""
    start = ensure_utc(start)

    def load(instrument: Instrument, now: datetime) -> pd.DataFrame:
        now = ensure_utc(now)
        frame = fetcher.fetch(instrument, start, max(now, start + timedelta(minutes=1)))
        closed = frame["timestamp"] + timedelta(minutes=interval_minutes) <= pd.Timestamp(now)
        return frame[closed].reset_index(drop=True)

    return load


def _to_candles(symbol: str, frame: pd.DataFrame) -> list[Candle]:
    return [Candle(symbol=symbol, timestamp=row.timestamp.to_pydatetime(), open=row.open,
                   high=row.high, low=row.low, close=row.close, volume=int(row.volume))
            for row in frame.itertuples(index=False)]


class GapFiller:
    """Replace partial live candles and fill missing ones with history-API candles.

    With `background` (a WarmupRetrier) and `background_under` set, small gaps are
    NOT downloaded in the main loop (gentle catch-up, see the module text).
    `lock`: the engine lock shared with the tick thread; downloads happen without it."""

    def __init__(
        self,
        fetcher: CandleFetcher,
        instruments: dict[str, Instrument],
        reporter: EventReporter,
        interval_minutes: int = 5,
        background: Any = None,
        background_under: timedelta | None = None,
    ) -> None:
        self.fetcher = fetcher
        self.instruments = instruments
        self.reporter = reporter
        self.interval = timedelta(minutes=interval_minutes)
        self.background = background
        self.background_under = background_under

    def gap_start(self, engine: TradingEngine, candle: Candle) -> datetime | None:
        """First missing candle time before `candle`, or None if nothing is missing."""
        session_open = ist_datetime(ist_today(candle.timestamp), MARKET_OPEN)
        last = engine.last_history_time(candle.symbol)
        expected = session_open if last is None else max(last + self.interval, session_open)
        return expected if expected < candle.timestamp else None

    def _gentle(self, candle: Candle, gap: datetime | None) -> bool:
        if self.background is None or self.background_under is None:
            return False
        start = gap or candle.timestamp
        return candle.timestamp + self.interval - start < self.background_under

    def fill(self, engine: TradingEngine, closed: list[AggregatedCandle],
             lock: Any = None) -> tuple[list[Candle], set[str]]:
        """Returns (candles to give the engine, symbols that must take no signal now:
        still partial, or their gap is being filled in the background)."""
        guard = lock if lock is not None else nullcontext()
        with guard:
            work = [(agg, self.gap_start(engine, agg.candle)) for agg in closed]
            waiting = self.background.waiting_symbols() if self.background is not None else set()
        needed = [(agg, gap) for agg, gap in work if agg.partial or gap is not None]
        gentle = [(agg, gap) for agg, gap in needed if self._gentle(agg.candle, gap)]
        bulk = [(agg, gap) for agg, gap in needed if not self._gentle(agg.candle, gap)]
        no_signal: set[str] = set(waiting)
        for agg, gap in gentle:
            no_signal.add(agg.candle.symbol)
            instrument = self.instruments.get(agg.candle.symbol)
            if instrument is not None:
                self.background.add(instrument, gap_load(self.fetcher, gap or agg.candle.timestamp))
        if gentle:
            logger.info("Gentle catch-up: %d partial/missing candle(s) filled in the background, "
                        "one symbol at a time", len(gentle))
        if bulk:
            self.reporter.info(f"{' ' * 8}Catching up {len(bulk)} partial/missing candle(s) "
                               f"from Angel One history...", symbols=[a.candle.symbol for a, _ in bulk])
        downloads = {id(agg): self._download(agg, gap) for agg, gap in bulk}  # no lock held
        result: list[Candle] = []
        with guard:
            for agg, _ in work:
                fixed = self._apply(engine, agg, downloads.get(id(agg)))
                if fixed is not None:
                    result.append(fixed)
                else:
                    result.append(agg.candle)
                    if agg.partial:
                        no_signal.add(agg.candle.symbol)
        return result, no_signal

    def _download(self, agg: AggregatedCandle, gap: datetime | None) -> pd.DataFrame | None:
        candle = agg.candle
        instrument = self.instruments.get(candle.symbol)
        if instrument is None:
            return None
        start = gap or candle.timestamp
        try:
            return self.fetcher.fetch(instrument, start, candle.timestamp + timedelta(minutes=1))
        except LiveTradingDisabledError:
            raise
        except Exception as exc:
            logger.warning("Catch-up fetch failed for %s: %s", candle.symbol, exc)
            return None

    @staticmethod
    def _apply(engine: TradingEngine, agg: AggregatedCandle, frame: pd.DataFrame | None) -> Candle | None:
        if frame is None:
            return None
        candle = agg.candle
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
            with calling_as("restart_open_prices"):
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
