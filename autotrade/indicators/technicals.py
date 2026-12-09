"""Technical indicators as pure functions on pandas data.

"Pure" means: the input is never changed, and the same input always gives the
same output. "No look-ahead" means: the value on a candle only uses that
candle and earlier ones, never later ones. (A test checks this by computing on
a shortened history and comparing.)

Candle DataFrames have columns: timestamp (UTC), open, high, low, close, volume,
sorted oldest → newest.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from autotrade.timeutils import IST

REQUIRED_COLUMNS = ("timestamp", "high", "low", "close", "volume")


def _seeded_smoothing(values: pd.Series, period: int, alpha: float) -> pd.Series:
    """Exponential smoothing seeded with the simple average of the first `period` values.

    result[period-1] = mean(values[0:period])
    result[i]        = alpha * values[i] + (1 - alpha) * result[i-1]
    Earlier rows are NaN (not enough data yet).
    """
    if period < 1:
        raise ValueError("period must be >= 1")
    result = pd.Series(np.nan, index=values.index, dtype="float64")
    if len(values) < period:
        return result
    seeded = values.astype("float64").copy()
    seeded.iloc[: period - 1] = np.nan
    seeded.iloc[period - 1] = values.iloc[:period].mean()
    return seeded.ewm(alpha=alpha, adjust=False, ignore_na=True).mean()


def ema(close: pd.Series, period: int) -> pd.Series:
    """Exponential moving average, k = 2 / (period + 1), seeded with an SMA.

    This is the standard definition (same as TA-Lib). First value at row period-1.
    """
    return _seeded_smoothing(close, period, alpha=2.0 / (period + 1))


def rsi(close: pd.Series, period: int = 14) -> pd.Series:
    """Relative Strength Index with Wilder's smoothing.

    1. change = close - previous close
    2. gains = positive changes, losses = size of negative changes
    3. first average gain/loss = simple average of the first `period` changes;
       after that: avg = (previous avg * (period - 1) + today) / period
    4. RSI = 100 - 100 / (1 + avg gain / avg loss)
    First value at row `period`. Only gains → 100; no movement at all → 50.
    """
    change = close.astype("float64").diff()
    gains = change.clip(lower=0).iloc[1:]
    losses = (-change.clip(upper=0)).iloc[1:]
    avg_gain = _seeded_smoothing(gains, period, alpha=1.0 / period)
    avg_loss = _seeded_smoothing(losses, period, alpha=1.0 / period)

    with np.errstate(divide="ignore", invalid="ignore"):
        rs = avg_gain / avg_loss
        values = 100.0 - 100.0 / (1.0 + rs)
    values = values.where(avg_loss != 0, 100.0)  # only gains
    values = values.where(~((avg_gain == 0) & (avg_loss == 0)), 50.0)  # flat
    values = values.where(avg_gain.notna())  # keep warm-up rows empty
    return values.reindex(close.index)


def vwap(candles: pd.DataFrame) -> pd.Series:
    """Volume-weighted average price, restarting at the start of each Indian
    trading day (Asia/Kolkata date).

    typical price = (high + low + close) / 3
    VWAP = running sum(typical price × volume) / running sum(volume), per day.
    NaN while the day's running volume is still zero.
    """
    _check_columns(candles)
    typical = (candles["high"] + candles["low"] + candles["close"]) / 3.0
    volume = candles["volume"].astype("float64")
    day = pd.to_datetime(candles["timestamp"], utc=True).dt.tz_convert(IST).dt.date
    cum_pv = (typical * volume).groupby(day).cumsum()
    cum_vol = volume.groupby(day).cumsum()
    return (cum_pv / cum_vol.where(cum_vol > 0)).astype("float64")


def volume_average(volume: pd.Series, period: int = 20) -> pd.Series:
    """Average volume of the `period` candles BEFORE this one.

    The current candle is left out so that "volume > 1.5× average" compares
    this candle against normal recent volume, not against itself.
    """
    return volume.astype("float64").rolling(period, min_periods=period).mean().shift(1)


def atr(candles: pd.DataFrame, period: int = 14) -> pd.Series:
    """Average True Range with Wilder's smoothing (for ANALYSIS only: no rule uses it).

    true range = the largest of: high - low, |high - previous close|, |low - previous close|
    first ATR  = simple average of the first `period` true ranges (from the 2nd candle on);
    after that: ATR = (previous ATR * (period - 1) + true range) / period
    First value at row `period`.
    """
    _check_columns(candles)
    high, low = candles["high"].astype("float64"), candles["low"].astype("float64")
    prev_close = candles["close"].astype("float64").shift(1)
    true_range = pd.concat([high - low, (high - prev_close).abs(), (low - prev_close).abs()],
                           axis=1).max(axis=1, skipna=False).iloc[1:]
    return _seeded_smoothing(true_range, period, alpha=1.0 / period).reindex(candles.index)


def _check_columns(candles: pd.DataFrame) -> None:
    missing = [c for c in REQUIRED_COLUMNS if c not in candles.columns]
    if missing:
        raise ValueError(f"Candles are missing columns: {missing}")


def add_indicators(
    candles: pd.DataFrame,
    ema_fast: int = 9,
    ema_slow: int = 21,
    rsi_period: int = 14,
    volume_avg_period: int = 20,
) -> pd.DataFrame:
    """Return a COPY of `candles` with extra columns:
    ema_fast, ema_slow, vwap, rsi, volume_avg.
    """
    _check_columns(candles)
    timestamps = pd.to_datetime(candles["timestamp"], utc=True)
    if not timestamps.is_monotonic_increasing or timestamps.duplicated().any():
        raise ValueError("Candles must be sorted oldest → newest with no duplicate timestamps")

    out = candles.copy()
    out["ema_fast"] = ema(out["close"], ema_fast)
    out["ema_slow"] = ema(out["close"], ema_slow)
    out["vwap"] = vwap(out)
    out["rsi"] = rsi(out["close"], rsi_period)
    out["volume_avg"] = volume_average(out["volume"], volume_avg_period)
    return out
