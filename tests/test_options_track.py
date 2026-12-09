"""Options track behaviour: signal -> CALL/PUT, fills, every exit rule on ticks, risk limits.

Day: Wednesday 9 Dec 2026, options expiry 15 Dec, lot size 75, strikes every 50.
Default numbers: stop Rs 250/lot (= 3.33 premium), target 2.5x, time stop 45 min,
daily max loss Rs 500, entries 09:30-14:00, forced exit 15:15.
"""

from datetime import timedelta

import pytest

from autotrade.db.guard import DbGuard
from autotrade.db.models import OPTIONS_TRACK
from autotrade.db.repositories import Repositories
from autotrade.risk.risk_manager import MANUAL_KILL_SWITCH_KEY
from tests.db_fakes import Outage, flaky_ping, make_flaky_repos
from tests.live_fakes import ist
from tests.options_fakes import OptRig, index_msg, opt_msg, options_settings

LONG = ("LONG", {"cross": True})
SHORT = ("SHORT", {"short_cross": True})


@pytest.fixture
def repos(db) -> Repositories:
    return Repositories.from_db(db)


def enter(rig: OptRig, start, side=LONG, spot=24010.0, ltp=100.0, bid=99.8, ask=100.2,
          kind=None):
    """Signal on the futures candle starting at `start`, then fill on the next option tick."""
    rig.track.strategy.script[start] = side
    rig.futures_candle(start)
    end = start + timedelta(minutes=5)
    rig.send(index_msg(spot, end + timedelta(seconds=1)))
    kind = kind or ("CE" if side[0] == "LONG" else "PE")
    contract = rig.option(rig.universe.atm_strike(spot), kind)
    rig.send(opt_msg(contract.token, ltp, end + timedelta(seconds=2), bid, ask))
    return contract


def trades(repos):
    return repos.paper_trades.find_between(ist(0, 0), ist(23, 59), track=OPTIONS_TRACK)


# ---------------------------------------------------------------- signal -> option

def test_long_signal_buys_atm_call_at_best_ask(repos) -> None:
    rig = OptRig(repos)
    contract = enter(rig, ist(10, 0), LONG, spot=24010)
    pos = rig.track.executor.position
    assert pos.contract == contract and contract.option_type == "CE" and contract.strike == 24000
    assert pos.entry_price == 100.2 and pos.planned_entry_price == 100.0  # ask vs LTP
    assert pos.entry_time == ist(10, 5, 2)  # first option tick after the 10:05 close
    assert "ENTRY    PAPER BUY" in rig.text and "best ask" in rig.text
    signal = repos.signals.collection.find_one({})
    assert signal["track"] == OPTIONS_TRACK and signal["side"] == "LONG"


def test_short_signal_buys_atm_put(repos) -> None:
    rig = OptRig(repos)
    contract = enter(rig, ist(10, 0), SHORT, spot=23987)
    assert rig.track.executor.position.contract == contract
    assert (contract.option_type, contract.strike) == ("PE", 24000)


def test_short_signals_exist_only_in_the_options_track(repos) -> None:
    from autotrade.options.track import options_strategy
    from autotrade.strategy.ema_vwap_rsi import EmaVwapRsiStrategy

    settings = options_settings()
    assert options_strategy(settings).config.allow_short is True
    assert EmaVwapRsiStrategy.from_settings(settings).config.allow_short is False  # equity unchanged
    assert settings.allow_short is False


def test_atm_is_chosen_at_the_fill_moment(repos) -> None:
    rig = OptRig(repos)
    rig.track.strategy.script[ist(10, 0)] = LONG
    rig.send(index_msg(23880, ist(10, 4, 50)))  # spot when the signal candle closes
    rig.futures_candle(ist(10, 0))
    rig.send(index_msg(24062, ist(10, 5, 5)))  # spot moved before the first option tick
    c = rig.option(24050, "CE")
    rig.send(opt_msg(c.token, 90.0, ist(10, 5, 6), 89.9, 90.1))
    assert rig.track.executor.position.contract.strike == 24050


def test_entry_never_uses_an_option_tick_from_before_the_candle_close(repos) -> None:
    rig = OptRig(repos)
    c = rig.option(24000, "CE")
    rig.track.strategy.script[ist(10, 0)] = LONG
    rig.send(index_msg(24010, ist(10, 4)), opt_msg(c.token, 95.0, ist(10, 4, 30), 94.9, 95.1))
    rig.futures_candle(ist(10, 0))
    assert rig.track.executor.position is None  # the 10:04:30 quote is too early
    rig.send(index_msg(24010, ist(10, 5, 7)), opt_msg(c.token, 97.0, ist(10, 5, 8), 96.9, 97.1))
    assert rig.track.executor.position.entry_price == 97.1


