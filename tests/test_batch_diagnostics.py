"""Bug fix #5: per-batch condition counts, and a printed reason for every skipped trade."""

import numpy as np
import pandas as pd
import pytest

from autotrade.config import Settings
from autotrade.db.models import Candle, Signal
from autotrade.db.repositories import Repositories
from autotrade.engine.diagnostics import BatchDiagnostics
from autotrade.engine.reporter import EventReporter
from autotrade.engine.trading_engine import TradingEngine
from autotrade.execution.paper_executor import PaperExecutor
from autotrade.strategy.ema_vwap_rsi import EmaVwapRsiConfig, EmaVwapRsiStrategy
from tests.conftest import FAKE_SECRETS
from tests.live_fakes import ScriptedStrategy, ist
from tests.test_strategy import SIGNAL_ROW, two_day_series


def test_diagnostic_text_format() -> None:
    diag = BatchDiagnostics()
    diag.add({"ready": True, "cross": True, "above_vwap": True, "rsi_ok": True, "volume_ok": True,
              "all_four": True})
    diag.add({"ready": True, "cross": False, "above_vwap": True, "rsi_ok": True, "volume_ok": False,
              "all_four": False})
    diag.add({"ready": False})
    diag.add(None)  # a strategy that reports nothing is ignored
    assert diag.text() == (" | cross: 1, above VWAP: 2, RSI ok: 2, volume ok: 1, all four: 1"
                           " | warming up: 1")


def test_no_text_when_strategy_reports_nothing() -> None:
    diag = BatchDiagnostics()
    diag.add(None)
    assert diag.text() == ""


def test_evaluate_latest_finds_the_same_signals_as_before() -> None:
    """The diagnostic path must not change WHICH signals the strategy gives."""
    rng = np.random.default_rng(3)
    for allow_short in (False, True):
        strategy = EmaVwapRsiStrategy(EmaVwapRsiConfig(allow_short=allow_short))
        frames = [two_day_series(), two_day_series(mirror=True)]
        noisy = two_day_series().copy()
        noisy["close"] = noisy["close"] + rng.normal(0, 0.4, len(noisy))
        noisy["volume"] = rng.integers(500, 4000, len(noisy))
        frames.append(noisy)
        for frame in frames:
            for end in range(40, len(frame) + 1):
                part = frame.iloc[:end]
                old = strategy.latest_signal("SBIN", part)
                new, flags = strategy.evaluate_latest("SBIN", part)
                assert (old is None) == (new is None), end
                if old is not None:
                    assert (old.side, old.timestamp, old.price, old.reason) == \
                        (new.side, new.timestamp, new.price, new.reason)
                    assert flags["all_four"] or flags.get("short_all_four")


def test_flags_on_the_signal_candle() -> None:
    candles = two_day_series().iloc[:SIGNAL_ROW + 1]
    signal, flags = EmaVwapRsiStrategy().evaluate_latest("SBIN", candles)
    assert signal is not None
    assert flags == {"ready": True, "cross": True, "above_vwap": True, "rsi_ok": True,
                     "volume_ok": True, "all_four": True}
    _, quiet = EmaVwapRsiStrategy().evaluate_latest("SBIN", two_day_series(signal_volume=1000)
                                                    .iloc[:SIGNAL_ROW + 1])
    assert quiet["volume_ok"] is False and quiet["all_four"] is False and quiet["cross"] is True


def test_flags_while_warming_up() -> None:
    _, flags = EmaVwapRsiStrategy().evaluate_latest("SBIN", two_day_series().iloc[:10])
    assert flags == {"ready": False}


@pytest.fixture
def settings_nf() -> Settings:
    return Settings(_env_file=None, paper_slippage_pct=0, **FAKE_SECRETS)


def _candles(frame: pd.DataFrame, symbol: str) -> list[Candle]:
    return [Candle(symbol=symbol, timestamp=r.timestamp.to_pydatetime(), open=r.open, high=r.high,
                   low=r.low, close=r.close, volume=int(r.volume)) for r in frame.itertuples()]


def test_batch_header_shows_condition_counts(db, settings_nf) -> None:
    """Two symbols on the same candles: SBIN has the volume spike, INFY doesn't."""
    lines: list[str] = []
    repos = Repositories.from_db(db)
    reporter = EventReporter(None, print_fn=lines.append)
    engine = TradingEngine(settings_nf, repos, EmaVwapRsiStrategy(), PaperExecutor(settings_nf, repos),
                           reporter)
    spike, quiet = two_day_series(), two_day_series(signal_volume=1000)
    engine.load_history("SBIN", spike.iloc[:SIGNAL_ROW])
    engine.load_history("INFY", quiet.iloc[:SIGNAL_ROW])
    batch = _candles(spike.iloc[[SIGNAL_ROW]], "SBIN") + _candles(quiet.iloc[[SIGNAL_ROW]], "INFY")
    engine.on_candle_batch(batch)
    header = next(line for line in lines if "candles" in line)
    assert ("— 2 candles, 1 signal | cross: 2, above VWAP: 2, RSI ok: 2, "
            "volume ok: 1, all four: 1 | waiting to fill: SBIN") in header


def _signal(symbol: str, at) -> Signal:
    return Signal(symbol=symbol, timestamp=at, strategy="t", side="LONG", price=100, reason="t")


def test_pending_entry_dropped_at_square_off_prints_a_reason(db, settings_nf) -> None:
    lines: list[str] = []
    repos = Repositories.from_db(db)
    engine = TradingEngine(settings_nf, repos, ScriptedStrategy({}), PaperExecutor(settings_nf, repos),
                           EventReporter(None, print_fn=lines.append))
    engine.executor.submit_signal(_signal("SBIN", ist(15, 10)))  # no tick arrives before 15:15
    engine.on_clock(ist(15, 15, 31))
    assert any("SKIPPED  LONG SBIN — square-off time reached before it could fill" in line
               for line in lines)


def test_every_risk_rejection_prints_its_reason(db, settings_nf) -> None:
    lines: list[str] = []
    repos = Repositories.from_db(db)
    engine = TradingEngine(settings_nf, repos, ScriptedStrategy({}), PaperExecutor(settings_nf, repos),
                           EventReporter(None, print_fn=lines.append))
    ex = engine.executor
    ex.submit_signal(_signal("SBIN", ist(9, 15)))
    ex.on_tick("SBIN", 100.0, ist(9, 20))  # before the 09:30 entry window
    skipped = [line for line in lines if "SKIPPED" in line]
    assert skipped and "outside entry window 09:30-14:45 IST" in skipped[0]
