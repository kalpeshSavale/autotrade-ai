"""Bug fix #3: a MongoDB outage in the middle of the day must not crash the trader.

Simulated day (MongoDB goes down at 11:16, like the first live session):
  10:05  SBIN bought (MongoDB fine)
  11:16  MongoDB connection reset
         - kill-switch check (the read that crashed the real session) -> no crash
         - INFY signal -> SKIPPED: "MongoDB is unavailable: new entries are blocked"
         - SBIN stop-loss hit -> closed IN MEMORY, records queued
  11:20  MongoDB back -> queued records saved, entries allowed again
"""

import importlib.util
from datetime import timedelta
from pathlib import Path

import pytest

from autotrade.config import Settings
from autotrade.data.candle_aggregator import CandleAggregator
from autotrade.db.guard import DbGuard
from autotrade.db.models import Candle, Signal
from autotrade.engine.live_session import HEARTBEAT_KEY, LiveSession
from autotrade.engine.reporter import EventReporter
from autotrade.engine.trading_engine import TradingEngine
from autotrade.execution.paper_executor import PaperExecutor
from autotrade.risk.risk_manager import MANUAL_KILL_SWITCH_KEY
from tests.conftest import FAKE_SECRETS
from tests.db_fakes import ManualClock, Outage, flaky_ping, make_flaky_repos
from tests.live_fakes import TOKENS, FakeFeed, ScriptedStrategy, ist


@pytest.fixture
def world(db):
    outage = Outage()
    clock = ManualClock(ist(10, 0))
    lines: list[str] = []
    reporter = EventReporter(None, print_fn=lines.append)
    guard = DbGuard(ping=flaky_ping(outage), clock=clock, listener=reporter.database_event)
    repos = guard.wrap(make_flaky_repos(db, outage))
    reporter.audit_log = repos.audit_log
    settings = Settings(_env_file=None, paper_slippage_pct=0, **FAKE_SECRETS)
    executor = PaperExecutor(settings, repos)
    engine = TradingEngine(settings, repos, ScriptedStrategy({}), executor, reporter)
    return outage, clock, lines, guard, repos, executor, engine


def _signal(symbol: str, at) -> Signal:
    return Signal(symbol=symbol, timestamp=at, strategy="t", side="LONG", price=100, reason="test")


def test_outage_blocks_entries_but_keeps_managing_positions(world) -> None:
    outage, clock, lines, guard, repos, executor, engine = world
    executor.submit_signal(_signal("SBIN", ist(10, 0)))
    executor.on_tick("SBIN", 100.0, ist(10, 5))
    position = executor.open_positions["SBIN"]

    # 11:16 — connection reset. The kill-switch check is what crashed the real session.
    outage.down = True
    clock.now = ist(11, 16)
    engine.check_kill_switch(clock.now)  # must not raise
    assert not guard.available
    assert any("MongoDB unavailable" in line and "NEW ENTRIES BLOCKED" in line for line in lines)

    # A new signal is refused, with the reason printed.
    executor.submit_signal(_signal("INFY", ist(11, 10)))
    executor.on_tick("INFY", 200.0, ist(11, 16))
    assert "INFY" not in executor.open_positions
    assert any("SKIPPED  LONG INFY — MongoDB is unavailable" in line for line in lines)

    # The open position is still managed in memory: stop-loss on the next candle.
    engine.on_candle_batch([Candle(symbol="SBIN", timestamp=ist(11, 15), open=100, high=100,
                                   low=position.stop_loss - 1, close=99, volume=1000)])
    assert "SBIN" not in executor.open_positions
    assert any("EXIT     PAPER SBIN STOP_LOSS" in line for line in lines)
    assert any("DB: DOWN" in line for line in lines)  # shown on the batch line
    assert repos.paper_trades.raw.collection._real.count_documents({}) == 0  # not saved yet...
    queued = len(guard.pending)
    assert queued > 0

    # 11:20 — MongoDB is back: everything is saved, entries allowed again.
    outage.down = False
    clock.now = ist(11, 20)
    assert guard.maybe_reconnect() is True
    assert repos.paper_trades.count() == 1  # ...now it is
    assert repos.positions.get("SBIN").status == "CLOSED"
    assert any("MongoDB reconnected" in line and "New entries allowed again" in line for line in lines)
    executor.submit_signal(_signal("TCS", ist(11, 20)))
    executor.on_tick("TCS", 300.0, ist(11, 25))
    assert "TCS" in executor.open_positions


def test_manual_kill_switch_seen_before_outage_stays_on(world) -> None:
    outage, clock, lines, guard, repos, executor, engine = world
    repos.system_state.set(MANUAL_KILL_SWITCH_KEY, True)
    assert executor.risk.manual_kill_switch_active() is True
    outage.down = True
    engine.check_kill_switch(ist(11, 16))
    assert executor.risk.manual_kill_switch_active() is True  # remembered, fail closed


