"""Read-only historical candle download via ReadOnlyGateway.

* Rate limited per second AND per minute (default: 2/second, 90/minute).
* Retries failed requests (network errors, broker errors) with increasing
  waits (1s, 2s, 4s, ...).
* When Angel One says "exceeding access rate" / "AB1021 Too many requests",
  there is NO retry: the rate-limit circuit breaker (rate_limit_breaker.py)
  pauses ALL history requests for 3 minutes and then resumes slowly. Requests
  during the pause fail at once (RateLimitPaused) without contacting Angel One.
* Long date ranges are split into chunks Angel One accepts.
* Returns a pandas DataFrame with timestamps in UTC.
* Futures volume comes in LOTS from this API; it is converted to QUANTITY, the unit of the
  live ticks (see futures_volume.py).
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta
from typing import Any, Callable

import pandas as pd

from autotrade.broker.instruments import Instrument
from autotrade.broker.rate_limit_breaker import RateLimitBreaker, RateLimitPaused
from autotrade.broker.rate_limit_breaker import is_rate_limit_error as is_rate_limit_error  # re-export
from autotrade.broker.rate_limiter import MultiWindowRateLimiter, RateLimiter
from autotrade.broker.readonly_gateway import ReadOnlyGateway
from autotrade.data.futures_volume import quantity_from_history
from autotrade.errors import LiveTradingDisabledError
from autotrade.timeutils import IST, ensure_utc

logger = logging.getLogger(__name__)

CANDLE_COLUMNS = ["timestamp", "open", "high", "low", "close", "volume"]
# Max calendar days Angel One returns per request, per interval.
MAX_DAYS_PER_REQUEST = {
    "ONE_MINUTE": 30,
    "THREE_MINUTE": 60,
    "FIVE_MINUTE": 100,
    "TEN_MINUTE": 100,
    "FIFTEEN_MINUTE": 200,
    "THIRTY_MINUTE": 200,
    "ONE_HOUR": 400,
    "ONE_DAY": 2000,
}
ANGEL_TIME_FORMAT = "%Y-%m-%d %H:%M"  # Angel expects IST in this format


DEFAULT_PER_SECOND = 2
DEFAULT_PER_MINUTE = 90


class CandleFetchError(RuntimeError):
    """Raised when candles could not be fetched after all retries."""


def history_rate_limiter(per_second: int = DEFAULT_PER_SECOND,
                         per_minute: int = DEFAULT_PER_MINUTE) -> MultiWindowRateLimiter:
    """One limiter for ALL historical-candle requests (warm-up, catch-up, retries)."""
    return MultiWindowRateLimiter([(per_second, 1.0), (per_minute, 60.0)])


def empty_candle_frame() -> pd.DataFrame:
    frame = pd.DataFrame(columns=CANDLE_COLUMNS)
    frame["timestamp"] = pd.to_datetime(frame["timestamp"], utc=True)
    return frame.astype({c: "float64" for c in CANDLE_COLUMNS[1:5]} | {"volume": "int64"})


def candles_to_dataframe(rows: list[list[Any]] | None) -> pd.DataFrame:
    """Convert Angel rows [[ts, o, h, l, c, v], ...] to a sorted UTC DataFrame."""
    if not rows:
        return empty_candle_frame()
    frame = pd.DataFrame([r[:6] for r in rows], columns=CANDLE_COLUMNS)
    # Angel timestamps look like "2024-01-01T09:15:00+05:30" → convert to UTC.
    frame["timestamp"] = pd.to_datetime(frame["timestamp"], utc=True)
    frame[CANDLE_COLUMNS[1:5]] = frame[CANDLE_COLUMNS[1:5]].astype("float64")
    frame["volume"] = frame["volume"].astype("int64")
    frame = frame.drop_duplicates(subset="timestamp", keep="last")
    return frame.sort_values("timestamp").reset_index(drop=True)


def split_range(start: datetime, end: datetime, max_days: int) -> list[tuple[datetime, datetime]]:
    """Split [start, end] into consecutive chunks of at most `max_days`."""
    chunks, cursor, step = [], start, timedelta(days=max_days)
    while cursor < end:
        chunk_end = min(cursor + step, end)
        chunks.append((cursor, chunk_end))
        cursor = chunk_end
    return chunks


class CandleFetcher:
    def __init__(
        self,
        gateway: ReadOnlyGateway,
        rate_limiter: RateLimiter | MultiWindowRateLimiter | None = None,
        max_retries: int = 3,
        backoff_seconds: float = 1.0,
        sleep: Callable[[float], None] = time.sleep,
        breaker: RateLimitBreaker | None = None,
    ) -> None:
        self._gateway = gateway
        self._limiter = rate_limiter or history_rate_limiter()
        # ONE breaker for every history request of this fetcher (warm-up, catch-up, retries).
        self.breaker = breaker or RateLimitBreaker(sleep=sleep)
        self._max_retries = max_retries
        self._backoff = backoff_seconds
        self._sleep = sleep

    def _request_once(self, params: dict[str, str]) -> list[list[Any]]:
        self.breaker.before_request()  # raises RateLimitPaused during a pause
        self._limiter.acquire()
        response = self._gateway.get_candle_data(dict(params))
        if not isinstance(response, dict):
            raise CandleFetchError(f"Unexpected response type: {type(response).__name__}")
        if response.get("status") is not True:
            raise CandleFetchError(
                f"Broker error {response.get('errorcode', '')}: {response.get('message', '')}".strip()
            )
        return response.get("data") or []

    def _request_with_retries(self, params: dict[str, str]) -> list[list[Any]]:
        attempts = self._max_retries + 1
        for attempt in range(1, attempts + 1):
            try:
                return self._request_once(params)
            except LiveTradingDisabledError:
                raise  # safety errors are never retried
            except RateLimitPaused as exc:  # a pause is running: do not knock at all
                raise CandleFetchError(f"Angel One rate limit: {exc}") from exc
            except Exception as exc:  # network errors, broker errors, rate limit
                if is_rate_limit_error(exc):  # never retried: pause everything instead
                    self.breaker.trip(str(exc))
                    raise CandleFetchError(
                        f"Angel One rate limit ({exc}); history requests paused for "
                        f"{int(self.breaker.seconds_left())}s") from exc
                if attempt == attempts:
                    raise CandleFetchError(
                        f"Candle fetch failed after {attempts} attempts: {exc}"
                    ) from exc
                wait = self._backoff * (2 ** (attempt - 1))
                logger.warning("Candle fetch attempt %d failed (%s); retrying in %.1fs",
                               attempt, exc, wait)
                self._sleep(wait)
        raise AssertionError("unreachable")

    def fetch(
        self,
        instrument: Instrument,
        start: datetime,
        end: datetime,
        interval: str = "FIVE_MINUTE",
    ) -> pd.DataFrame:
        """Fetch candles for [start, end]. `start`/`end` must be timezone-aware."""
        if interval not in MAX_DAYS_PER_REQUEST:
            raise ValueError(f"Unknown interval {interval!r}")
        start_utc, end_utc = ensure_utc(start), ensure_utc(end)
        if start_utc >= end_utc:
            raise ValueError("start must be before end")

        rows: list[list[Any]] = []
        for chunk_start, chunk_end in split_range(start_utc, end_utc, MAX_DAYS_PER_REQUEST[interval]):
            params = {
                "exchange": instrument.exchange,
                "symboltoken": instrument.token,
                "interval": interval,
                "fromdate": chunk_start.astimezone(IST).strftime(ANGEL_TIME_FORMAT),
                "todate": chunk_end.astimezone(IST).strftime(ANGEL_TIME_FORMAT),
            }
            rows.extend(self._request_with_retries(params))

        frame = quantity_from_history(candles_to_dataframe(rows), instrument.exchange, instrument.lot_size)
        in_range = (frame["timestamp"] >= start_utc) & (frame["timestamp"] <= end_utc)
        return frame[in_range].reset_index(drop=True)
