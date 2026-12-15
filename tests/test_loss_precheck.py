"""Pre-entry worst-case daily loss check: the numbers, options_c, equity, and options_c3 (skips it).

The 10 Dec 2026 case: options_c had already lost Rs 238.98 (after charges). A new
1-lot trade at ~150 premium risks Rs 250 at its stop + ~Rs 73 charges + ~Rs 55
slippage = ~Rs 380. 238.98 + 380 = ~619, more than the Rs 500 daily max loss,
so the new trade must be SKIPPED with skip category "daily_loss_precheck".
"""

from datetime import date

import pytest

from autotrade.db.models import OPTIONS_C3_TRACK, OPTIONS_TRACK, PaperTrade
from autotrade.db.repositories import Repositories
from autotrade.execution.costs import ChargeRates
from autotrade.journal.skip_codes import skip_code
from autotrade.options.executor import options_charge_rates
from autotrade.options.profiles import OPTIONS_C3
from autotrade.risk.loss_precheck import worst_case_check
from tests.live_fakes import ist
from tests.options_fakes import OptRig, index_msg, opt_msg, options_settings
from tests.test_paper_executor import candle, make_executor, signal

DEC_10 = date(2026, 12, 10)  # Thursday; options expiry 15 Dec
LONG = ("LONG", {"cross": True})


@pytest.fixture
def repos(db) -> Repositories:
    return Repositories.from_db(db)


def booked_loss(repos: Repositories, track: str, net: float, day: date = DEC_10) -> None:
    """A trade closed earlier today (what the track reloads at start-up)."""
    repos.paper_trades.insert(PaperTrade(
        symbol="NIFTY15DEC2624000CE", direction="LONG", quantity=75, entry_order_id="E1",
        exit_order_id="X1", entry_time=ist(9, 40, day=day), entry_price=120.0,
        exit_time=ist(9, 55, day=day), exit_price=118.0, exit_reason="STOP_LOSS", stop_loss=116.67,
        target=128.33, gross_pnl=round(net + 60, 2), charges=60.0, net_pnl=net, track=track))


def signal_and_tick(rig: OptRig, day: date = DEC_10, ltp: float = 150.0, ask: float = 150.2):
    rig.track.strategy.script[ist(10, 0, day=day)] = LONG
    rig.futures_candle(ist(10, 0, day=day))
    rig.send(index_msg(24010, ist(10, 5, 1, day=day)))
    ce = rig.option(24000, "CE")
    rig.send(opt_msg(ce.token, ltp, ist(10, 5, 2, day=day), ltp - 0.2, ask))
    return ce


# ---------------------------------------------------------------- the numbers

def test_worst_case_numbers_for_the_10_dec_trade() -> None:
    settings = options_settings()
    # Entry 150.20 x 75; stop 250/75 = 3.33 below -> 146.87 (as the executor rounds it).
    check = worst_case_check("LONG", 150.2, 146.87, 75, -238.98, 500.0,
                             options_charge_rates(settings), settings.options_slippage_pct)
    assert check.stop_loss_rupees == 249.75
    assert 70 < check.charges < 76  # Rs 20 + Rs 20 brokerage, STT on the sell, exchange, GST, stamp
    assert check.slippage == round(146.87 * 75 * 0.5 / 100, 2) == 55.08
    assert 375 < check.worst_case < 385  # "~Rs 380"
    assert check.loss_if_stopped == round(238.98 + check.worst_case, 2)
    assert check.blocked
    text = check.reason()
    assert "Rs -238.98" in text and f"Rs {check.worst_case:,.2f}" in text and "Rs 500.00" in text
    assert skip_code(text) == "daily_loss_precheck"


def test_no_earlier_loss_the_same_trade_is_allowed() -> None:
    settings = options_settings()
    check = worst_case_check("LONG", 150.2, 146.87, 75, 0.0, 500.0,
                             options_charge_rates(settings), settings.options_slippage_pct)
    assert not check.blocked


