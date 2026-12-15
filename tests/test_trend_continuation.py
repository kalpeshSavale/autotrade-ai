"""options_c4 entry rules, one by one, and proof that they never look ahead."""

from datetime import timedelta

import numpy as np
import pandas as pd
import pytest

from autotrade.strategy.near_miss import RSI, VOLUME, VWAP, check_conditions
from autotrade.strategy.trend_continuation import (C4_FLAG_NAMES, PULLBACK, RESUME, TREND, TrendContinuationConfig,
                                                   TrendContinuationStrategy, continuation_flags, cooldown_until,
                                                   leg_already_used, leg_starts, row_flags)
from tests.live_fakes import DAY, ist
from tests.options_fakes import options_settings

CFG = TrendContinuationConfig(warmup_bars=0)
N = 40


def candles_with_indicators(side: str = "LONG") -> pd.DataFrame:
    """40 candles; only the LAST one is a signal, and every rule is met with an exact known value.
    LONG: EMA 9 = 100, EMA 21 = 99, VWAP 98. The 3rd last candle touched EMA 9, the last one
    closes above the previous high. SHORT: the mirror image around 100."""
    frame = pd.DataFrame({"timestamp": [ist(9, 30) + timedelta(minutes=5 * i) for i in range(N)],
                          "open": 101.0, "high": 101.5, "low": 101.0, "close": 101.2, "volume": 1000,
                          "ema_fast": 100.0, "ema_slow": 99.0, "vwap": 98.0, "rsi": 60.0, "volume_avg": 1000.0})
    last = N - 1
    frame.loc[last - 2, ["low", "high"]] = [99.9, 101.5]  # the pullback
    frame.loc[last, ["close", "high", "volume"]] = [101.6, 101.7, 1200]
    if side == "SHORT":
        mirrored = 200.0 - frame[["open", "high", "low", "close", "ema_fast", "ema_slow", "vwap"]]
        frame[["open", "close", "ema_fast", "ema_slow", "vwap"]] = mirrored[["open", "close", "ema_fast", "ema_slow",
                                                                             "vwap"]]
        frame["high"], frame["low"] = mirrored["low"], mirrored["high"]
        frame["rsi"] = 40.0
    return frame


def last_flags(frame: pd.DataFrame, cfg: TrendContinuationConfig = CFG) -> dict[str, bool]:
    return row_flags(continuation_flags(frame, cfg).iloc[-1])


def failed(frame: pd.DataFrame, side: str) -> list[str]:
    [check] = [c for c in check_conditions(last_flags(frame), True, C4_FLAG_NAMES) if c.side == side]
    return check.failed


@pytest.mark.parametrize("side, name", [("LONG", "all_long"), ("SHORT", "all_short")])
def test_all_rules_met_is_a_signal_without_a_fresh_cross(side, name) -> None:
    frame = candles_with_indicators(side)
    flags = continuation_flags(frame, CFG)
    assert failed(frame, side) == []
    assert flags[name].tolist() == [False] * (N - 1) + [True]
    assert not flags["cross"].any() and not flags["short_cross"].any()
    assert not flags["all_short" if side == "LONG" else "all_long"].any()


def test_trend_must_be_aligned_on_two_closed_candles() -> None:
    frame = candles_with_indicators()
    frame.loc[N - 3, "ema_slow"] = 101.0  # crossed 2 candles ago: aligned on the last two
    assert failed(frame, "LONG") == []
    frame.loc[N - 2, "ema_slow"] = 101.0  # crossed on the signal candle itself: only 1 candle
    assert failed(frame, "LONG") == [TREND]
    assert last_flags(frame)["cross"]
    assert last_flags(frame, CFG.model_copy(update={"trend_candles": 1}))["all_long"]


def test_close_must_be_on_the_trend_side_of_vwap() -> None:
    for side, vwap in (("LONG", 101.6), ("SHORT", 98.4)):  # exactly ON the VWAP is not enough
        frame = candles_with_indicators(side)
        frame.loc[N - 1, "vwap"] = vwap
        assert failed(frame, side) == [VWAP]


@pytest.mark.parametrize("candles_ago, ok", [(0, True), (1, True), (2, True), (3, False)])
def test_pullback_within_the_last_three_candles(candles_ago, ok) -> None:
    frame = candles_with_indicators()
    frame.loc[N - 3, "low"] = 101.0  # no touch there ...
    frame.loc[N - 1 - candles_ago, "low"] = 99.9  # ... but here
    assert failed(frame, "LONG") == ([] if ok else [PULLBACK])


@pytest.mark.parametrize("low, ok", [(100.05, True), (100.06, False)])
def test_pullback_within_0_05_percent_counts_as_a_touch(low, ok) -> None:
    frame = candles_with_indicators()
    frame.loc[N - 3, "low"] = low  # EMA 9 = 100 -> 0.05% = 0.05
    assert failed(frame, "LONG") == ([] if ok else [PULLBACK])
    short = candles_with_indicators("SHORT")
    short.loc[N - 3, "high"] = 200.0 - low
    assert failed(short, "SHORT") == ([] if ok else [PULLBACK])


def test_a_candle_entirely_beyond_ema9_is_not_a_touch() -> None:
    frame = candles_with_indicators()
    frame.loc[N - 3, ["low", "high"]] = [98.0, 99.0]  # whole candle below EMA 9
    assert failed(frame, "LONG") == [PULLBACK]


