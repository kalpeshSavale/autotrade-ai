"""Trading engine: exits, signals, paper entries on closed candles, square-off,
console lines and what is saved to MongoDB."""

from datetime import timedelta

import numpy as np
import pandas as pd
import pytest

from autotrade.config import Settings
from autotrade.data.candle_aggregator import QuoteTick
from autotrade.db.models import Candle
from autotrade.db.repositories import Repositories
from autotrade.engine.reporter import EventReporter
from autotrade.engine.trading_engine import TradingEngine
from autotrade.execution.paper_executor import PaperExecutor
from autotrade.risk.risk_manager import MANUAL_KILL_SWITCH_KEY
from autotrade.strategy.ema_vwap_rsi import EmaVwapRsiStrategy
from tests.live_fakes import ScriptedStrategy, ist


@pytest.fixture
def repos(db) -> Repositories:
    return Repositories.from_db(db)


class Rig:
    def __init__(self, repos: Repositories, script: dict | None = None, **overrides) -> None:
        overrides.setdefault("paper_slippage_pct", 0.0)
        self.settings = Settings(_env_file=None, **overrides)
        self.repos = repos
        self.lines: list[str] = []
        self.executor = PaperExecutor(self.settings, repos)
        self.engine = TradingEngine(self.settings, repos, ScriptedStrategy(script or {}), self.executor,
                                    EventReporter(repos.audit_log, print_fn=self.lines.append))

    def tick(self, symbol: str, price: float, at) -> None:
        self.engine.on_tick(QuoteTick(symbol=symbol, price=price, cumulative_volume=1, timestamp=at))

    def batch(self, start, *rows, skip=()) -> None:
        """rows: (symbol, open, high, low, close)"""
        self.engine.on_candle_batch([Candle(symbol=s, timestamp=start, open=o, high=h, low=lo,
                                            close=c, volume=1000) for s, o, h, lo, c in rows],
                                    skip_signals=skip)

    @property
    def text(self) -> str:
        return "\n".join(self.lines)


def test_signal_is_saved_and_filled_at_first_price_after_candle_close(repos) -> None:
    rig = Rig(repos, {("SBIN", ist(10, 0)): "LONG"})
    rig.tick("SBIN", 99.0, ist(10, 4, 50))  # before the close: must NOT be used
    rig.tick("SBIN", 100.0, ist(10, 5, 1))  # first price after the 10:05 close
    rig.batch(ist(10, 0), ("SBIN", 98, 99.5, 97.5, 99.2), ("TCS", 300, 301, 299, 300))

    pos = rig.executor.open_positions["SBIN"]
    assert pos.entry_price == 100.0 and pos.entry_time == ist(10, 5, 1)
    assert repos.signals.count() == 1 and repos.candles.count() == 2
    # Header first, then the details, in time order.
    assert rig.lines[0].startswith("10:05 — 2 candles, 1 signal | open: SBIN")
    assert "SIGNAL   LONG SBIN @ 99.20 — scripted test signal" in rig.lines[1]
    assert "ENTRY    PAPER LONG SBIN x333 @ 100.00 (stop-loss 99.40, target 101.20)" in rig.lines[2]
    events = {e.event for e in repos.audit_log.recent(limit=50)}
    assert {"engine.candle_batch", "engine.signal", "engine.entry"} <= events


def test_entry_waits_for_a_tick_if_none_arrived_after_the_close(repos) -> None:
    rig = Rig(repos, {("SBIN", ist(10, 0)): "LONG"})
    rig.tick("SBIN", 99.0, ist(10, 4, 59))
    rig.batch(ist(10, 0), ("SBIN", 98, 99.5, 97.5, 99.2))
    assert rig.executor.open_positions == {} and "SBIN" in rig.executor.pending_entries
    assert "waiting to fill: SBIN" in rig.lines[0]
    rig.tick("SBIN", 100.5, ist(10, 5, 4))
    assert rig.executor.open_positions["SBIN"].entry_price == 100.5
    assert "ENTRY    PAPER LONG SBIN" in rig.lines[-1]  # printed straight away (not in a batch)


