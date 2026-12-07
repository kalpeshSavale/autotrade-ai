"""EMA + VWAP + RSI + volume strategy: signal and no-signal cases."""

import re
from datetime import timedelta

import numpy as np
import pandas as pd
import pytest
from pydantic import ValidationError

from autotrade.config import Settings
from autotrade.db.repositories import Repositories
from autotrade.strategy.base import Strategy, closed_candles
from autotrade.strategy.ema_vwap_rsi import (EmaVwapRsiConfig, EmaVwapRsiStrategy, evaluate_rules)

SIGNAL_ROW = 55  # in the synthetic series below, EMA9 crosses EMA21 on this candle
REASON_RE = re.compile(r"^EMA cross (up|down), close \d+\.\d% (above|below) VWAP, RSI \d+, volume \d+\.\dx$")


def two_day_series(signal_volume: int = 3000, mirror: bool = False) -> pd.DataFrame:
    """Day 1: 45 candles drifting down. Day 2: 30 candles rallying (VWAP restarts).
    With mirror=True the prices are flipped upside down (for SHORT tests)."""
    closes = [100.0]
    for i in range(44):
        closes.append(closes[-1] - 0.25 + (0.3 if i % 3 == 0 else -0.15))
    for i in range(30):
        closes.append(closes[-1] + 0.35 + (-0.3 if i % 3 == 0 else 0.15))
    c = np.array(closes)
    if mirror:
        c = 200.0 - c
    timestamps = (list(pd.date_range("2024-01-02 03:45", periods=45, freq="5min", tz="UTC"))
                  + list(pd.date_range("2024-01-03 03:45", periods=30, freq="5min", tz="UTC")))
    volume = np.full(len(c), 1000)
    volume[SIGNAL_ROW] = signal_volume
    return pd.DataFrame({"timestamp": timestamps, "open": c, "high": c + 0.2, "low": c - 0.2,
                         "close": c, "volume": volume})


# ---------- full strategy on realistic candles ----------

def test_long_signal_end_to_end() -> None:
    candles = two_day_series()
    signals = EmaVwapRsiStrategy().generate_signals("SBIN", candles)
    assert len(signals) == 1
    sig = signals[0]
    assert sig.side == "LONG" and sig.symbol == "SBIN" and sig.strategy == "ema_vwap_rsi"
    assert sig.timestamp == candles["timestamp"].iloc[SIGNAL_ROW].to_pydatetime()
    assert sig.price == pytest.approx(candles["close"].iloc[SIGNAL_ROW])
    assert REASON_RE.match(sig.reason), sig.reason
    assert "RSI 63" in sig.reason and "volume 3.0x" in sig.reason
    ind = sig.indicators
    assert ind["ema_fast"] > ind["ema_slow"]
    assert ind["close"] > ind["vwap"]
    assert 55 <= ind["rsi"] <= 70
    assert ind["volume_ratio"] == pytest.approx(3.0)


def test_no_signal_without_volume_spike() -> None:
    assert EmaVwapRsiStrategy().generate_signals("SBIN", two_day_series(signal_volume=1000)) == []


def test_short_disabled_by_default() -> None:
    assert EmaVwapRsiConfig().allow_short is False
    assert Settings(_env_file=None).allow_short is False
    assert EmaVwapRsiStrategy().generate_signals("SBIN", two_day_series(mirror=True)) == []


def test_short_signal_when_enabled() -> None:
    strategy = EmaVwapRsiStrategy(EmaVwapRsiConfig(allow_short=True))
    signals = strategy.generate_signals("SBIN", two_day_series(mirror=True))
    assert [s.side for s in signals] == ["SHORT"]
    assert REASON_RE.match(signals[0].reason) and "below VWAP" in signals[0].reason
    assert 30 <= signals[0].indicators["rsi"] <= 45


