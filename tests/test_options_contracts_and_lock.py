"""Options track: contract choice from the scrip master, quotes, and the ORDER LOCK."""

import inspect
from datetime import date

import pytest

from autotrade.db.models import OPTIONS_TRACK, Signal
from autotrade.db.repositories import Repositories
from autotrade.errors import LiveTradingDisabledError
from autotrade.options.contracts import (OptionsSetupError, build_universe, choose_future,
                                         trading_days_after)
from autotrade.options.executor import (ALLOWED_ACTIONS, OptionsOrderLockError, OptionsPaperExecutor)
from autotrade.options.quotes import best_bid_ask, parse_message
from tests.live_fakes import DAY, ist
from tests.options_fakes import (FUT_DEC, FUT_JAN, INDEX_TOKEN, opt_msg, option_token, options_settings,
                                 scrip_rows)


# ---------------------------------------------------------------- scrip master

def test_universe_from_scrip_master() -> None:
    u = build_universe(scrip_rows(), DAY)  # Wednesday 9 Dec 2026
    assert u.index.token == INDEX_TOKEN and u.index.exchange == "NSE"
    assert u.future.token == FUT_DEC and u.future.trading_symbol == "NIFTY29DEC26FUT"
    assert u.expiry == date(2026, 12, 15)  # nearest weekly expiry (8 Dec is already past)
    assert u.lot_size == 75 and u.strike_step == 50
    assert {o.expiry for o in u.options} == {date(2026, 12, 15)}
    assert all(o.trading_symbol.startswith("NIFTY") for o in u.options)  # BANKNIFTY ignored
    ce = u.contract(24000, "CE")
    assert ce.token == option_token(date(2026, 12, 15), 24000, "CE") and ce.strike == 24000


def test_lot_size_is_read_not_hardcoded() -> None:
    assert build_universe(scrip_rows(lot_size=65), DAY).lot_size == 65


def test_on_expiry_day_the_next_expiry_is_used() -> None:
    assert build_universe(scrip_rows(), date(2026, 12, 15)).expiry == date(2026, 12, 22)
    assert build_universe(scrip_rows(), date(2026, 12, 14)).expiry == date(2026, 12, 15)


def test_futures_roll_two_trading_days_before_expiry() -> None:
    # Dec future expires Tue 29 Dec 2026.
    assert build_universe(scrip_rows(), date(2026, 12, 23)).future.token == FUT_DEC  # 4 days left
    assert build_universe(scrip_rows(), date(2026, 12, 24)).future.token == FUT_DEC  # 3 days left
    assert build_universe(scrip_rows(), date(2026, 12, 28)).future.token == FUT_JAN  # 1 day left
    # With 25 Dec as a holiday only 2 trading days are left on the 24th -> roll.
    u = build_universe(scrip_rows(), date(2026, 12, 24), holidays={date(2026, 12, 25)})
    assert u.future.token == FUT_JAN


def test_trading_days_after_skips_weekends_and_holidays() -> None:
    assert trading_days_after(date(2026, 12, 24), date(2026, 12, 29)) == 3
    assert trading_days_after(date(2026, 12, 24), date(2026, 12, 29), {date(2026, 12, 25)}) == 2


def test_no_future_far_enough_raises() -> None:
    u = build_universe(scrip_rows(), DAY)
    with pytest.raises(OptionsSetupError):
        choose_future([u.future], date(2026, 12, 28), roll_days=2)


def test_missing_index_raises() -> None:
    rows = [r for r in scrip_rows() if r["token"] != INDEX_TOKEN]
    with pytest.raises(OptionsSetupError, match="index not found"):
        build_universe(rows, DAY)


@pytest.mark.parametrize("spot, atm", [(24010, 24000), (24024.9, 24000), (24026, 24050),
                                       (24025, 24000), (23100, 23500), (99999, 24500)])
def test_atm_strike_is_nearest_listed_strike(spot, atm) -> None:
    assert build_universe(scrip_rows(), DAY).atm_strike(spot) == atm


def test_strikes_around_atm() -> None:
    u = build_universe(scrip_rows(), DAY)
    chosen = u.strikes_around(24000, 3)
    assert sorted({o.strike for o in chosen}) == [23850, 23900, 23950, 24000, 24050, 24100, 24150]
    assert len(chosen) == 14  # CE and PE


# ---------------------------------------------------------------- quotes

def test_depth_bid_ask_despite_swapped_sdk_names() -> None:
    q = parse_message(opt_msg("123", 101.0, ist(10, 0), bid=100.5, ask=101.5))
    assert (q.bid, q.ask, q.ltp, q.exchange_type) == (100.5, 101.5, 101.0, 2)


def test_crossed_or_missing_depth_is_ignored() -> None:
    assert best_bid_ask({"best_5_buy_data": [{"price": 10000}], "best_5_sell_data": [{"price": 10000}]}) \
        == (None, None)
    q = parse_message(opt_msg("123", 101.0, ist(10, 0)))
    assert (q.bid, q.ask) == (None, None)


