"""Paper executor: next-candle fill rule, exits, P&L after charges, MongoDB records."""

from datetime import datetime, timedelta

import pytest

from autotrade.config import Settings
from autotrade.db.models import Candle, Signal
from autotrade.db.repositories import Repositories
from autotrade.execution.costs import ChargeRates, round_trip_charges
from autotrade.execution.fills import apply_slippage, candle_exit, tick_exit
from autotrade.execution.paper_executor import PaperExecutor
from autotrade.risk.risk_manager import MANUAL_KILL_SWITCH_KEY
from autotrade.timeutils import IST

DAY = (2024, 1, 2)


def ist(hour: int, minute: int, second: int = 0, day: tuple[int, int, int] = DAY) -> datetime:
    return datetime(*day, hour, minute, second, tzinfo=IST)


def candle(symbol: str, hour: int, minute: int, o: float, h: float, l: float, c: float,
           day: tuple[int, int, int] = DAY) -> Candle:
    return Candle(symbol=symbol, timestamp=ist(hour, minute, day=day), open=o, high=h, low=l,
                  close=c, volume=1000)


def signal(symbol: str, hour: int, minute: int, side: str = "LONG", price: float = 100.0,
           day: tuple[int, int, int] = DAY) -> Signal:
    return Signal(symbol=symbol, timestamp=ist(hour, minute, day=day), strategy="test",
                  side=side, price=price, reason="test signal")


@pytest.fixture
def repos(db) -> Repositories:
    return Repositories.from_db(db)


def make_executor(repos: Repositories, **overrides) -> PaperExecutor:
    overrides.setdefault("paper_slippage_pct", 0.0)  # most tests: no slippage, round numbers
    return PaperExecutor(Settings(_env_file=None, **overrides), repos)


@pytest.fixture
def ex(repos) -> PaperExecutor:
    return make_executor(repos)


def open_long_at_100(ex: PaperExecutor, symbol: str = "SBIN") -> None:
    """Signal on the 10:00 candle -> filled at the 10:05 candle's open of 100.
    Size: (1,00,000 / 3) / 100 = 333 shares. SL 99.40, target 101.20."""
    ex.submit_signal(signal(symbol, 10, 0, price=95.0))
    ex.on_candle(candle(symbol, 10, 5, 100, 100.5, 99.8, 100.2))
    assert ex.open_positions[symbol].quantity == 333


# ---------- the timing rule ----------

def test_entry_fills_at_next_candle_open_not_signal_candle(ex, repos) -> None:
    sig = signal("SBIN", 10, 0, price=95.0)  # signal candle closed at 95
    ex.submit_signal(sig)

    # The signal candle itself (and anything earlier) must never fill the entry.
    ex.on_candle(candle("SBIN", 9, 55, 94, 96, 93, 94))
    ex.on_candle(candle("SBIN", 10, 0, 94, 96, 93, 95))
    assert ex.open_positions == {} and "SBIN" in ex.pending_entries

    ex.on_candle(candle("SBIN", 10, 5, 100, 100.5, 99.8, 100.2))
    pos = ex.open_positions["SBIN"]
    assert pos.entry_price == 100.0  # next candle's OPEN, not the signal's 95
    assert pos.entry_time == ist(10, 5)
    assert ex.pending_entries == {}

    stored = repos.paper_orders.collection.find_one({"purpose": "ENTRY"})
    assert stored["fill_price"] == 100.0 and stored["reference_price"] == 100.0
    assert stored["signal_id"] == sig.signal_id and stored["mode"] == "paper"


def test_entry_slippage_moves_price_against_us(repos) -> None:
    ex = make_executor(repos, paper_slippage_pct=0.05)
    ex.submit_signal(signal("SBIN", 10, 0, "LONG"))
    ex.submit_signal(signal("TCS", 10, 0, "SHORT"))
    ex.on_candle(candle("SBIN", 10, 5, 100, 100.3, 99.9, 100))
    ex.on_candle(candle("TCS", 10, 5, 100, 100.1, 99.7, 100))
    assert ex.open_positions["SBIN"].entry_price == 100.05  # buy higher
    assert ex.open_positions["TCS"].entry_price == 99.95  # sell lower


def test_tick_mode_fills_on_first_tick_after_candle_close(ex) -> None:
    ex.submit_signal(signal("SBIN", 10, 0))  # candle 10:00-10:05
    ex.on_tick("SBIN", 101.0, ist(10, 4, 59))
    assert ex.open_positions == {}
    ex.on_tick("SBIN", 102.0, ist(10, 5, 0))
    assert ex.open_positions["SBIN"].entry_price == 102.0


def test_signal_expires_overnight(ex) -> None:
    ex.submit_signal(signal("SBIN", 14, 40))
    ex.on_candle(candle("SBIN", 9, 30, 100, 100.5, 99.8, 100, day=(2024, 1, 3)))
    assert ex.open_positions == {} and ex.pending_entries == {}