def test_exit_on_tick_prints_trade_and_pnl(repos) -> None:
    rig = Rig(repos, {("SBIN", ist(10, 0)): "LONG"})
    rig.tick("SBIN", 100.0, ist(10, 5))
    rig.batch(ist(10, 0), ("SBIN", 98, 99.5, 97.5, 99.2))
    rig.tick("SBIN", 101.25, ist(10, 7, 12))  # first tick at/above the 101.20 target

    trade = repos.paper_trades.collection.find_one({})
    assert trade["exit_reason"] == "TARGET" and trade["exit_price"] == 101.25
    assert "10:07   EXIT     PAPER SBIN TARGET @ 101.25 — gross Rs +416.25" in rig.text
    assert "P&L today: Rs +" in rig.text and "(1 closed trade, 1 entry)" in rig.text
    summary = repos.daily_summary.get("2026-12-09")
    assert summary.trades_count == 1 and summary.net_pnl == trade["net_pnl"]


def test_candle_high_low_still_used_when_no_ticks_covered_the_candle(repos) -> None:
    """Feed down: no ticks during 10:10-10:15, the candle comes from the history API."""
    rig = Rig(repos, {("SBIN", ist(10, 0)): "LONG"})
    rig.tick("SBIN", 100.0, ist(10, 5))
    rig.batch(ist(10, 0), ("SBIN", 98, 99.5, 97.5, 99.2))
    rig.batch(ist(10, 10), ("SBIN", 100, 101.5, 99.9, 101.4))  # high reaches the 101.20 target
    trade = repos.paper_trades.collection.find_one({})
    assert trade["exit_reason"] == "TARGET" and trade["exit_price"] == 101.2


def test_risk_rejection_is_printed_with_reason(repos) -> None:
    rig = Rig(repos, {("SBIN", ist(9, 15)): "LONG"})  # entries only from 09:30
    rig.tick("SBIN", 100.0, ist(9, 20, 1))
    rig.batch(ist(9, 15), ("SBIN", 98, 99.5, 97.5, 99.2))
    assert rig.executor.open_positions == {}
    assert "SKIPPED  LONG SBIN — outside entry window 09:30-14:45 IST (now 09:20 IST)" in rig.text
    assert repos.audit_log.recent(event="engine.skipped")


def test_second_signal_while_position_open_is_skipped(repos) -> None:
    rig = Rig(repos, {("SBIN", ist(10, 0)): "LONG", ("SBIN", ist(10, 5)): "LONG"})
    rig.tick("SBIN", 100.0, ist(10, 5))
    rig.batch(ist(10, 0), ("SBIN", 98, 99.5, 97.5, 99.2))
    rig.batch(ist(10, 5), ("SBIN", 100, 100.2, 99.9, 100.1))
    assert "already have an open position or a pending entry" in rig.text
    assert repos.paper_orders.count({"purpose": "ENTRY"}) == 1


def test_partial_candle_gives_no_signal(repos) -> None:
    rig = Rig(repos, {("SBIN", ist(10, 0)): "LONG"})
    rig.batch(ist(10, 0), ("SBIN", 98, 99.5, 97.5, 99.2), skip={"SBIN"})
    assert repos.signals.count() == 0
    assert len(rig.engine.history("SBIN")) == 1  # still kept in the history