# ---------------------------------------------------------------- order lock

@pytest.fixture
def executor(db) -> OptionsPaperExecutor:
    return OptionsPaperExecutor(options_settings(), Repositories.from_db(db))


@pytest.fixture
def ce():
    return build_universe(scrip_rows(), DAY).contract(24000, "CE")


def _signal() -> Signal:
    return Signal(symbol="NIFTY29DEC26FUT", timestamp=ist(10, 0), strategy="t", side="LONG",
                  price=24000, reason="t", track=OPTIONS_TRACK)


def test_sell_without_position_is_rejected(executor, ce) -> None:
    with pytest.raises(OptionsOrderLockError, match="no matching open long position"):
        executor.sell_to_close(ce.trading_symbol, 100, 100, ist(10, 5), "TEST", "ltp")
    assert executor.repos.paper_orders.count() == 0


def test_sell_of_a_different_contract_is_rejected(executor, ce) -> None:
    executor.buy_to_open(ce, 100, 100.5, ist(10, 5), _signal(), "best ask")
    other = build_universe(scrip_rows(), DAY).contract(24000, "PE")
    with pytest.raises(OptionsOrderLockError):
        executor.sell_to_close(other.trading_symbol, 100, 100, ist(10, 6), "TEST", "ltp")


def test_order_lock_is_a_safety_error() -> None:
    assert issubclass(OptionsOrderLockError, LiveTradingDisabledError)


def test_quantity_is_always_exactly_one_lot(executor, ce) -> None:
    pos = executor.buy_to_open(ce, 100, 100.5, ist(10, 5), _signal(), "best ask")
    assert pos.quantity == ce.lot_size == 75
    trade = executor.sell_to_close(ce.trading_symbol, 110, 109.5, ist(10, 20), "TARGET", "best bid")
    assert trade.quantity == 75
    orders = list(executor.repos.paper_orders.collection.find({}))
    assert [o["quantity"] for o in orders] == [75, 75]
    # No order method even accepts a quantity.
    for method in (executor.buy_to_open, executor.sell_to_close):
        assert "quantity" not in inspect.signature(method).parameters
        assert "lots" not in inspect.signature(method).parameters


def test_max_one_open_position(executor, ce) -> None:
    executor.buy_to_open(ce, 100, 100.5, ist(10, 5), _signal(), "best ask")
    pe = build_universe(scrip_rows(), DAY).contract(24000, "PE")
    with pytest.raises(OptionsOrderLockError, match="max 1 open"):
        executor.buy_to_open(pe, 90, 90.5, ist(10, 6), _signal(), "best ask")


def test_fills_record_track_planned_actual_and_slippage(executor, ce) -> None:
    executor.buy_to_open(ce, 100.0, 100.6, ist(10, 5), _signal(), "best ask")
    trade = executor.sell_to_close(ce.trading_symbol, 104.0, 103.7, ist(10, 30), "TARGET", "best bid")
    buy, sell = executor.repos.paper_orders.collection.find({}).sort("filled_at", 1)
    assert buy["track"] == sell["track"] == trade.track == OPTIONS_TRACK
    assert (buy["reference_price"], buy["fill_price"], buy["slippage"]) == (100.0, 100.6, 0.6)
    assert (sell["reference_price"], sell["fill_price"], sell["slippage"]) == (104.0, 103.7, -0.3)
    assert buy["details"]["action"] == "BUY_TO_OPEN" and sell["details"]["action"] == "SELL_TO_CLOSE"
    assert buy["details"]["fill_source"] == "best ask" and buy["details"]["strike"] == 24000
    assert trade.gross_pnl == round((103.7 - 100.6) * 75, 2)
    # Charges: flat Rs 20 brokerage per order + taxes, all included in net P&L.
    assert trade.charges_breakdown["brokerage"] == 40.0
    assert trade.net_pnl == round(trade.gross_pnl - trade.charges, 2)


def test_stop_and_target_from_rupees_per_lot(executor, ce) -> None:
    pos = executor.buy_to_open(ce, 100.0, 100.0, ist(10, 5), _signal(), "ltp")
    assert pos.stop_loss == round(100 - 250 / 75, 2)  # Rs 250 per lot
    assert pos.target == round(100 + 2.5 * 250 / 75, 2)  # 2.5 x the stop


def test_only_two_order_actions_exist() -> None:
    assert ALLOWED_ACTIONS == ("BUY_TO_OPEN", "SELL_TO_CLOSE")
    public = {n for n, _ in inspect.getmembers(OptionsPaperExecutor, inspect.isfunction)
              if not n.startswith("_")}
    order_like = {n for n in public if any(w in n for w in ("buy", "sell", "order", "write", "short"))}
    assert order_like == {"buy_to_open", "sell_to_close"}


def test_options_executor_refuses_non_paper_mode(db) -> None:
    settings = options_settings()
    object.__setattr__(settings, "execution_mode", "live")
    with pytest.raises(LiveTradingDisabledError):
        OptionsPaperExecutor(settings, Repositories.from_db(db))
