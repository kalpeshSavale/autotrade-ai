"""Indicators checked against hand-calculated values and simple loop versions."""

import math

import numpy as np
import pandas as pd
import pytest

from autotrade.indicators import technicals as ta


def candles_from(closes, volumes=None, start="2024-01-02 03:45", freq="5min") -> pd.DataFrame:
    closes = np.asarray(closes, dtype="float64")
    return pd.DataFrame({
        "timestamp": pd.date_range(start, periods=len(closes), freq=freq, tz="UTC"),
        "open": closes, "high": closes + 1, "low": closes - 1, "close": closes,
        "volume": volumes if volumes is not None else [1000] * len(closes),
    })


def random_walk(n: int = 300, seed: int = 7) -> np.ndarray:
    rng = np.random.default_rng(seed)
    return 1000 + np.cumsum(rng.normal(0, 2, n))


# ---------- reference versions written as plain loops (for comparison) ----------

def ema_loop(values, period):
    out = [math.nan] * len(values)
    k = 2 / (period + 1)
    out[period - 1] = sum(values[:period]) / period
    for i in range(period, len(values)):
        out[i] = values[i] * k + out[i - 1] * (1 - k)
    return out


def rsi_loop(closes, period):
    out = [math.nan] * len(closes)
    changes = [closes[i] - closes[i - 1] for i in range(1, len(closes))]
    gains = [max(c, 0) for c in changes]
    losses = [max(-c, 0) for c in changes]
    avg_g = sum(gains[:period]) / period
    avg_l = sum(losses[:period]) / period
    for i in range(period, len(closes)):
        if i > period:
            avg_g = (avg_g * (period - 1) + gains[i - 1]) / period
            avg_l = (avg_l * (period - 1) + losses[i - 1]) / period
        out[i] = 100 - 100 / (1 + avg_g / avg_l)
    return out


# ---------- EMA ----------

def test_ema_hand_calculated() -> None:
    # period 3 → k = 0.5; seed = mean(10, 11, 12) = 11
    # row3: 0.5*11 + 0.5*11 = 11 ; row4: 0.5*13 + 0.5*11 = 12 ; row5: 0.5*14 + 0.5*12 = 13
    result = ta.ema(pd.Series([10, 11, 12, 11, 13, 14.0]), 3)
    assert result.iloc[:2].isna().all()
    assert result.iloc[2:].tolist() == pytest.approx([11, 11, 12, 13])


@pytest.mark.parametrize("period", [9, 21])
def test_ema_matches_loop(period: int) -> None:
    closes = random_walk()
    result = ta.ema(pd.Series(closes), period)
    expected = ema_loop(list(closes), period)
    assert result.isna().sum() == period - 1
    np.testing.assert_allclose(result.iloc[period - 1:], expected[period - 1:], rtol=1e-12)


def test_ema_short_input_is_all_nan() -> None:
    assert ta.ema(pd.Series([1.0, 2.0]), 9).isna().all()


# ---------- RSI ----------

def test_rsi_hand_calculated() -> None:
    # changes: +1, -0.5, +1, +0.5, -1   (period 3)
    # row3: avg gain (1+0+1)/3 = 0.6667, avg loss 0.5/3 = 0.1667 → RS 4 → RSI 80
    # row4: gain (0.6667*2 + 0.5)/3 = 0.6111, loss (0.1667*2 + 0)/3 = 0.1111 → RS 5.5 → 84.615
    # row5: gain (0.6111*2 + 0)/3 = 0.4074, loss (0.1111*2 + 1)/3 = 0.4074 → RS 1 → 50
    result = ta.rsi(pd.Series([10, 11, 10.5, 11.5, 12, 11]), 3)
    assert result.iloc[:3].isna().all()
    assert result.iloc[3:].tolist() == pytest.approx([80.0, 84.6154, 50.0], abs=1e-3)


def test_rsi14_matches_wilder_loop() -> None:
    closes = random_walk()
    result = ta.rsi(pd.Series(closes), 14)
    expected = rsi_loop(list(closes), 14)
    assert result.iloc[:14].isna().all()
    np.testing.assert_allclose(result.iloc[14:], expected[14:], rtol=1e-10)


def test_rsi_edge_cases() -> None:
    assert ta.rsi(pd.Series(np.arange(30.0)), 14).iloc[14:].eq(100).all()  # only gains
    assert ta.rsi(pd.Series([5.0] * 30), 14).iloc[14:].eq(50).all()  # no movement
    assert ta.rsi(pd.Series(np.arange(30.0, 0, -1)), 14).iloc[14:].eq(0).all()  # only losses