def test_each_candle_is_compared_with_its_own_ema() -> None:
    frame = candles_with_indicators()
    frame.loc[N - 3, "ema_fast"] = 99.5  # that candle's low 99.9 did not reach ITS EMA 9
    assert failed(frame, "LONG") == [PULLBACK]


def test_close_must_be_beyond_the_previous_high_or_low() -> None:
    frame = candles_with_indicators()
    frame.loc[N - 1, "close"] = 101.5  # = the previous high: not beyond it
    assert failed(frame, "LONG") == [RESUME]
    short = candles_with_indicators("SHORT")
    short.loc[N - 1, "close"] = 98.5
    assert failed(short, "SHORT") == [RESUME]


@pytest.mark.parametrize("side, rsi, ok", [("LONG", 55, True), ("LONG", 72, True), ("LONG", 54.9, False),
                                           ("LONG", 72.1, False), ("SHORT", 28, True), ("SHORT", 45, True),
                                           ("SHORT", 27.9, False), ("SHORT", 45.1, False)])
def test_rsi_band_includes_both_ends(side, rsi, ok) -> None:
    frame = candles_with_indicators(side)
    frame.loc[N - 1, "rsi"] = rsi
    assert failed(frame, side) == ([] if ok else [RSI])


def test_volume_at_least_1_2_times_the_average() -> None:
    frame = candles_with_indicators()
    assert failed(frame, "LONG") == []  # exactly 1.2x is enough
    frame.loc[N - 1, "volume"] = 1199
    assert failed(frame, "LONG") == [VOLUME]


def test_no_signal_while_warming_up() -> None:
    assert not last_flags(candles_with_indicators(), TrendContinuationConfig(warmup_bars=50))["all_long"]


# ---------------------------------------------------------------- real indicators, no look-ahead

def random_candles(seed: int, count: int = 300) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    close = 24000 + np.cumsum(rng.normal(0, 12, count) + 6 * np.sin(np.arange(count) / 25))
    open_ = np.r_[24000, close[:-1]]
    spread = rng.uniform(1, 10, (2, count))
    days = [ist(9, 15, day=DAY + timedelta(days=d)) for d in range(count // 75 + 1)]
    return pd.DataFrame({"timestamp": pd.to_datetime([days[i // 75] + timedelta(minutes=5 * (i % 75))
                                                      for i in range(count)], utc=True),
                         "open": open_, "high": np.maximum(open_, close) + spread[0],
                         "low": np.minimum(open_, close) - spread[1], "close": close,
                         "volume": rng.integers(500, 3000, count)})


def test_no_look_ahead_every_signal_is_the_same_without_the_later_candles() -> None:
    strategy = TrendContinuationStrategy()
    frame = random_candles(3)
    whole = strategy.generate_signals("F", frame)
    live = []
    for end in range(1, len(frame) + 1):
        signal, _ = strategy.evaluate_latest("F", frame.iloc[:end])
        if signal:
            live.append((signal.timestamp, signal.side, signal.price, signal.reason))
    assert len(live) >= 3 and {side for _, side, *_ in live} == {"LONG", "SHORT"}
    assert live == [(s.timestamp, s.side, s.price, s.reason) for s in whole]


def test_a_candle_that_is_still_open_is_never_used() -> None:
    strategy, frame = TrendContinuationStrategy(), random_candles(3)
    signal = strategy.generate_signals("F", frame)[0]
    upto = frame[frame["timestamp"] <= pd.Timestamp(signal.timestamp)]
    closes = signal.timestamp + timedelta(minutes=5)
    assert strategy.evaluate_latest("F", upto, now=closes)[0] is not None
    early, _ = strategy.evaluate_latest("F", upto, now=closes - timedelta(seconds=1))
    assert early is None or early.timestamp < signal.timestamp


def test_settings_reach_the_rules() -> None:
    cfg = TrendContinuationConfig.from_settings(options_settings())
    assert (cfg.trend_candles, cfg.pullback_candles, cfg.pullback_pct, cfg.volume_multiplier) == (2, 3, 0.05, 1.2)
    assert (cfg.rsi_long_min, cfg.rsi_long_max, cfg.rsi_short_min, cfg.rsi_short_max) == (55, 72, 28, 45)
    other = TrendContinuationConfig.from_settings(options_settings(options_c4_volume_multiplier=2,
                                                                   options_c4_trend_candles=4))
    assert (other.volume_multiplier, other.trend_candles) == (2, 4)


# ---------------------------------------------------------------- limits between trades

def test_cooldown_is_three_full_candles_after_the_exit_candle() -> None:
    assert cooldown_until(ist(10, 2), 3) == ist(10, 20)  # exit inside 10:00-10:05; wait for 10:05 .. 10:20
    assert cooldown_until(ist(10, 5), 3) == ist(10, 25)  # exit at 10:05:00 belongs to the 10:05 candle
    assert cooldown_until(None, 3) is None and cooldown_until(ist(10, 2), 0) is None


def test_trend_leg_starts_when_the_cross_candle_closes() -> None:
    times = pd.Series([ist(10, 0) + timedelta(minutes=5 * i) for i in range(5)])
    starts = leg_starts(pd.Series([2.0, 2, 1, 1, 3]), pd.Series([1.0, 1, 2, 2, 2]), times)
    assert starts[2] == starts[3] == ist(10, 15) and starts[4] == ist(10, 25)
    assert not leg_already_used(ist(10, 12), starts[3])  # the last entry was in the previous leg
    assert leg_already_used(ist(10, 16), starts[3])  # in this leg
    assert leg_already_used(ist(10, 12), starts[1])  # no cross in the history: same leg
    assert not leg_already_used(None, starts[1])