def test_no_signal_during_warm_up() -> None:
    # same data, but require 60 candles of history: the cross at candle 56 is too early
    strategy = EmaVwapRsiStrategy(EmaVwapRsiConfig(warmup_bars=60))
    assert strategy.generate_signals("SBIN", two_day_series()) == []
    # and too few candles in total → nothing at all, no errors
    assert EmaVwapRsiStrategy().generate_signals("SBIN", two_day_series().iloc[:30]) == []


def test_required_bars_covers_every_indicator() -> None:
    assert EmaVwapRsiConfig(warmup_bars=0).required_bars == 22  # slow EMA 21 + previous candle
    assert EmaVwapRsiConfig(warmup_bars=0, volume_avg_period=40).required_bars == 41
    assert EmaVwapRsiConfig().required_bars == 50


def test_strategy_has_no_look_ahead() -> None:
    """Signals found with only part of the history must match the full run."""
    candles = two_day_series()
    strategy = EmaVwapRsiStrategy()
    full = [(s.timestamp, s.side) for s in strategy.generate_signals("X", candles)]
    for k in range(40, len(candles) + 1):
        partial = [(s.timestamp, s.side) for s in strategy.generate_signals("X", candles.iloc[:k])]
        cutoff = candles["timestamp"].iloc[k - 1]
        assert partial == [f for f in full if f[0] <= cutoff]


# ---------- closed-candle handling ----------

def test_unfinished_candle_is_ignored() -> None:
    candles = two_day_series().iloc[: SIGNAL_ROW + 1]
    start = candles["timestamp"].iloc[-1].to_pydatetime()
    strategy = EmaVwapRsiStrategy()
    assert strategy.latest_signal("SBIN", candles, now=start + timedelta(minutes=4)) is None
    sig = strategy.latest_signal("SBIN", candles, now=start + timedelta(minutes=5))
    assert sig is not None and sig.side == "LONG"


def test_latest_signal_only_reports_newest_candle() -> None:
    candles = two_day_series().iloc[: SIGNAL_ROW + 2]  # one candle after the signal
    assert EmaVwapRsiStrategy().latest_signal("SBIN", candles) is None


def test_closed_candles_helper() -> None:
    candles = two_day_series().iloc[:3]
    t0 = candles["timestamp"].iloc[0].to_pydatetime()
    assert len(closed_candles(candles, t0 + timedelta(minutes=9))) == 1
    assert len(closed_candles(candles, None)) == 3


def test_strategy_is_abstract() -> None:
    with pytest.raises(TypeError):
        Strategy()  # type: ignore[abstract]


# ---------- each rule on hand-made indicator values ----------

def rule_frame(**last) -> pd.DataFrame:
    """30 rows of 'nothing happening' (fast EMA below slow), then a last row
    that passes every LONG rule unless overridden."""
    n = 30
    frame = pd.DataFrame({
        "ema_fast": [99.0] * n, "ema_slow": [100.0] * n, "close": [100.0] * n,
        "vwap": [100.0] * n, "rsi": [50.0] * n, "volume": [1000.0] * n, "volume_avg": [1000.0] * n,
    })
    good = {"ema_fast": 100.5, "ema_slow": 100.0, "close": 101.0, "vwap": 100.0,
            "rsi": 60.0, "volume": 2000.0, "volume_avg": 1000.0}
    good.update(last)
    for key, value in good.items():
        frame.loc[n - 1, key] = value
    return frame


def short_frame(**last) -> pd.DataFrame:
    frame = rule_frame()
    frame[["ema_fast", "ema_slow"]] = [[101.0, 100.0]] * len(frame)  # fast above slow
    values = {"ema_fast": 99.5, "ema_slow": 100.0, "close": 99.0, "vwap": 100.0,
              "rsi": 40.0, "volume": 2000.0, "volume_avg": 1000.0}
    values.update(last)
    for key, value in values.items():
        frame.loc[len(frame) - 1, key] = value
    return frame


CFG = EmaVwapRsiConfig(warmup_bars=0)
CFG_SHORT = EmaVwapRsiConfig(warmup_bars=0, allow_short=True)


