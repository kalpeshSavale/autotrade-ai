"""Candle aggregator: paise -> rupees, cumulative volume -> per-candle volume,
closing on time without a new tick, partial candles, late and out-of-session ticks."""

from datetime import timedelta

import pytest

from autotrade.data.candle_aggregator import CandleAggregator, QuoteTick, parse_quote
from tests.live_fakes import TOKENS, ist, quote


def tick(symbol: str, price: float, volume: int, at) -> QuoteTick:
    return QuoteTick(symbol=symbol, price=price, cumulative_volume=volume, timestamp=at)


# ---------- parse_quote ----------

def test_parse_quote_converts_paise_and_milliseconds() -> None:
    t = parse_quote(quote("3045", 812.35, 123456, ist(9, 16, 7)), TOKENS)
    assert t is not None
    assert t.symbol == "SBIN" and t.price == 812.35  # 81235 paise -> Rs 812.35
    assert t.cumulative_volume == 123456
    assert t.timestamp == ist(9, 16, 7)


def test_parse_quote_also_accepts_seconds() -> None:
    message = {**quote("3045", 100, 1, ist(9, 16, 7)), "exchange_timestamp": int(ist(9, 16, 7).timestamp())}
    assert parse_quote(message, TOKENS).timestamp == ist(9, 16, 7)


@pytest.mark.parametrize("message", [
    quote("9999", 100, 1, ist(10, 0)),  # unknown token
    quote("3045", 100, 1, ist(10, 0), mode=1),  # LTP-only packet has no volume
    {**quote("3045", 100, 1, ist(10, 0)), "last_traded_price": 0},
    {**quote("3045", 100, 1, ist(10, 0)), "exchange_timestamp": None},
    "pong",
    None,
])
def test_parse_quote_rejects_unusable_messages(message) -> None:
    assert parse_quote(message, TOKENS) is None


# ---------- building candles ----------

def test_ohlc_and_volume_from_cumulative_day_volume() -> None:
    agg = CandleAggregator(started_at=ist(9, 0))
    agg.add_tick(tick("SBIN", 100.0, 5_000, ist(9, 15, 0)))
    agg.add_tick(tick("SBIN", 101.5, 6_000, ist(9, 16, 0)))
    agg.add_tick(tick("SBIN", 99.5, 7_500, ist(9, 18, 0)))
    agg.add_tick(tick("SBIN", 100.5, 8_000, ist(9, 19, 59)))
    agg.add_tick(tick("SBIN", 100.7, 9_100, ist(9, 20, 1)))  # next candle
    agg.add_tick(tick("SBIN", 100.9, 9_600, ist(9, 24, 0)))

    first, = agg.close_due(ist(9, 20, 3))
    c = first.candle
    assert (c.timestamp, c.open, c.high, c.low, c.close) == (ist(9, 15), 100.0, 101.5, 99.5, 100.5)
    # Started before the open, so the day's volume counts from 0 (includes pre-open volume).
    assert c.volume == 8_000 and not first.partial and first.ticks == 4

    second, = agg.close_due(ist(9, 25, 3))
    assert second.candle.volume == 9_600 - 8_000  # difference in cumulative volume
    assert second.candle.open == 100.7


def test_candle_closes_on_time_even_without_a_new_tick() -> None:
    agg = CandleAggregator(started_at=ist(9, 0), close_grace_seconds=3)
    agg.add_tick(tick("SBIN", 100.0, 1_000, ist(10, 1)))
    assert agg.close_due(ist(10, 5, 2)) == []  # still inside the grace period
    closed = agg.close_due(ist(10, 5, 3))
    assert [c.candle.timestamp for c in closed] == [ist(10, 0)]
    assert agg.close_due(ist(10, 20)) == []  # nothing more to close