def test_duplicate_signal_for_same_symbol_is_ignored(ex) -> None:
    assert ex.submit_signal(signal("SBIN", 10, 0)) is True
    assert ex.submit_signal(signal("SBIN", 10, 0)) is False
    assert ex.submit_signal(signal("TCS", 10, 0)) is True  # other symbols are fine
    open_long_at_100(ex, "INFY")
    assert ex.submit_signal(signal("INFY", 10, 5)) is False  # already open


# ---------- exits in candle mode ----------

def test_same_candle_stop_and_target_assumes_stop_loss(ex) -> None:
    open_long_at_100(ex)
    closed = ex.on_candle(candle("SBIN", 10, 10, 100, 102, 99, 101.5))  # touches 99.4 AND 101.2
    assert len(closed) == 1
    trade = closed[0]
    assert trade.exit_reason == "STOP_LOSS" and trade.exit_price == 99.4
    assert trade.gross_pnl == pytest.approx(-199.8)  # (99.4 - 100) x 333


def test_same_candle_short_also_assumes_stop_loss(ex) -> None:
    ex.submit_signal(signal("SBIN", 10, 0, "SHORT"))
    ex.on_candle(candle("SBIN", 10, 5, 100, 100.2, 99.5, 100))  # SL 100.6, target 98.8
    trade = ex.on_candle(candle("SBIN", 10, 10, 100, 101, 98, 99))[0]
    assert trade.exit_reason == "STOP_LOSS" and trade.exit_price == 100.6
    assert trade.gross_pnl == pytest.approx(-199.8)


def test_target_hit(ex) -> None:
    open_long_at_100(ex)
    trade = ex.on_candle(candle("SBIN", 10, 10, 100.5, 101.5, 100.1, 101))[0]
    assert trade.exit_reason == "TARGET" and trade.exit_price == 101.2


def test_gap_through_stop_loss_exits_at_open(ex) -> None:
    open_long_at_100(ex)
    trade = ex.on_candle(candle("SBIN", 10, 10, 98.5, 99, 98, 98.8))[0]
    assert trade.exit_reason == "STOP_LOSS" and trade.exit_price == 98.5  # worse than 99.4


def test_no_exit_while_price_inside_range(ex) -> None:
    open_long_at_100(ex)
    assert ex.on_candle(candle("SBIN", 10, 10, 100, 101, 99.5, 100.5)) == []
    assert "SBIN" in ex.open_positions


# ---------- exits in tick mode ----------

def test_tick_mode_checks_every_tick(ex) -> None:
    ex.submit_signal(signal("SBIN", 10, 0))
    ex.on_tick("SBIN", 100.0, ist(10, 5))  # entry: SL 99.4, target 101.2
    assert ex.on_tick("SBIN", 99.5, ist(10, 6)) == []
    assert ex.on_tick("SBIN", 101.1, ist(10, 7)) == []
    trade = ex.on_tick("SBIN", 101.25, ist(10, 8))[0]
    assert trade.exit_reason == "TARGET" and trade.exit_price == 101.25


def test_pure_exit_rules() -> None:
    assert candle_exit("LONG", 99, 102, 100, 101, 99.5) is None
    assert tick_exit("LONG", 99, 102, 99).reason == "STOP_LOSS"
    assert tick_exit("SHORT", 101, 98, 97.9).reason == "TARGET"
    assert apply_slippage(200, "SELL", 0.1) == 199.8


# ---------- P&L after charges, and what is saved ----------

def test_pnl_after_charges_and_saved_records(ex, repos) -> None:
    open_long_at_100(ex)
    trade = ex.on_candle(candle("SBIN", 10, 10, 100.5, 101.5, 100.1, 101))[0]

    expected = round_trip_charges(333, buy_price=100, sell_price=101.2,
                                  rates=ChargeRates.from_settings(ex.settings))
    assert trade.gross_pnl == pytest.approx(399.6)  # 1.2 x 333
    assert trade.charges == round(expected.total, 2)
    assert trade.net_pnl == pytest.approx(trade.gross_pnl - trade.charges)
    assert trade.net_pnl < trade.gross_pnl
    assert trade.charges_breakdown["total"] == trade.charges

    orders = list(repos.paper_orders.collection.find({}, {"_id": 0}))
    assert [(o["purpose"], o["side"], o["status"], o["mode"]) for o in orders] == [
        ("ENTRY", "BUY", "FILLED", "paper"), ("EXIT", "SELL", "FILLED", "paper")]
    assert sum(o["charges"] for o in orders) == pytest.approx(trade.charges, abs=0.011)

    saved = repos.paper_trades.find_for_order(trade.entry_order_id)
    assert saved == [trade] and saved[0].mode == "paper"

    position = repos.positions.get("SBIN")
    assert position.status == "CLOSED" and position.quantity == 0
    assert position.realized_pnl == trade.net_pnl and position.mode == "paper"
    assert ex.realised_pnl_today == pytest.approx(trade.net_pnl)