def last_side(frame: pd.DataFrame, cfg: EmaVwapRsiConfig = CFG):
    return evaluate_rules(frame, cfg).iloc[-1]


@pytest.mark.parametrize("override", [{}, {"rsi": 55.0}, {"rsi": 70.0}, {"volume": 1500.1}])
def test_long_rule_passes(override) -> None:
    assert last_side(rule_frame(**override)) == "LONG"


@pytest.mark.parametrize("override,why", [
    ({"ema_fast": 99.9}, "fast EMA still below slow"),
    ({"close": 100.0}, "close not above VWAP"),
    ({"close": 99.0}, "close below VWAP"),
    ({"rsi": 54.9}, "RSI too low"),
    ({"rsi": 70.1}, "RSI too high (overbought)"),
    ({"volume": 1500.0}, "volume exactly 1.5x is not MORE than 1.5x"),
    ({"volume_avg": float("nan")}, "volume average not ready"),
])
def test_long_rule_blocks(override, why) -> None:
    assert last_side(rule_frame(**override)) is None, why


def test_long_needs_an_actual_cross() -> None:
    frame = rule_frame()
    frame.loc[len(frame) - 2, ["ema_fast", "ema_slow"]] = [100.2, 100.0]  # already above before
    assert last_side(frame) is None


@pytest.mark.parametrize("override", [{}, {"rsi": 30.0}, {"rsi": 45.0}])
def test_short_rule_passes_when_enabled(override) -> None:
    assert last_side(short_frame(**override), CFG_SHORT) == "SHORT"


@pytest.mark.parametrize("override", [
    {"ema_fast": 100.1}, {"close": 100.0}, {"rsi": 29.9}, {"rsi": 45.1}, {"volume": 1400.0}])
def test_short_rule_blocks(override) -> None:
    assert last_side(short_frame(**override), CFG_SHORT) is None


def test_short_rule_off_by_default() -> None:
    assert last_side(short_frame(), CFG) is None


def test_rule_warm_up_blocks_early_rows() -> None:
    frame = rule_frame()
    assert evaluate_rules(frame, EmaVwapRsiConfig(warmup_bars=31)).isna().all()
    assert last_side(frame, EmaVwapRsiConfig(warmup_bars=30)) == "LONG"


# ---------- settings ----------

def test_config_comes_from_settings(monkeypatch) -> None:
    monkeypatch.setenv("STRATEGY_RSI_LONG_MIN", "50")
    monkeypatch.setenv("STRATEGY_VOLUME_MULTIPLIER", "2")
    monkeypatch.setenv("ALLOW_SHORT", "true")
    monkeypatch.setenv("STRATEGY_EMA_FAST", "")  # blank → default
    cfg = EmaVwapRsiConfig.from_settings(Settings(_env_file=None))
    assert (cfg.rsi_long_min, cfg.volume_multiplier, cfg.allow_short, cfg.ema_fast) == (50, 2, True, 9)


def test_defaults_match_spec() -> None:
    cfg = EmaVwapRsiConfig.from_settings(Settings(_env_file=None))
    assert (cfg.ema_fast, cfg.ema_slow, cfg.rsi_period, cfg.volume_avg_period) == (9, 21, 14, 20)
    assert (cfg.rsi_long_min, cfg.rsi_long_max, cfg.volume_multiplier) == (55, 70, 1.5)


@pytest.mark.parametrize("bad", [{"ema_fast": 21, "ema_slow": 21}, {"rsi_long_min": 71},
                                 {"rsi_short_min": 50}, {"volume_multiplier": 0}])
def test_invalid_config_rejected(bad) -> None:
    with pytest.raises(ValidationError):
        EmaVwapRsiConfig(**bad)


# ---------- signals can be stored ----------

def test_signal_saved_and_loaded(db) -> None:
    sig = EmaVwapRsiStrategy().generate_signals("SBIN", two_day_series())[0]
    repos = Repositories.from_db(db)
    repos.signals.insert(sig)
    assert repos.signals.find_for_symbol("SBIN") == [sig]
