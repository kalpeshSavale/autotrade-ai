"""Candle fetching through the real ReadOnlyGateway with a mocked SmartAPI client."""

from datetime import datetime, timedelta
from unittest.mock import MagicMock

import pandas as pd
import pytest

from autotrade.broker.instruments import Instrument
from autotrade.broker.rate_limiter import RateLimiter
from autotrade.broker.readonly_gateway import ReadOnlyGateway
from autotrade.data import candles as cd
from autotrade.errors import LiveTradingDisabledError
from autotrade.timeutils import IST, UTC

RELIANCE = Instrument(symbol="RELIANCE", trading_symbol="RELIANCE-EQ", token="2885")
ROWS = [
    ["2024-01-02T09:20:00+05:30", 2590.0, 2595.5, 2588.0, 2594.0, 1500],
    ["2024-01-02T09:15:00+05:30", 2580.0, 2591.0, 2579.0, 2590.0, 3000],
    ["2024-01-02T09:20:00+05:30", 2590.0, 2596.0, 2588.0, 2595.0, 1600],  # duplicate
]
OK = {"status": True, "message": "SUCCESS", "errorcode": "", "data": ROWS}
START = datetime(2024, 1, 2, 9, 15, tzinfo=IST)
END = datetime(2024, 1, 2, 15, 30, tzinfo=IST)


class NoWaitLimiter(RateLimiter):
    def __init__(self) -> None:
        super().__init__(3, 1.0)
        self.calls = 0

    def acquire(self) -> None:
        self.calls += 1


def make_fetcher(responses, max_retries: int = 3):
    client = MagicMock()
    client.getCandleData.side_effect = responses
    sleeps: list[float] = []
    limiter = NoWaitLimiter()
    fetcher = cd.CandleFetcher(ReadOnlyGateway(client=client), limiter,
                               max_retries=max_retries, backoff_seconds=1.0, sleep=sleeps.append)
    return fetcher, client, sleeps, limiter


def test_dataframe_conversion_is_utc_sorted_deduplicated() -> None:
    frame = cd.candles_to_dataframe(ROWS)
    assert list(frame.columns) == cd.CANDLE_COLUMNS
    assert str(frame["timestamp"].dt.tz) == "UTC"
    assert frame["timestamp"].tolist() == [
        pd.Timestamp("2024-01-02 03:45", tz="UTC"), pd.Timestamp("2024-01-02 03:50", tz="UTC")]
    assert frame.loc[1, "close"] == 2595.0  # last duplicate wins
    assert frame["volume"].dtype == "int64"


def test_empty_rows_give_empty_frame() -> None:
    frame = cd.candles_to_dataframe([])
    assert frame.empty and list(frame.columns) == cd.CANDLE_COLUMNS


def test_fetch_sends_correct_params_in_ist() -> None:
    fetcher, client, _, limiter = make_fetcher([OK])
    frame = fetcher.fetch(RELIANCE, START, END)
    assert len(frame) == 2
    client.getCandleData.assert_called_once_with({
        "exchange": "NSE", "symboltoken": "2885", "interval": "FIVE_MINUTE",
        "fromdate": "2024-01-02 09:15", "todate": "2024-01-02 15:30"})
    assert limiter.calls == 1


def test_retries_network_errors_with_backoff() -> None:
    fetcher, client, sleeps, limiter = make_fetcher([ConnectionError("reset"), ConnectionError("reset"), OK])
    frame = fetcher.fetch(RELIANCE, START, END)
    assert len(frame) == 2
    assert client.getCandleData.call_count == 3
    assert sleeps == [1.0, 2.0]
    assert limiter.calls == 3  # every attempt is rate limited


def test_rate_limit_answer_is_not_retried_and_pauses_all_history_requests() -> None:
    """10 Dec 2026: "exceeding access rate" was retried 4 times per symbol, which kept
    the block going. Now the first such answer trips the breaker: no retry, and the
    next request fails at once WITHOUT contacting Angel One."""
    rate_limited = {"status": False, "message": "Access denied because of exceeding access rate",
                    "errorcode": "AB1004", "data": None}
    fetcher, client, sleeps, _ = make_fetcher([rate_limited, OK, OK])
    with pytest.raises(cd.CandleFetchError, match="rate limit"):
        fetcher.fetch(RELIANCE, START, END)
    assert client.getCandleData.call_count == 1 and sleeps == []
    assert fetcher.breaker.is_open()
    with pytest.raises(cd.CandleFetchError, match="paused"):
        fetcher.fetch(RELIANCE, START, END)
    assert client.getCandleData.call_count == 1  # refused locally


def test_gives_up_after_max_retries() -> None:
    fetcher, client, sleeps, _ = make_fetcher([ConnectionError("down")] * 10, max_retries=2)
    with pytest.raises(cd.CandleFetchError, match="3 attempts"):
        fetcher.fetch(RELIANCE, START, END)
    assert client.getCandleData.call_count == 3
    assert sleeps == [1.0, 2.0]


def test_safety_errors_are_not_retried() -> None:
    fetcher, client, sleeps, _ = make_fetcher([LiveTradingDisabledError("no")])
    with pytest.raises(LiveTradingDisabledError):
        fetcher.fetch(RELIANCE, START, END)
    assert client.getCandleData.call_count == 1 and sleeps == []


def test_no_data_returns_empty_frame() -> None:
    fetcher, *_ = make_fetcher([{"status": True, "message": "SUCCESS", "data": None}])
    assert fetcher.fetch(RELIANCE, START, END).empty


def test_long_range_is_split_into_chunks() -> None:
    start = datetime(2024, 1, 1, tzinfo=UTC)
    end = start + timedelta(days=250)
    fetcher, client, *_ = make_fetcher([{"status": True, "data": []}] * 3)
    fetcher.fetch(RELIANCE, start, end)
    assert client.getCandleData.call_count == 3  # 100 + 100 + 50 days


def test_rows_outside_range_are_dropped() -> None:
    fetcher, *_ = make_fetcher([OK])
    late_start = datetime(2024, 1, 2, 9, 18, tzinfo=IST)
    frame = fetcher.fetch(RELIANCE, late_start, END)
    assert len(frame) == 1


@pytest.mark.parametrize("start,end,interval", [
    (datetime(2024, 1, 2, 9, 15), END, "FIVE_MINUTE"),  # naive datetime
    (END, START, "FIVE_MINUTE"),  # reversed
    (START, END, "SEVEN_MINUTE"),  # unknown interval
])
def test_invalid_inputs_rejected(start, end, interval) -> None:
    fetcher, client, *_ = make_fetcher([OK])
    with pytest.raises(ValueError):
        fetcher.fetch(RELIANCE, start, end, interval)
    client.getCandleData.assert_not_called()


def test_split_range() -> None:
    s = datetime(2024, 1, 1, tzinfo=UTC)
    chunks = cd.split_range(s, s + timedelta(days=5), 2)
    assert [(a.day, b.day) for a, b in chunks] == [(1, 3), (3, 5), (5, 6)]