def test_without_depth_ltp_plus_slippage_is_used(repos) -> None:
    rig = OptRig(repos)
    enter(rig, ist(10, 0), LONG, ltp=100.0, bid=None, ask=None)
    pos = rig.track.executor.position
    assert pos.entry_price == 100.5  # 0.5% slippage
    order = repos.paper_orders.collection.find_one({"purpose": "ENTRY"})
    assert order["details"]["fill_source"].startswith("LTP + 0.5%") and order["slippage"] == 0.5


def test_one_lot_too_expensive_for_options_capital_is_skipped(repos) -> None:
    rig = OptRig(repos)
    enter(rig, ist(10, 0), LONG, ltp=300.0, bid=299.8, ask=300.2)  # 300.2 x 75 = Rs 22,515
    assert rig.track.executor.position is None
    assert "more than options capital Rs 20,000" in rig.text


# ---------------------------------------------------------------- exits on ticks

def test_stop_loss_on_the_first_tick_at_or_below_the_stop(repos) -> None:
    rig = OptRig(repos)
    c = enter(rig, ist(10, 0))
    stop = rig.track.executor.position.stop_loss  # 100.2 - 3.33 = 96.87
    rig.send(opt_msg(c.token, stop + 0.05, ist(10, 7), stop, stop + 0.1))
    assert rig.track.executor.position is not None
    rig.send(opt_msg(c.token, stop - 0.02, ist(10, 7, 31), stop - 0.1, stop))
    t = trades(repos)[0]
    assert (t.exit_reason, t.exit_time, t.exit_price) == ("STOP_LOSS", ist(10, 7, 31), round(stop - 0.1, 2))


def test_target_is_2_5_times_the_stop(repos) -> None:
    rig = OptRig(repos)
    c = enter(rig, ist(10, 0))
    target = rig.track.executor.position.target
    assert target == round(100.2 + 2.5 * 250 / 75, 2)
    rig.send(opt_msg(c.token, target + 0.1, ist(10, 20, 3), target, target + 0.2))
    t = trades(repos)[0]
    assert (t.exit_reason, t.exit_price, t.exit_time) == ("TARGET", target, ist(10, 20, 3))
    assert t.net_pnl > 0


def test_time_stop_after_45_minutes_on_a_tick(repos) -> None:
    rig = OptRig(repos)
    c = enter(rig, ist(10, 0))  # entry 10:05:02
    rig.send(opt_msg(c.token, 101.0, ist(10, 50, 1), 100.9, 101.1))
    assert rig.track.executor.position is not None
    rig.send(opt_msg(c.token, 101.0, ist(10, 50, 3), 100.9, 101.1))
    t = trades(repos)[0]
    assert (t.exit_reason, t.exit_time) == ("TIME_STOP", ist(10, 50, 3))


def test_time_stop_by_the_clock_when_the_option_is_quiet(repos) -> None:
    rig = OptRig(repos)
    enter(rig, ist(10, 0))
    rig.track.step(ist(10, 50, 5))
    t = trades(repos)[0]
    assert t.exit_reason == "TIME_STOP" and t.exit_price == 99.8  # last known bid


def test_opposite_futures_cross_exits_on_the_next_option_tick(repos) -> None:
    rig = OptRig(repos)
    c = enter(rig, ist(10, 0))
    rig.track.strategy.script[ist(10, 10)] = (None, {"short_cross": True})
    rig.futures_candle(ist(10, 5))
    rig.futures_candle(ist(10, 10))
    assert rig.track.executor.position is not None  # waits for an option tick
    rig.send(opt_msg(c.token, 99.0, ist(10, 15, 6), 98.9, 99.1))
    t = trades(repos)[0]
    assert (t.exit_reason, t.exit_time) == ("OPPOSITE_CROSS", ist(10, 15, 6))


def test_put_exits_on_an_upward_cross(repos) -> None:
    rig = OptRig(repos)
    c = enter(rig, ist(10, 0), SHORT, spot=24010)
    rig.track.strategy.script[ist(10, 5)] = (None, {"cross": True})
    rig.futures_candle(ist(10, 5))
    rig.send(opt_msg(c.token, 99.0, ist(10, 10, 6), 98.9, 99.1))
    assert trades(repos)[0].exit_reason == "OPPOSITE_CROSS"


def test_forced_exit_at_1515(repos) -> None:
    rig = OptRig(repos, settings=options_settings(options_time_stop_min=600))
    c = enter(rig, ist(13, 50))
    rig.send(opt_msg(c.token, 101.0, ist(15, 14, 59), 100.9, 101.1))
    assert rig.track.executor.position is not None
    rig.send(opt_msg(c.token, 101.0, ist(15, 15, 0), 100.9, 101.1))
    assert trades(repos)[0].exit_reason == "SQUARE_OFF"