# ---------- VWAP ----------

def test_vwap_hand_calculated() -> None:
    frame = pd.DataFrame({
        "timestamp": pd.date_range("2024-01-02 03:45", periods=3, freq="5min", tz="UTC"),
        "high": [11.0, 13, 12], "low": [9.0, 11, 10], "close": [10.0, 12, 11],
        "volume": [100, 300, 0],
    })
    # typical prices 10, 12, 11 → (10*100)/100 = 10 ; (1000 + 3600)/400 = 11.5 ; unchanged with 0 volume
    assert ta.vwap(frame).tolist() == pytest.approx([10.0, 11.5, 11.5])


def test_vwap_resets_at_ist_day_start() -> None:
    frame = pd.DataFrame({
        "timestamp": pd.to_datetime([
            "2024-01-02 09:55",  # 15:25 IST, 2 Jan
            "2024-01-02 09:59",  # 15:29 IST, 2 Jan
            "2024-01-03 03:45",  # 09:15 IST, 3 Jan → new day
            "2024-01-03 03:50",
        ], utc=True),
        "high": [101.0, 103, 51, 53], "low": [99.0, 101, 49, 51], "close": [100.0, 102, 50, 52],
        "volume": [10, 10, 10, 30],
    })
    result = ta.vwap(frame).tolist()
    assert result[1] == pytest.approx(101.0)
    assert result[2] == pytest.approx(50.0)  # only today's candle, yesterday forgotten
    assert result[3] == pytest.approx((50 * 10 + 52 * 30) / 40)


def test_vwap_day_is_india_date_not_utc_date() -> None:
    frame = pd.DataFrame({
        # 18:25 UTC = 23:55 IST (2 Jan); 18:30 UTC = 00:00 IST (3 Jan) → reset
        # 23:55 UTC and 00:00 UTC are both 3 Jan in India → no reset at UTC midnight
        "timestamp": pd.to_datetime(["2024-01-02 18:25", "2024-01-02 18:30",
                                     "2024-01-02 23:55", "2024-01-03 00:00"], utc=True),
        "high": [10.0, 20, 30, 40], "low": [10.0, 20, 30, 40], "close": [10.0, 20, 30, 40],
        "volume": [1, 1, 1, 1],
    })
    assert ta.vwap(frame).tolist() == pytest.approx([10, 20, 25, 30])


# ---------- volume average ----------

def test_volume_average_uses_previous_candles_only() -> None:
    result = ta.volume_average(pd.Series([10, 20, 30, 40, 1000.0]), 3)
    assert result.iloc[:3].isna().all()
    assert result.iloc[3] == pytest.approx(20)  # mean(10, 20, 30)
    assert result.iloc[4] == pytest.approx(30)  # mean(20, 30, 40) – not the 1000 itself


# ---------- add_indicators ----------

def test_add_indicators_adds_columns_and_does_not_modify_input() -> None:
    frame = candles_from(random_walk(60))
    before = frame.copy()
    out = ta.add_indicators(frame)
    pd.testing.assert_frame_equal(frame, before)
    assert {"ema_fast", "ema_slow", "vwap", "rsi", "volume_avg"} <= set(out.columns)
    assert out["ema_fast"].notna().sum() == 60 - 8
    assert out["ema_slow"].notna().sum() == 60 - 20


def test_add_indicators_rejects_bad_input() -> None:
    frame = candles_from([1.0, 2, 3])
    with pytest.raises(ValueError, match="sorted"):
        ta.add_indicators(frame.iloc[::-1])
    with pytest.raises(ValueError, match="sorted"):
        ta.add_indicators(pd.concat([frame, frame.iloc[[2]]]))
    with pytest.raises(ValueError, match="missing"):
        ta.add_indicators(frame.drop(columns="volume"))


def test_no_look_ahead() -> None:
    """Computing on the first k candles must give exactly the same values as
    the full history gives for those k candles. If any indicator peeked at
    the future, the values would differ."""
    rng = np.random.default_rng(3)
    closes = random_walk(150, seed=3)
    volumes = rng.integers(100, 5000, 150)
    frame = candles_from(closes, volumes, freq="25min")  # spans several IST days
    full = ta.add_indicators(frame)
    columns = ["ema_fast", "ema_slow", "vwap", "rsi", "volume_avg"]
    for k in (1, 10, 21, 22, 40, 77, 149):
        partial = ta.add_indicators(frame.iloc[:k])
        pd.testing.assert_frame_equal(partial[columns], full[columns].iloc[:k], rtol=1e-12)