def test_exactly_at_the_limit_is_allowed_one_paisa_over_is_blocked() -> None:
    free = ChargeRates(brokerage_pct=0, brokerage_max_per_order=0, brokerage_min_per_order=0,
                       stt_sell_pct=0, exchange_txn_pct=0, sebi_fee_per_crore=0,
                       stamp_duty_buy_pct=0, gst_pct=0)
    assert not worst_case_check("LONG", 100, 99, 100, -400, 500, free, 0).blocked  # 400 + 100 = 500
    assert worst_case_check("LONG", 100, 99, 100, -400.01, 500, free, 0).blocked


def test_short_trade_stop_is_above_the_entry() -> None:
    free = ChargeRates(brokerage_pct=0, brokerage_max_per_order=0, brokerage_min_per_order=0,
                       stt_sell_pct=0, exchange_txn_pct=0, sebi_fee_per_crore=0,
                       stamp_duty_buy_pct=0, gst_pct=0)
    check = worst_case_check("SHORT", 100, 100.6, 10, 0, 500, free, 1.0)
    assert check.stop_loss_rupees == 6.0 and check.slippage == round(100.6 * 10 / 100, 2)


def test_profit_earlier_today_leaves_more_room() -> None:
    settings = options_settings()
    check = worst_case_check("LONG", 150.2, 146.87, 75, +300.0, 500.0,
                             options_charge_rates(settings), settings.options_slippage_pct)
    assert not check.blocked


# ---------------------------------------------------------------- options_c: the 10 Dec case

def test_10_dec_options_c_trade_is_skipped_after_a_238_98_loss(repos) -> None:
    booked_loss(repos, OPTIONS_TRACK, -238.98)
    rig = OptRig(repos, day=DEC_10)
    assert rig.track.executor.realised_pnl_today == -238.98
    signal_and_tick(rig)

    assert rig.track.executor.position is None
    assert repos.paper_orders.count({"track": OPTIONS_TRACK}) == 0
    skipped = [line for line in rig.lines if "SKIPPED" in line]
    assert len(skipped) == 1
    line = skipped[0]
    assert "daily loss pre-check" in line and "Rs -238.98" in line and "Rs 500.00" in line
    assert "worst case of this trade Rs 3" in line  # ~Rs 380
    saved = repos.signals.collection.find_one({"track": OPTIONS_TRACK})
    assert saved["outcome"] == "SKIPPED" and saved["skip_code"] == "daily_loss_precheck"
    assert "Rs -238.98" in saved["skip_reason"]


def test_10_dec_same_trade_without_the_earlier_loss_is_entered(repos) -> None:
    rig = OptRig(repos, day=DEC_10)
    signal_and_tick(rig)
    assert rig.track.executor.position is not None
    assert rig.track.executor.position.stop_loss == 146.87


def test_options_c3_has_no_stop_and_skips_the_precheck(repos) -> None:
    booked_loss(repos, OPTIONS_C3_TRACK, -5000.0)  # far beyond any limit options_c has
    rig = OptRig(repos, day=DEC_10, profile=OPTIONS_C3,
                 settings=options_settings(options_c3_enabled=True))
    assert rig.track.executor.realised_pnl_today == -5000.0
    signal_and_tick(rig)
    pos = rig.track.executor.position
    assert pos is not None and pos.stop_loss is None and pos.target is None
    assert not any("pre-check" in line for line in rig.lines)


def test_options_c_loss_does_not_count_for_options_c3(repos) -> None:
    booked_loss(repos, OPTIONS_TRACK, -499.0)
    c3 = OptRig(repos, day=DEC_10, profile=OPTIONS_C3)
    assert c3.track.executor.realised_pnl_today == 0.0
    c = OptRig(repos, day=DEC_10)
    assert c.track.executor.realised_pnl_today == -499.0