def test_square_off_at_1515_on_the_batch(repos) -> None:
    rig = Rig(repos, {("SBIN", ist(14, 0)): "LONG", ("TCS", ist(15, 10)): "LONG"})
    rig.tick("SBIN", 100.0, ist(14, 5))
    rig.batch(ist(14, 0), ("SBIN", 98, 99.5, 97.5, 99.2))
    rig.tick("SBIN", 100.3, ist(15, 14, 58))
    rig.batch(ist(15, 10), ("SBIN", 100.2, 100.4, 100.1, 100.3), ("TCS", 1, 1, 1, 1))

    trade = repos.paper_trades.collection.find_one({})
    assert trade["exit_reason"] == "SQUARE_OFF" and trade["exit_time"] == ist(15, 15)
    assert rig.executor.open_positions == {}
    assert repos.signals.count() == 1  # no new signals at/after square-off time
    assert "Square-off 15:15 IST: all paper positions closed" in rig.text


def test_clock_fallback_square_off_when_no_batch_arrives(repos) -> None:
    rig = Rig(repos, {("SBIN", ist(14, 0)): "LONG"})
    rig.tick("SBIN", 100.0, ist(14, 5))
    rig.batch(ist(14, 0), ("SBIN", 98, 99.5, 97.5, 99.2))
    rig.tick("SBIN", 100.6, ist(15, 9))
    rig.engine.on_clock(ist(15, 15, 10))  # feed is dead: nothing yet
    assert rig.executor.open_positions
    rig.engine.on_clock(ist(15, 15, 30))
    assert rig.executor.open_positions == {}
    trade = repos.paper_trades.collection.find_one({})
    assert trade["exit_price"] == 100.6  # the latest price we saw


def test_manual_kill_switch_closes_everything(repos) -> None:
    rig = Rig(repos, {("SBIN", ist(10, 0)): "LONG"})
    rig.tick("SBIN", 100.0, ist(10, 5))
    rig.batch(ist(10, 0), ("SBIN", 98, 99.5, 97.5, 99.2))
    repos.system_state.set(MANUAL_KILL_SWITCH_KEY, True)
    rig.engine.check_kill_switch(ist(10, 7))
    assert rig.executor.open_positions == {}
    assert "KILL_SWITCH" in rig.text


def test_history_is_loaded_appended_and_trimmed(repos) -> None:
    rig = Rig(repos)
    rig.engine.history_bars = 5
    frame = pd.DataFrame({"timestamp": [ist(9, 15) + timedelta(minutes=5 * i) for i in range(4)],
                          "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 1})
    assert rig.engine.load_history("SBIN", frame) == 4
    rig.batch(ist(9, 35), ("SBIN", 2, 2, 2, 2))
    rig.batch(ist(9, 40), ("SBIN", 3, 3, 3, 3))
    hist = rig.engine.history("SBIN")
    assert len(hist) == 5 and hist["close"].iloc[-1] == 3.0
    assert rig.engine.last_history_time("SBIN") == ist(9, 40)
    assert rig.engine.last_history_time("NOPE") is None


def test_real_strategy_runs_in_the_engine_on_a_random_day(repos, settings) -> None:
    """Wiring check with the real EMA/VWAP/RSI strategy: no errors, signals are well-formed."""
    executor = PaperExecutor(settings, repos)
    lines: list[str] = []
    engine = TradingEngine(settings, repos, EmaVwapRsiStrategy.from_settings(settings), executor,
                           EventReporter(repos.audit_log, print_fn=lines.append))
    rng = np.random.default_rng(7)
    price = 500.0
    for day_offset in (1, 0):  # yesterday, then today
        t = ist(9, 15) - timedelta(days=day_offset)
        for _ in range(75):
            o, c = price, max(price + rng.normal(0, 1.2), 1)
            engine.on_candle_batch([Candle(symbol="SBIN", timestamp=t, open=o, high=max(o, c) + 0.3,
                                           low=min(o, c) - 0.3, close=c,
                                           volume=int(rng.integers(1_000, 10_000)))])
            price = c
            t += timedelta(minutes=5)
    assert engine.candles_processed == 150
    assert len(lines) >= 150 and lines[0].startswith("09:20 — 1 candle, 0 signals")
    for signal in repos.signals.find_for_symbol("SBIN"):
        assert signal.strategy == "ema_vwap_rsi" and signal.reason