def test_batch_holds_all_symbols_together_sorted() -> None:
    agg = CandleAggregator(started_at=ist(9, 0))
    agg.add_tick(tick("TCS", 300, 10, ist(10, 0, 5)))
    agg.add_tick(tick("SBIN", 100, 10, ist(10, 0, 9)))
    agg.add_tick(tick("SBIN", 100, 20, ist(10, 5, 0)))  # SBIN's new candle starts early...
    assert agg.close_due(ist(10, 5, 1)) == []  # ...but the 10:00 batch waits for the grace period
    batch = agg.close_due(ist(10, 5, 3))
    assert [(c.candle.symbol, c.candle.timestamp) for c in batch] == [("SBIN", ist(10, 0)), ("TCS", ist(10, 0))]


def test_late_tick_is_ignored_and_its_volume_rolls_forward() -> None:
    agg = CandleAggregator(started_at=ist(9, 0))
    agg.add_tick(tick("SBIN", 100, 1_000, ist(10, 4)))
    agg.close_due(ist(10, 5, 3))
    agg.add_tick(tick("SBIN", 150, 1_400, ist(10, 4, 59)))  # arrives after its candle closed
    assert agg.ticks_ignored == 1
    agg.add_tick(tick("SBIN", 101, 2_000, ist(10, 6)))
    nxt, = agg.close_due(ist(10, 10, 3))
    assert nxt.candle.high == 101  # the late price did not leak into this candle
    assert nxt.candle.volume == 1_000  # but its volume is counted here (2000 - 1000)


def test_pre_open_and_after_close_ticks_are_ignored() -> None:
    agg = CandleAggregator(started_at=ist(8, 55))
    agg.add_tick(tick("SBIN", 99, 50_000, ist(9, 7)))  # pre-open auction
    agg.add_tick(tick("SBIN", 100, 50_000, ist(15, 30)))  # after close
    assert agg.ticks_ignored == 2 and agg.ticks_used == 0
    assert agg.close_due(ist(16, 0)) == []


def test_mid_day_start_marks_first_candle_partial() -> None:
    agg = CandleAggregator(started_at=ist(11, 2, 30))
    agg.add_tick(tick("SBIN", 100, 900_000, ist(11, 2, 31)))  # whole day's volume so far
    agg.add_tick(tick("SBIN", 101, 901_000, ist(11, 4)))
    agg.add_tick(tick("SBIN", 102, 903_000, ist(11, 6)))
    first, = agg.close_due(ist(11, 5, 3))
    assert first.partial
    assert first.candle.volume == 1_000  # only volume seen since we joined, not 901,000
    second, = agg.close_due(ist(11, 10, 3))
    assert not second.partial and second.candle.volume == 2_000


def test_buckets_line_up_with_0915_ist() -> None:
    agg = CandleAggregator(started_at=ist(9, 0))
    assert agg.bucket_start(ist(9, 15)) == ist(9, 15)
    assert agg.bucket_start(ist(9, 19, 59)) == ist(9, 15)
    assert agg.bucket_start(ist(9, 20)) == ist(9, 20)
    assert agg.bucket_start(ist(15, 29, 59)) == ist(15, 25)


def test_volume_counter_reset_does_not_give_negative_volume() -> None:
    agg = CandleAggregator(started_at=ist(9, 0))
    agg.add_tick(tick("SBIN", 100, 5_000, ist(10, 0)))
    agg.close_due(ist(10, 5, 3))
    agg.add_tick(tick("SBIN", 100, 100, ist(10, 6)))  # counter went backwards (bad data)
    c, = agg.close_due(ist(10, 10, 3))
    assert c.candle.volume >= 0


def test_one_interval_later_everything_is_closed() -> None:
    agg = CandleAggregator(started_at=ist(9, 0))
    for minute in range(15, 30):
        agg.add_tick(tick("SBIN", 100 + minute / 100, 100 * minute, ist(9, minute)))
    closed = agg.close_due(ist(9, 30) + timedelta(seconds=3))
    assert [c.candle.timestamp for c in closed] == [ist(9, 15), ist(9, 20), ist(9, 25)]