# ---------------------------------------------------------------- equity track

def test_equity_entry_is_skipped_when_its_stop_would_break_the_daily_limit(repos) -> None:
    # Capital Rs 1,00,000, limit 2% = Rs 2,000. Entry at 100: 333 shares, stop 99.40 ->
    # Rs 199.80 at the stop + charges. After an Rs 1,900 loss that is too much.
    ex = make_executor(repos)
    events = []
    ex.listener = lambda kind, data: events.append((kind, data))
    ex.start_day(ist(9, 15, day=date(2024, 1, 2)))
    ex.realised_pnl_today = -1900.0
    ex.submit_signal(signal("SBIN", 10, 0, price=95.0))
    ex.on_candle(candle("SBIN", 10, 5, 100, 100.5, 99.8, 100.2))
    assert ex.open_positions == {}
    assert repos.paper_orders.count() == 0
    [(kind, data)] = events
    assert kind == "skipped" and skip_code(data["reason"]) == "daily_loss_precheck"
    assert "Rs -1,900.00" in data["reason"] and "Rs 2,000.00" in data["reason"]
    assert "stop Rs 199.80" in data["reason"]


def test_equity_entry_allowed_when_the_worst_case_fits(repos) -> None:
    ex = make_executor(repos)
    ex.start_day(ist(9, 15, day=date(2024, 1, 2)))
    ex.realised_pnl_today = -1500.0  # 1500 + ~Rs 240 worst case < 2000
    ex.submit_signal(signal("SBIN", 10, 0, price=95.0))
    ex.on_candle(candle("SBIN", 10, 5, 100, 100.5, 99.8, 100.2))
    assert "SBIN" in ex.open_positions


# ---------------------------------------------------------------- open positions count too (15 Dec 2026)

DEC_15 = (2026, 12, 15)
STOCKS = ("SBIN", "INFY", "TCS", "ITC", "LT", "BEL")


def dec_15_executor(repos, **overrides):
    """The server's settings on 15 Dec: Rs 20,000 capital, 2% limit = Rs 400, 0.5% slippage."""
    return make_executor(repos, **{"paper_capital": 20_000, "paper_slippage_pct": 0.5, **overrides})


def enter(ex, symbol: str, minute: int, price: float = 100.0, hour: int = 10) -> bool:
    ex.submit_signal(signal(symbol, hour, minute, day=DEC_15))
    ex.on_candle(candle(symbol, hour, minute + 5, price, price, price, price, day=DEC_15))
    return symbol in ex.open_positions


def stop_out(ex, symbol: str, hour: int, minute: int) -> None:
    """The next candle just touches the stop-loss."""
    stop = ex.open_positions[symbol].stop_loss
    ex.on_candle(candle(symbol, hour, minute, 100, 100, stop, stop, day=DEC_15))


def test_open_positions_add_to_the_possible_loss() -> None:
    free = ChargeRates(**{name: 0.0 for name in ChargeRates.model_fields})
    alone = worst_case_check("LONG", 100, 99, 80, -100, 400, free, 0)
    assert alone.loss_if_stopped == 180 and not alone.blocked
    fits = worst_case_check("LONG", 100, 99, 80, -100, 400, free, 0, open_risk=220, open_positions=3)
    assert fits.loss_if_stopped == 400 and not fits.blocked  # exactly the limit is allowed
    over = worst_case_check("LONG", 100, 99, 80, -100, 400, free, 0, open_risk=220.01, open_positions=3)
    assert over.blocked
    assert "worst case of 3 open position(s) Rs 220.01" in over.reason()
    assert skip_code(over.reason()) == "daily_loss_precheck"