def test_open_position_saved_while_open(ex, repos) -> None:
    open_long_at_100(ex)
    position = repos.positions.get("SBIN")
    assert position.status == "OPEN" and position.quantity == 333
    assert (position.stop_loss, position.target) == (99.4, 101.2)


def test_short_position_quantity_is_negative(ex, repos) -> None:
    ex.submit_signal(signal("SBIN", 10, 0, "SHORT"))
    ex.on_candle(candle("SBIN", 10, 5, 100, 100.2, 99.5, 100))
    assert repos.positions.get("SBIN").quantity == -333


# ---------- risk rules inside the executor ----------

def test_square_off_at_1515(ex) -> None:
    open_long_at_100(ex, "SBIN")
    open_long_at_100(ex, "TCS")
    ex.on_candle(candle("TCS", 15, 10, 100.1, 100.3, 100, 100.3))
    closed = ex.on_candle(candle("SBIN", 15, 15, 100.4, 100.5, 100.3, 100.4))
    assert {t.symbol: (t.exit_reason, t.exit_price) for t in closed} == {
        "SBIN": ("SQUARE_OFF", 100.4),  # at the 15:15 open
        "TCS": ("SQUARE_OFF", 100.3),  # at its latest price
    }
    assert ex.open_positions == {}


def test_entry_rejected_outside_window(ex) -> None:
    ex.submit_signal(signal("SBIN", 9, 20))
    ex.on_candle(candle("SBIN", 9, 25, 100, 100.5, 99.8, 100))  # 09:25 < 09:30
    assert ex.open_positions == {}


def test_max_open_positions_in_executor(ex) -> None:
    for sym in ("A", "B", "C", "D"):
        ex.submit_signal(signal(sym, 10, 0))
    for sym in ("A", "B", "C", "D"):
        ex.on_candle(candle(sym, 10, 5, 100, 100.5, 99.8, 100))
    assert set(ex.open_positions) == {"A", "B", "C"}


def test_quantity_zero_trade_skipped(ex, repos) -> None:
    ex.submit_signal(signal("MRF", 10, 0, price=50_000))
    ex.on_candle(candle("MRF", 10, 5, 50_000, 50_100, 49_900, 50_000))
    assert ex.open_positions == {}
    assert repos.paper_orders.count() == 0
    assert "quantity is 0" in repos.audit_log.recent(event="risk_rejected")[0].details["reason"]


def test_auto_kill_switch_squares_off_and_blocks(repos) -> None:
    # Limit Rs 300: the entry's worst case (stop 0.6 x 333 = Rs 199.80 + charges + slippage,
    # about Rs 280) is inside it, so the pre-entry check lets the trade in.
    ex = make_executor(repos, daily_loss_limit_pct=0.3)
    open_long_at_100(ex)
    # Gaps down to open at 99.0: unrealised = -1.0 x 333 = -333 -> the switch fires at the open,
    # before the stop-loss is looked at.
    closed = ex.on_candle(candle("SBIN", 10, 10, 99.0, 99.2, 98.9, 99.1))
    assert [(t.exit_reason, t.exit_price) for t in closed] == [("KILL_SWITCH", 99.0)]

    ex.submit_signal(signal("TCS", 10, 10))
    ex.on_candle(candle("TCS", 10, 15, 100, 100.5, 99.8, 100))
    assert ex.open_positions == {}


def test_manual_kill_switch_squares_off_and_blocks(ex, repos) -> None:
    open_long_at_100(ex)
    ex.submit_signal(signal("TCS", 10, 5))
    repos.system_state.set(MANUAL_KILL_SWITCH_KEY, True)
    closed = ex.on_candle(candle("SBIN", 10, 10, 100.1, 100.2, 100, 100.1))
    assert [(t.symbol, t.exit_reason) for t in closed] == [("SBIN", "KILL_SWITCH")]
    ex.on_candle(candle("TCS", 10, 10, 100, 100.5, 99.8, 100))
    assert ex.open_positions == {} and ex.pending_entries == {}


def test_daily_counters_reload_from_mongodb(repos) -> None:
    first = make_executor(repos, max_trades_per_day=1)
    open_long_at_100(first)
    first.on_candle(candle("SBIN", 10, 10, 100.5, 101.5, 100.1, 101))  # closed at target

    restarted = make_executor(repos, max_trades_per_day=1)
    restarted.submit_signal(signal("TCS", 11, 0))
    restarted.on_candle(candle("TCS", 11, 5, 100, 100.5, 99.8, 100))
    assert restarted.trades_today == 1
    assert restarted.realised_pnl_today > 0
    assert restarted.open_positions == {}  # max 1 trade per day already used


def test_trades_never_use_signal_candle_timestamp(ex) -> None:
    open_long_at_100(ex)
    trade = ex.on_candle(candle("SBIN", 10, 10, 100.5, 101.5, 100.1, 101))[0]
    assert trade.entry_time == ist(10, 5) > ist(10, 0)
    assert trade.exit_time == ist(10, 10) + timedelta(minutes=5)