def test_forced_exit_at_1515_by_the_clock(repos) -> None:
    rig = OptRig(repos, settings=options_settings(options_time_stop_min=600))
    enter(rig, ist(13, 50))
    rig.track.step(ist(15, 15, 1))
    assert trades(repos)[0].exit_reason == "SQUARE_OFF"


# ---------------------------------------------------------------- risk

def test_entry_cut_off_at_1400(repos) -> None:
    rig = OptRig(repos)
    enter(rig, ist(13, 55))  # candle closes 14:00:00, first option tick 14:00:02
    assert rig.track.executor.position is None
    assert "outside options entry window 09:30-14:00 IST" in rig.text
    rig2 = OptRig(repos)
    enter(rig2, ist(13, 50))  # fills 13:55:02: allowed
    assert rig2.track.executor.position is not None


def test_no_entry_before_0930(repos) -> None:
    rig = OptRig(repos)
    enter(rig, ist(9, 20))  # fills 09:25:02
    assert rig.track.executor.position is None and "outside options entry window" in rig.text


def test_daily_max_loss_stops_the_track_for_the_day(repos) -> None:
    rig = OptRig(repos)
    for start in (ist(10, 0), ist(10, 30)):
        c = enter(rig, start)
        end = start + timedelta(minutes=5)
        rig.send(opt_msg(c.token, 90.0, end + timedelta(seconds=40), 89.9, 90.1))  # straight through the stop
    assert rig.track.stopped_reason is not None
    assert rig.track.executor.realised_pnl_today <= -500
    assert "options track stopped for today" in rig.text or "OPTIONS daily max loss" in rig.text
    enter(rig, ist(11, 0))  # a third signal
    assert rig.track.executor.position is None
    assert "SKIPPED" in rig.lines[-1] and "stopped for today" in rig.lines[-1]
    assert repos.system_state.get("options_daily_stop")["trade_date"] == "2026-12-09"


def test_daily_stop_survives_a_restart(repos) -> None:
    rig = OptRig(repos)
    rig.track._stop_for_day("test", ist(10, 0))
    assert OptRig(repos).track.stopped_reason is not None


def test_manual_kill_switch_closes_and_blocks_options(repos) -> None:
    rig = OptRig(repos)
    enter(rig, ist(10, 0))
    repos.system_state.set(MANUAL_KILL_SWITCH_KEY, True)
    rig.track.step(ist(10, 10))
    assert trades(repos)[0].exit_reason == "KILL_SWITCH"
    enter(rig, ist(10, 30))
    assert rig.track.executor.position is None and "manual kill switch is ON" in rig.text


def test_mongodb_down_blocks_options_entries(db) -> None:
    outage = Outage()
    guard = DbGuard(ping=flaky_ping(outage))
    repos = guard.wrap(make_flaky_repos(db, outage))
    rig = OptRig(repos)
    outage.down = True
    guard.mark_down("simulated")
    enter(rig, ist(10, 0))
    assert rig.track.executor.position is None
    assert "MongoDB is unavailable" in rig.text


def test_only_one_position_and_second_signal_is_skipped(repos) -> None:
    rig = OptRig(repos)
    enter(rig, ist(10, 0))
    enter(rig, ist(10, 10), SHORT)
    assert rig.track.executor.position.contract.option_type == "CE"
    assert "max 1 open options position" in rig.text


def test_strike_subscription_follows_the_index(repos) -> None:
    rig = OptRig(repos)
    rig.send(index_msg(24010, ist(9, 20)))
    mode, exchange, tokens = rig.feed.groups["options_strikes"]
    assert (mode, exchange, len(tokens)) == (3, 2, 14)
    assert rig.option(24000, "CE").token in tokens and rig.option(23850, "PE").token in tokens
    rig.send(index_msg(24260, ist(9, 21)))
    tokens = rig.feed.groups["options_strikes"][2]
    assert rig.option(24250, "CE").token in tokens and rig.option(23850, "PE").token not in tokens
    assert rig.feed.groups["options_futures"] == (2, 2, [rig.universe.future.token])
    assert rig.feed.groups["options_index"] == (2, 1, [rig.universe.index.token])


def test_held_option_stays_subscribed_when_the_index_moves_away(repos) -> None:
    rig = OptRig(repos)
    c = enter(rig, ist(10, 0))
    rig.send(index_msg(24400, ist(10, 6)))
    assert c.token in rig.feed.groups["options_strikes"][2]


def test_restart_reloads_open_options_position(repos) -> None:
    rig = OptRig(repos)
    c = enter(rig, ist(10, 0))
    again = OptRig(repos)
    pos = again.track.executor.position
    assert pos is not None and pos.contract == c and pos.quantity == 75
    assert again.track.executor.trades_today == 1
    again.send(opt_msg(c.token, 90.0, ist(10, 20), 89.9, 90.1))
    assert trades(repos)[0].exit_reason == "STOP_LOSS"
