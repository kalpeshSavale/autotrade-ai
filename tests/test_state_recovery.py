"""Restart safety: today's open paper positions, trade count and booked P&L are
reloaded from MongoDB; positions from a previous day are closed, never carried over."""

from datetime import date

import pytest

from autotrade.config import Settings
from autotrade.db.models import Candle, PaperOrder, Position, Signal
from autotrade.db.repositories import Repositories
from autotrade.engine.reporter import EventReporter
from autotrade.engine.state_recovery import STALE_REASON, recover_state
from autotrade.engine.trading_engine import TradingEngine
from autotrade.execution.paper_executor import PaperExecutor
from tests.live_fakes import ScriptedStrategy, ist

YESTERDAY = date(2026, 12, 8)


@pytest.fixture
def repos(db) -> Repositories:
    return Repositories.from_db(db)


def new_executor(repos: Repositories) -> PaperExecutor:
    return PaperExecutor(Settings(_env_file=None, paper_slippage_pct=0.0), repos)


def open_position(ex: PaperExecutor, symbol: str, hour: int, minute: int, price: float,
                  day: date | None = None) -> None:
    """Signal on the candle before, filled at this candle's open."""
    kwargs = {"day": day} if day else {}
    start = ist(hour, minute, **kwargs)
    ex.submit_signal(Signal(symbol=symbol, timestamp=ist(hour, minute - 5, **kwargs), strategy="t",
                            side="LONG", price=price, reason="test"))
    ex.on_candle(Candle(symbol=symbol, timestamp=start, open=price, high=price, low=price,
                        close=price, volume=1))
    assert symbol in ex.open_positions


def test_mid_day_restart_reloads_positions_count_and_pnl(repos) -> None:
    before = new_executor(repos)
    open_position(before, "SBIN", 10, 5, 100.0)
    open_position(before, "INFY", 10, 35, 200.0)
    before.on_candle(Candle(symbol="SBIN", timestamp=ist(10, 40), open=101, high=101.5, low=100.8,
                            close=101.3, volume=1))  # SBIN hits its target (101.20)
    assert list(before.open_positions) == ["INFY"]
    booked = before.realised_pnl_today
    assert booked > 0

    # --- the program restarts: a brand-new executor with empty memory ---
    after = new_executor(repos)
    report = recover_state(after, repos, ist(11, 0))

    assert report.restored == ["INFY"] and report.stale_closed == []
    assert report.trades_today == 2  # both entries count towards the daily limit
    assert report.realised_pnl_today == pytest.approx(booked, abs=0.01)
    original, restored = before.open_positions["INFY"], after.open_positions["INFY"]
    # Same entry, size, SL, target, charges (the MFE/MAE price range is memory-only:
    # after a restart it starts again and the trade is marked "partial").
    memory_only = {"high_seen", "low_seen", "excursion_partial"}
    assert restored.model_dump(exclude=memory_only) == original.model_dump(exclude=memory_only)
    assert restored.excursion_partial is True
    assert after.account_snapshot().trades_today == 2

    # The restored position keeps working: its stop-loss closes it normally.
    trades = after.on_candle(Candle(symbol="INFY", timestamp=ist(11, 5), open=199.5, high=199.6,
                                    low=198.0, close=198.5, volume=1))
    assert [t.exit_reason for t in trades] == ["STOP_LOSS"]
    assert repos.paper_trades.count() == 2
    assert repos.positions.find_open() == []


def test_previous_day_position_is_closed_not_carried_over(repos) -> None:
    old = new_executor(repos)
    open_position(old, "TCS", 14, 5, 300.0, day=YESTERDAY)
    # The program died before the 15:15 square-off yesterday.

    today_ex = new_executor(repos)
    report = recover_state(today_ex, repos, ist(9, 10))

    assert report.stale_closed == ["TCS"] and report.restored == []
    assert today_ex.open_positions == {}
    trade = repos.paper_trades.collection.find_one({"symbol": "TCS"})
    assert trade["exit_reason"] == STALE_REASON
    assert trade["exit_time"] == ist(15, 15, day=YESTERDAY)  # counted on YESTERDAY's books
    assert report.trades_today == 0 and report.realised_pnl_today == 0.0  # today is clean
    assert repos.positions.get("TCS").status == "CLOSED"
    assert repos.audit_log.recent(event="stale_position_closed")


def test_position_marked_open_but_already_closed_is_fixed(repos) -> None:
    ex = new_executor(repos)
    open_position(ex, "SBIN", 10, 5, 100.0)
    ex.square_off_all(ist(10, 30))
    # Simulate a crash between saving the trade and saving the CLOSED position.
    pos = repos.positions.get("SBIN")
    repos.positions.upsert(pos.model_copy(update={"status": "OPEN", "quantity": 333}))

    fresh = new_executor(repos)
    report = recover_state(fresh, repos, ist(11, 0))
    assert report.fixed == ["SBIN"] and fresh.open_positions == {}
    assert repos.positions.get("SBIN").status == "CLOSED"


def test_open_position_without_entry_order_is_flagged(repos) -> None:
    repos.positions.upsert(Position(symbol="WIPRO", quantity=10, avg_price=500, status="OPEN",
                                    opened_at=ist(10, 0), entry_order_id="PAPER-missing"))
    fresh = new_executor(repos)
    report = recover_state(fresh, repos, ist(11, 0))
    assert report.flagged == ["WIPRO"] and fresh.open_positions == {}
    assert repos.positions.get("WIPRO").status == "CLOSED"
    assert repos.audit_log.recent(event="recovery_flagged")


def test_entry_order_without_position_record_is_restored(repos) -> None:
    # Crash after the ENTRY order was saved but before the position record.
    repos.paper_orders.insert(PaperOrder(
        symbol="ITC", side="BUY", quantity=50, status="FILLED", purpose="ENTRY",
        reference_price=400.0, fill_price=400.0, filled_at=ist(10, 15), signal_id="SIG-1"))
    fresh = new_executor(repos)
    report = recover_state(fresh, repos, ist(11, 0))
    pos = fresh.open_positions["ITC"]
    assert report.restored == ["ITC"] and pos.quantity == 50 and pos.direction == "LONG"
    assert (pos.stop_loss, pos.target) == (397.6, 404.8)  # rebuilt from the risk settings
    assert repos.positions.get("ITC").status == "OPEN"
    assert report.trades_today == 1


def test_engine_start_prints_what_was_reloaded(repos, settings) -> None:
    open_position(new_executor(repos), "SBIN", 10, 5, 100.0)
    lines: list[str] = []
    ex = new_executor(repos)
    engine = TradingEngine(settings, repos, ScriptedStrategy({}), ex,
                           EventReporter(repos.audit_log, print_fn=lines.append))
    engine.start(ist(11, 0))
    text = "\n".join(lines)
    assert "Restart: reloaded 1 open paper position from MongoDB: SBIN" in text
    assert "LONG SBIN x333 @ 100.00" in text
    assert "1 entry" in text
    assert ex.listener is not None  # listener is back on after recovery


def test_fresh_start_with_empty_database(repos) -> None:
    report = recover_state(new_executor(repos), repos, ist(9, 0))
    assert report.model_dump() == {"restored": [], "stale_closed": [], "fixed": [], "flagged": [],
                                   "trades_today": 0, "realised_pnl_today": 0.0}