def test_daily_loss_switch_works_in_memory_during_outage(world) -> None:
    outage, clock, lines, guard, repos, executor, engine = world
    executor.submit_signal(_signal("SBIN", ist(10, 0)))
    executor.on_tick("SBIN", 100.0, ist(10, 5))
    outage.down = True
    clock.now = ist(11, 16)
    engine.check_kill_switch(clock.now)
    # A huge unrealised loss (beyond the 2% limit) while MongoDB is down.
    executor.mark_price("SBIN", 1.0)
    engine.check_kill_switch(ist(11, 17))
    assert executor.open_positions == {}  # closed by the kill switch, in memory
    assert executor.risk.daily_loss_switch_active(ist(11, 18)) is True


def test_square_off_at_1515_happens_without_mongodb(world) -> None:
    outage, clock, lines, guard, repos, executor, engine = world
    executor.submit_signal(_signal("SBIN", ist(14, 0)))
    executor.on_tick("SBIN", 100.0, ist(14, 5))
    outage.down = True
    engine.check_kill_switch(ist(14, 30))
    engine.on_clock(ist(15, 15, 31))  # fallback square-off by the clock
    assert executor.open_positions == {}
    assert any("SQUARE_OFF" in line for line in lines)


def test_live_session_keeps_running_and_heartbeat_shows_db_status(world) -> None:
    outage, clock, lines, guard, repos, executor, engine = world
    session = LiveSession(engine, CandleAggregator(started_at=ist(9, 0)), FakeFeed(), TOKENS,
                          engine.reporter, heartbeat_seconds=30)
    session.start_feed(ist(11, 0))
    outage.down = True
    clock.now = ist(11, 16)
    for second in range(0, 120, 1):  # two minutes of main-loop steps: no exception
        clock.now = ist(11, 16) + timedelta(seconds=second)
        session.step(clock.now)
    beat = session.write_heartbeat(clock.now)
    assert beat["db_status"] == "down" and beat["db_pending_writes"] >= 1
    assert sum("still unavailable" in line for line in lines) >= 2  # retried with backoff

    outage.down = False
    clock.advance(seconds=61)
    session.step(clock.now)
    assert guard.available
    assert repos.system_state.get(HEARTBEAT_KEY)["db_status"] == "connected"


# ---------------------------------------------------------------- the 15:30 report

def _load_runner():
    path = Path(__file__).resolve().parent.parent / "scripts" / "run_paper_trader.py"
    spec = importlib.util.spec_from_file_location("script_run_paper_trader_outage", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_final_report_without_mongodb_prints_summary_not_traceback(world, capsys, tmp_path,
                                                                    monkeypatch) -> None:
    outage, clock, lines, guard, repos, executor, engine = world
    runner = _load_runner()
    monkeypatch.setattr(runner, "LOG_DIR", tmp_path)
    executor.submit_signal(_signal("SBIN", ist(10, 0)))
    executor.on_tick("SBIN", 100.0, ist(10, 5))
    outage.down = True
    executor.close_position("SBIN", 101.0, "TARGET", ist(11, 0))  # queued while down

    runner.final_report(repos, guard, executor, "market closed (15:30 IST)")
    out = capsys.readouterr().out
    assert "Traceback" not in out
    assert "PAPER TRADING SUMMARY (from memory)" in out
    assert "Entries opened: 1" in out
    assert "could not be saved to MongoDB" in out
    assert list(tmp_path.glob("unsaved_db_writes_*.jsonl"))


def test_final_report_with_mongodb_back_saves_and_prints_full_report(world, capsys, tmp_path,
                                                                      monkeypatch) -> None:
    outage, clock, lines, guard, repos, executor, engine = world
    runner = _load_runner()
    monkeypatch.setattr(runner, "LOG_DIR", tmp_path)
    monkeypatch.setattr(runner, "ist_today", lambda: ist(10, 0).date())
    executor.submit_signal(_signal("SBIN", ist(10, 0)))
    executor.on_tick("SBIN", 100.0, ist(10, 5))
    outage.down = True
    executor.close_position("SBIN", 101.0, "TARGET", ist(11, 0))
    outage.down = False  # back before 15:30: the last reconnect attempt saves everything

    runner.final_report(repos, guard, executor, "market closed (15:30 IST)")
    out = capsys.readouterr().out
    assert "PAPER TRADING REPORT" in out and "TARGET" in out
    assert guard.pending == [] and not list(tmp_path.glob("unsaved_db_writes_*.jsonl"))