def test_15_dec_third_open_position_is_skipped(repos) -> None:
    """Two trades already lost; with two more open, a third open position could break Rs 400."""
    ex, skipped = dec_15_executor(repos), []
    ex.listener = lambda kind, data: skipped.append(data["reason"]) if kind == "skipped" else None
    for i, symbol in enumerate(STOCKS[:2]):
        assert enter(ex, symbol, 5 * i)
        stop_out(ex, symbol, 10, 10 + 5 * i)
    assert -190 < ex.realised_pnl_today < -170  # about Rs -90 each

    assert enter(ex, STOCKS[2], 0, hour=11)
    one = ex.open_risk()
    assert enter(ex, STOCKS[3], 5, hour=11)
    assert -ex.realised_pnl_today + one < 400  # checked alone (the old rule) the third one looks fine ...
    assert not enter(ex, STOCKS[4], 10, hour=11)  # ... but not together with the two open ones
    [reason] = skipped
    assert "2 open position(s)" in reason and skip_code(reason) == "daily_loss_precheck"

    stop_out(ex, STOCKS[2], 11, 30)
    stop_out(ex, STOCKS[3], 11, 35)
    assert -400 <= ex.realised_pnl_today < -340  # every stop hit: still inside the limit (15 Dec: -502.11)


def test_three_open_positions_block_a_fourth_that_no_longer_fits(repos) -> None:
    ex, reasons = dec_15_executor(repos, max_open_positions=4, daily_loss_limit_pct=1.2), []  # Rs 240
    ex.listener = lambda kind, data: reasons.append(data["reason"]) if kind == "skipped" else None
    for i, symbol in enumerate(STOCKS[:3]):
        assert enter(ex, symbol, 5 * i)
    assert ex.realised_pnl_today == 0 and 180 < ex.open_risk() < 240
    assert not enter(ex, STOCKS[3], 15)
    assert "3 open position(s)" in reasons[0] and skip_code(reasons[0]) == "daily_loss_precheck"
    for i, symbol in enumerate(STOCKS[:3]):  # all three stops hit: still inside the limit
        stop_out(ex, symbol, 10, 30 + 5 * i)
    assert ex.realised_pnl_today >= -240


def test_open_risk_is_what_the_position_really_loses_at_its_stop(repos) -> None:
    ex = dec_15_executor(repos)
    enter(ex, "SBIN", 0)
    expected = ex.open_risk()
    stop_out(ex, "SBIN", 10, 30)
    assert ex.realised_pnl_today == pytest.approx(-expected, abs=0.5)
    assert ex.open_risk() == 0


def test_open_risk_counts_positions_reloaded_after_a_restart(repos) -> None:
    ex = dec_15_executor(repos)
    enter(ex, "SBIN", 0)
    again = dec_15_executor(repos)
    again.restore_position(ex.open_positions["SBIN"])
    assert again.open_risk() == ex.open_risk() > 0


def test_oversized_reloaded_position_alone_blocks_new_entries(repos) -> None:
    """60 shares with a Rs 10 stop risk Rs 600: more than the Rs 400 limit on their own."""
    ex = dec_15_executor(repos)
    enter(ex, "SBIN", 0)
    big = ex.open_positions["SBIN"].model_copy(update={"symbol": "BIG", "quantity": 60, "stop_loss": 90.0})
    again = dec_15_executor(repos)
    again.restore_position(big)
    assert again.open_risk() > 600 and not enter(again, "TCS", 5)


def test_options_risk_is_separate_per_track(repos) -> None:
    """Equity positions never use up an options track's limit (each track has its own)."""
    enter(dec_15_executor(repos), "SBIN", 0)
    rig = OptRig(repos, day=DEC_10)
    signal_and_tick(rig)
    assert rig.track.executor.position is not None


def test_skip_code_comes_before_the_plain_daily_loss_code() -> None:
    assert skip_code("daily loss pre-check: realised today ...") == "daily_loss_precheck"
    assert skip_code("daily loss limit of Rs 2,000.00 reached") == "DAILY_LOSS"
    assert skip_code("options daily max loss Rs 500.00 reached") == "DAILY_LOSS"

