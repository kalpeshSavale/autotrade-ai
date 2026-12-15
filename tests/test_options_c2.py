"""options_c2: automatic ATR stop + trailing target (PAPER ONLY), driven by fake ticks.

Day: Wednesday 9 Dec 2026, expiry 15 Dec, lot 75, strikes every 50. The futures
history is 20 candles of the day before, each 40 points high-low (so ATR = 40),
then the signal candle 10:00-10:05 (low 24005, high 24013, close 24010):
ATR(14) = (40 x 13 + 8) / 14 = 37.71 points. The CALL fills at the ask, 100.20.
"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pandas as pd
import pytest

from autotrade.alerts.manager import AlertManager
from autotrade.alerts.monitor import AlertMonitor
from autotrade.db.models import EQUITY_TRACK, OPTIONS_C2_TRACK, OPTIONS_C3_TRACK, OPTIONS_TRACK, OPTIONS_TRACKS
from autotrade.db.repositories import Repositories
from autotrade.engine.reporter import EventReporter
from autotrade.journal.options_compare import build_comparison, format_comparison
from autotrade.journal.options_report import build_options_report, format_options_report
from autotrade.journal.skip_codes import skip_code
from autotrade.options.c2_rules import (C2Plan, atr_at, estimate_risk, signal_candle, stop_points)
from autotrade.options.profiles import OPTIONS_C2, PROFILES
from autotrade.options.setup import isolate
from autotrade.options.track_c2 import OptionsC2Track
from autotrade.panel.report_tables import comparison_tables
from autotrade.panel.settings_form import group
from autotrade.risk.risk_manager import MANUAL_KILL_SWITCH_KEY
from tests.live_fakes import DAY, ist
from tests.options_fakes import GroupFeed, OptRig, ScriptedOptions, fut_msg, index_msg, opt_msg, options_settings
from tests.panel_fakes import add_trade
from tests.test_alerts import Captured
from tests.test_options_c3 import LONG, SHORT, SCRIPT
from tests.test_options_isolation_and_day import TwoTracks

PREVIOUS_DAY = DAY - timedelta(days=1)
FILL = 100.2  # ask of the first option tick after the signal
QTY = 75


@pytest.fixture
def repos(db) -> Repositories:
    return Repositories.from_db(db)


def history(range_pts: float = 40.0, count: int = 20, close: float = 24010.0) -> pd.DataFrame:
    """`count` completed candles of the day before, each `range_pts` high-low around `close`."""
    start = ist(13, 30, day=PREVIOUS_DAY)
    return pd.DataFrame([{"timestamp": start + timedelta(minutes=5 * i), "open": close,
                          "high": close + range_pts / 2, "low": close - range_pts / 2, "close": close,
                          "volume": 1000} for i in range(count)])


def c2_rig(repos, range_pts: float = 40.0, count: int = 20, **settings) -> OptRig:
    return OptRig(repos, profile=OPTIONS_C2, history=history(range_pts, count),
                  settings=options_settings(options_c2_enabled=True, **settings))


def signal(rig: OptRig, start, side=LONG, ltp: float = 100.0):
    """Signal candle at `start`, then the spot and the first option tick (fills if allowed)."""
    rig.track.strategy.script[start] = side
    rig.futures_candle(start)
    end = start + timedelta(minutes=5)
    rig.send(index_msg(24010, end + timedelta(seconds=1)))
    contract = rig.option(24000, "CE" if side[0] == "LONG" else "PE")
    rig.send(opt_msg(contract.token, ltp, end + timedelta(seconds=2), ltp - 0.2, ltp + 0.2))
    return contract


def enter(rig: OptRig, start=None, side=LONG):
    contract = signal(rig, start or ist(10, 0), side)
    assert rig.track.executor.position is not None, rig.text
    return contract


def tick(rig: OptRig, contract, price: float, at) -> None:
    rig.send(opt_msg(contract.token, price, at, round(price - 0.2, 2), round(price + 0.2, 2)))


def future(rig: OptRig, price: float, at) -> None:
    rig.volume += 100
    rig.send(fut_msg(price, at, rig.volume))


def price_at_gain(plan: C2Plan, r_multiple: float) -> float:
    """The premium at which the gain is `r_multiple` x R (rounded up to the next 0.05)."""
    return round(plan.entry_price + r_multiple * plan.risk_r / plan.quantity + 0.05, 2)


def c2_trades(repos):
    return repos.paper_trades.find_between(ist(0, 0), ist(23, 59), track=OPTIONS_C2_TRACK)


# ---------------------------------------------------------------- the stop is set at entry

def test_atr_stop_points_and_r_are_recorded_at_entry(repos) -> None:
    rig = c2_rig(repos)
    enter(rig)
    plan = rig.track.plan
    assert plan.atr == pytest.approx(37.71, abs=0.01) and plan.atr_candles == 21
    assert plan.stop_points == plan.atr and plan.clamped is None
    assert plan.futures_entry == 24010.0 and plan.futures_stop == pytest.approx(24010.0 - 37.71, abs=0.01)
    assert (plan.signal_low, plan.signal_high) == (24005.0, 24013.0)
    assert plan.entry_price == FILL and plan.quantity == QTY
    # R = estimated premium loss at the futures stop: an ATM option moves about half as much as the index.
    assert 0.35 * 37.71 * QTY < plan.risk_r < 0.65 * 37.71 * QTY
    assert "Black-Scholes" in plan.r_method and plan.iv_pct is not None
    assert [m["kind"] for m in plan.stop_moves] == ["futures", "candle", "premium_cap"]
    # Saved on the position (restart safety) and shown on the entry line.
    [saved] = repos.positions.find_open(track=OPTIONS_C2_TRACK)
    assert saved.details["plan"]["risk_r"] == plan.risk_r and saved.stop_loss is None
    assert f"AUTO stop: futures {plan.futures_stop:.2f}" in rig.text and "no target" in rig.text


@pytest.mark.parametrize("range_pts, points, clamped", [(10.0, 25.0, "min"), (200.0, 60.0, "max")])
def test_atr_stop_is_clamped_between_min_and_max_points(repos, range_pts, points, clamped) -> None:
    rig = c2_rig(repos, range_pts=range_pts)
    enter(rig)
    plan = rig.track.plan
    assert plan.stop_points == points and plan.clamped == clamped
    assert plan.stop_points_raw == pytest.approx((range_pts * 13 + 8) / 14, abs=0.01)
    assert plan.futures_stop == 24010.0 - points


def test_stop_points_and_settings_change_the_clamp(repos) -> None:
    assert stop_points(37.71, 1.0, 25, 60) == (37.71, 37.71, None)
    assert stop_points(20.0, 1.0, 25, 60) == (20.0, 25, "min")
    assert stop_points(50.0, 1.5, 25, 60) == (75.0, 60, "max")
    rig = c2_rig(repos, options_c2_atr_mult=0.5, options_c2_min_stop_pts=10)
    enter(rig)
    assert rig.track.plan.stop_points == pytest.approx(37.71 / 2, abs=0.01)


def test_atr_is_point_in_time() -> None:
    frame = history()
    frame["timestamp"] = pd.to_datetime(frame["timestamp"], utc=True)
    known_at = ist(15, 5, day=PREVIOUS_DAY)  # 19 candles complete; the 15:05 candle is not
    later = frame.copy()
    later.loc[len(later)] = {"timestamp": pd.Timestamp(ist(15, 10, day=PREVIOUS_DAY)).tz_convert("UTC"),
                             "open": 24010.0, "high": 25000.0, "low": 23000.0, "close": 24010.0, "volume": 1}
    value, used = atr_at(later, known_at)
    assert used == 19 and value == pytest.approx(40.0)
    assert atr_at(frame.head(14), ist(23, 0, day=PREVIOUS_DAY)) == (None, 14)  # needs 15 candles
    assert signal_candle(frame, ist(13, 35, day=PREVIOUS_DAY))[1:] == (23990.0, 24030.0)
    assert signal_candle(frame, ist(9, 0, day=PREVIOUS_DAY)) is None


def test_no_entry_without_enough_candles_for_the_atr(repos) -> None:
    rig = c2_rig(repos, count=5)
    signal(rig, ist(10, 0))
    assert rig.track.executor.position is None
    assert "ATR(14) not available: only 6 completed futures candles" in rig.text


def test_r_estimate_without_implied_volatility_and_the_cap() -> None:
    r, method, iv = estimate_risk("CE", 100.0, None, 24000, ist(10, 5), DAY + timedelta(days=6), 6.5, 50, 75, 1500)
    assert (r, iv) == (1500.0, None) and "delta 0.5" in method and "capped" in method  # 0.5 x 50 x 75 = 1875
    r, method, _ = estimate_risk("PE", 100.0, None, 24000, ist(10, 5), DAY + timedelta(days=6), 6.5, 25, 75, 1500)
    assert r == 937.5 and "capped" not in method


# ---------------------------------------------------------------- the automatic stop

def test_futures_auto_stop_for_a_call(repos) -> None:
    rig = c2_rig(repos)
    ce = enter(rig)
    stop = rig.track.plan.futures_stop
    future(rig, stop + 0.5, ist(10, 6))
    tick(rig, ce, 99.0, ist(10, 6, 1))
    assert rig.track.executor.position is not None
    future(rig, stop - 0.1, ist(10, 7))
    tick(rig, ce, 98.0, ist(10, 7, 1))
    [trade] = c2_trades(repos)
    assert trade.exit_reason == "AUTO_STOP" and trade.exit_price == 97.8  # at the bid
    assert trade.details["plan"]["exit_reason"] == "AUTO_STOP"


def test_futures_auto_stop_for_a_put_fills_at_once_without_an_option_tick(repos) -> None:
    rig = c2_rig(repos)
    enter(rig, side=SHORT)
    plan = rig.track.plan
    assert plan.option_type == "PE" and plan.futures_stop == pytest.approx(24010.0 + 37.71, abs=0.01)
    future(rig, plan.futures_stop - 1, ist(10, 6))
    rig.track.step(ist(10, 6, 1))
    assert rig.track.executor.position is not None
    future(rig, plan.futures_stop + 1, ist(10, 7))
    rig.track.step(ist(10, 7, 1))  # an urgent exit: the last known option quote is used
    [trade] = c2_trades(repos)
    assert trade.exit_reason == "AUTO_STOP" and trade.exit_price == 99.8


def test_signal_candle_stop_on_a_close_below_the_low(repos) -> None:
    rig = c2_rig(repos)
    enter(rig)
    rig.futures_candle(ist(10, 5), close=24006.0)  # dips to 24001 but CLOSES above the low 24005
    assert rig.track.executor.position is not None
    rig.futures_candle(ist(10, 10), close=24004.0)  # closes below the signal candle's low
    [trade] = c2_trades(repos)
    assert trade.exit_reason == "SIGNAL_CANDLE_STOP" and trade.exit_time == ist(10, 15, 4)


def test_signal_candle_stop_for_a_put_uses_the_high(repos) -> None:
    rig = c2_rig(repos)
    enter(rig, side=SHORT)
    rig.futures_candle(ist(10, 5), close=24014.0)  # above the signal candle's high 24013
    assert [t.exit_reason for t in c2_trades(repos)] == ["SIGNAL_CANDLE_STOP"]


def test_hard_cap_on_the_premium_loss(repos) -> None:
    rig = c2_rig(repos)
    ce = enter(rig)
    tick(rig, ce, 81.0, ist(10, 6))  # loss (100.20 - 81.00) x 75 = 1,440: below the Rs 1,500 cap
    assert rig.track.executor.position is not None
    tick(rig, ce, 80.0, ist(10, 6, 1))  # 1,515
    [trade] = c2_trades(repos)
    assert trade.exit_reason == "HARD_CAP" and trade.exit_price == 79.8


# ---------------------------------------------------------------- trailing

def test_breakeven_move_then_breakeven_stop(repos) -> None:
    # Small numbers so the trail (10% of the peak) stays below the charges: only the breakeven move.
    rig = c2_rig(repos, options_c2_breakeven_at_r=0.25, options_c2_trail_lock_pct=10)
    ce = enter(rig)
    plan = rig.track.plan
    tick(rig, ce, price_at_gain(plan, 0.2), ist(10, 6))
    assert not plan.trailing and plan.premium_stop is None
    tick(rig, ce, price_at_gain(plan, 0.25), ist(10, 7))
    assert plan.trailing and plan.premium_stop_kind == "BREAKEVEN"
    breakeven = plan.premium_stop
    assert FILL + plan.breakeven_charges / QTY <= breakeven < FILL + plan.breakeven_charges / QTY + 0.01
    move = plan.stop_moves[-1]
    assert (move["kind"], move["level"], move["at"]) == ("premium", breakeven, ist(10, 7))
    assert "breakeven" in move["reason"] and "moved to breakeven" in rig.text
    saved = repos.positions.find_open(track=OPTIONS_C2_TRACK)[0].details["plan"]
    assert saved["trailing"] is True and saved["premium_stop"] == breakeven  # saved at once
    # The futures and candle stops are replaced by the premium stop now.
    future(rig, plan.futures_stop - 20, ist(10, 8))
    rig.track.step(ist(10, 8, 1))
    assert rig.track.executor.position is not None
    tick(rig, ce, breakeven, ist(10, 9))
    [trade] = c2_trades(repos)
    assert trade.exit_reason == "BREAKEVEN_STOP"


def test_trailing_stop_locks_half_of_the_peak_gain(repos) -> None:
    rig = c2_rig(repos)
    ce = enter(rig)
    plan = rig.track.plan
    tick(rig, ce, price_at_gain(plan, 0.5), ist(10, 6))
    assert plan.premium_stop is None  # below 1R: nothing moves
    peak = price_at_gain(plan, 2.0)
    tick(rig, ce, peak, ist(10, 7))
    peak_gain = (peak - FILL) * QTY
    assert plan.peak_gain == pytest.approx(peak_gain, abs=0.01)
    assert plan.premium_stop_kind == "TRAIL"
    assert plan.premium_stop == pytest.approx(FILL + 0.5 * peak_gain / QTY, abs=0.01)
    assert [m["kind"] for m in plan.stop_moves][-2:] == ["premium", "premium"]  # breakeven, then trail
    level = plan.premium_stop
    tick(rig, ce, round(level + 1, 2), ist(10, 8))  # back down, still above the stop: the stop stays
    assert rig.track.executor.position is not None and plan.premium_stop == level
    tick(rig, ce, round(level - 0.05, 2), ist(10, 9))
    [trade] = c2_trades(repos)
    assert trade.exit_reason == "TRAIL_STOP"
    saved = trade.details["plan"]
    assert saved["peak_gain"] == pytest.approx(peak_gain, abs=0.01)
    assert saved["premium_stop"] == level and saved["exit_reason"] == "TRAIL_STOP"
    assert {"atr", "stop_points", "risk_r", "stop_moves"} <= set(saved)
    assert trade.target == 0.0 and trade.net_pnl > 0  # no fixed target, a locked-in profit


def test_trailing_stop_only_moves_up(repos) -> None:
    rig = c2_rig(repos)
    ce = enter(rig)
    plan = rig.track.plan
    t = ist(10, 6)
    levels = []
    for multiple in (1.2, 2.0, 1.6, 2.5, 1.9):
        tick(rig, ce, price_at_gain(plan, multiple), t)
        levels.append(plan.premium_stop)
        t += timedelta(seconds=30)
    assert levels == sorted(levels) and levels[1] == levels[2] and levels[3] == levels[4]


# ---------------------------------------------------------------- time stop

def test_time_stop_after_45_minutes_when_the_gain_is_below_half_r(repos) -> None:
    rig = c2_rig(repos)
    ce = enter(rig)  # filled at 10:05:02
    tick(rig, ce, 100.0, ist(10, 50, 1))
    assert rig.track.executor.position is not None
    tick(rig, ce, 100.0, ist(10, 50, 2))
    [trade] = c2_trades(repos)
    assert trade.exit_reason == "TIME_STOP" and trade.exit_time == ist(10, 50, 2)


def test_no_time_stop_while_the_gain_is_at_least_half_r(repos) -> None:
    rig = c2_rig(repos, options_time_stop_min=10)  # options_c's time stop: must not apply to c2
    ce = enter(rig)
    plan = rig.track.plan
    good = price_at_gain(plan, 0.75)  # above 0.5R, below the 1R breakeven move
    tick(rig, ce, good, ist(10, 20))
    tick(rig, ce, good, ist(10, 55))
    rig.track.step(ist(10, 55, 5))
    assert rig.track.executor.position is not None and not plan.trailing
    tick(rig, ce, price_at_gain(plan, 0.3), ist(11, 0))  # the gain fell below 0.5R after 45 minutes
    assert [t.exit_reason for t in c2_trades(repos)] == ["TIME_STOP"]


def test_time_stop_without_an_option_tick(repos) -> None:
    rig = c2_rig(repos)
    enter(rig)
    rig.track.step(ist(10, 50, 1))
    assert rig.track.executor.position is not None
    rig.track.step(ist(10, 50, 3))
    [trade] = c2_trades(repos)
    assert trade.exit_reason == "TIME_STOP" and trade.exit_price == 99.8


# ---------------------------------------------------------------- the same exits as options_c

def test_opposite_cross_15_15_and_kill_switch(repos) -> None:
    rig = c2_rig(repos)
    ce = enter(rig)
    rig.track.strategy.script[ist(10, 5)] = (None, {"short_cross": True})
    rig.futures_candle(ist(10, 5))
    tick(rig, ce, 101.0, ist(10, 10, 5))
    rig2 = c2_rig(repos, options_c2_time_stop_min=330)
    ce = enter(rig2, ist(13, 50))
    tick(rig2, ce, 101.0, ist(15, 15))
    rig3 = c2_rig(repos)
    ce = enter(rig3, ist(11, 0))
    repos.system_state.set(MANUAL_KILL_SWITCH_KEY, True)
    rig3.track.step(ist(11, 10))
    tick(rig3, ce, 101.0, ist(11, 10, 1))
    assert [t.exit_reason for t in c2_trades(repos)] == ["OPPOSITE_CROSS", "KILL_SWITCH", "SQUARE_OFF"]


def test_no_entries_after_14_00(repos) -> None:
    rig = c2_rig(repos)
    signal(rig, ist(14, 0))  # fills would be at 14:05
    assert rig.track.executor.position is None and "outside options entry window" in rig.text


# ---------------------------------------------------------------- daily limits

def test_daily_loss_precheck_blocks_an_entry(repos) -> None:
    rig = c2_rig(repos, options_c2_daily_max_loss=1000)
    signal(rig, ist(10, 0))
    assert rig.track.executor.position is None
    [skipped] = repos.signals.find_between(ist(0, 0), ist(23, 59), track=OPTIONS_C2_TRACK)
    assert skipped.outcome == "SKIPPED" and skipped.skip_code == "daily_loss_precheck"
    assert "stop Rs" in skipped.skip_reason and "daily max loss Rs 1,000.00" in skipped.skip_reason


def test_precheck_counts_todays_realised_loss(repos) -> None:
    rig = c2_rig(repos)
    rig.track.executor.realised_pnl_today = -1000.0  # R ~1,400 + charges + 20% would pass Rs 2,000
    signal(rig, ist(10, 0))
    assert rig.track.executor.position is None and "daily loss pre-check" in rig.text


def test_at_most_3_trades_per_day(repos) -> None:
    rig = c2_rig(repos, options_c2_daily_max_loss=100_000)
    for n, start in enumerate((ist(10, 0), ist(10, 20), ist(10, 40))):
        ce = enter(rig, start)
        tick(rig, ce, 80.0, start + timedelta(minutes=6))  # hard cap
        assert len(c2_trades(repos)) == n + 1
    signal(rig, ist(11, 0))
    assert rig.track.executor.position is None
    assert "max 3 options_c2 trades per day reached" in rig.text
    assert skip_code("max 3 options_c2 trades per day reached") == "MAX_TRADES"


def test_daily_max_loss_stops_c2_only(repos) -> None:
    rig = c2_rig(repos, options_c2_daily_max_loss=1500, options_c2_sl_slippage_buffer_pct=0,
                 options_c2_max_loss_rupees=500)
    ce = enter(rig)
    tick(rig, ce, 90.0, ist(10, 6))  # hard cap Rs 500 -> loss ~Rs 780 with the spread and charges
    ce = enter(rig, ist(10, 20))
    tick(rig, ce, 90.0, ist(10, 26))
    assert rig.track.stopped_reason and repos.system_state.get(OPTIONS_C2.daily_stop_key)
    other = OptRig(repos)  # options_c on the same database: not affected
    assert other.track.stopped_reason is None


# ---------------------------------------------------------------- restart and isolation

def test_restart_reloads_the_stop_state(repos) -> None:
    rig = c2_rig(repos)
    ce = enter(rig)
    plan = rig.track.plan
    tick(rig, ce, price_at_gain(plan, 2.0), ist(10, 7))
    level = plan.premium_stop
    restarted = c2_rig(repos)
    assert restarted.track.plan is not None and restarted.track.plan.premium_stop == level
    assert "stop state reloaded" in restarted.text
    tick(restarted, ce, round(level - 0.05, 2), ist(10, 9))
    assert [t.exit_reason for t in c2_trades(repos)] == ["TRAIL_STOP"]


def test_c2_records_never_count_as_equity_or_other_tracks(repos) -> None:
    rig = c2_rig(repos)
    ce = enter(rig)
    tick(rig, ce, 80.0, ist(10, 6))
    assert OPTIONS_C2_TRACK in OPTIONS_TRACKS
    assert repos.paper_trades.find_between(ist(0, 0), ist(23, 59)) == []  # equity
    for track in (OPTIONS_TRACK, OPTIONS_C3_TRACK):
        assert repos.paper_trades.find_between(ist(0, 0), ist(23, 59), track=track) == []
    orders = repos.paper_orders.collection.find({})
    assert {o["track"] for o in orders} == {OPTIONS_C2_TRACK}


def c2_beside(day: TwoTracks, repos, settings, script, explode_at=None):
    reporter = EventReporter(repos.audit_log, print_fn=day.lines.append, event_prefix="options_c2")
    track = OptionsC2Track(settings, repos, day.universe, reporter, feed=GroupFeed(), started_at=ist(9, 10))
    strategy = ScriptedOptions(script)
    if explode_at is not None:
        real = strategy.evaluate_latest

        def evaluate(symbol, candles, now=None):
            if now is not None and now >= explode_at:
                raise RuntimeError("c2 bug!")
            return real(symbol, candles, now)

        strategy.evaluate_latest = evaluate  # type: ignore[method-assign]
    track.strategy = strategy  # type: ignore[assignment]
    track.load_history(history())
    track.start(ist(9, 10))
    track.subscribe()
    isolated = isolate(track, reporter, repos, OPTIONS_C2)  # exactly as the runner does
    day.session.side_tracks.append(isolated)
    return isolated


def test_an_error_in_c2_switches_only_c2_off(repos) -> None:
    settings = options_settings(paper_slippage_pct=0, options_c2_enabled=True)
    day = TwoTracks(repos, settings, dict(SCRIPT))
    c2 = c2_beside(day, repos, settings, dict(SCRIPT), explode_at=ist(10, 25))  # while holding the CE
    day.run(ist(9, 14), ist(15, 31))  # must not raise

    assert c2.disabled_reason == "1 error in a row"
    assert repos.system_state.get(OPTIONS_C2.disabled_key)["trade_date"] == DAY.isoformat()
    assert [(t.symbol[-7:], t.exit_reason) for t in c2_trades(repos)] == [("24000CE", "TRACK_DISABLED")]
    assert repos.positions.find_open(track=OPTIONS_C2_TRACK) == []
    # options_c and equity: exactly as on a normal day.
    c = repos.paper_trades.find_between(ist(0, 0), ist(23, 59), track=OPTIONS_TRACK)
    assert [(t.symbol[-7:], t.exit_reason) for t in c] == [("24000CE", "TARGET"), ("24000PE", "STOP_LOSS")]
    equity = repos.paper_trades.find_between(ist(0, 0), ist(23, 59))
    assert [(t.symbol, t.exit_reason) for t in equity] == [("SBIN", "TARGET")]
    assert day.isolated.disabled_reason is None and day.isolated.errors_total == 0
    assert "OPTIONS-C2 track switched OFF for today: 1 error in a row" in "\n".join(day.lines)


def test_c2_and_options_c_side_by_side_keep_their_own_results(repos) -> None:
    settings = options_settings(paper_slippage_pct=0, options_c2_enabled=True)
    day = TwoTracks(repos, settings, dict(SCRIPT))
    c2 = c2_beside(day, repos, settings, dict(SCRIPT))
    day.run(ist(9, 14), ist(15, 31))
    assert c2.disabled_reason is None and c2.errors_total == 0
    c = repos.paper_trades.find_between(ist(0, 0), ist(23, 59), track=OPTIONS_TRACK)
    assert [(t.symbol[-7:], t.exit_reason) for t in c] == [("24000CE", "TARGET"), ("24000PE", "STOP_LOSS")]
    trades = c2_trades(repos)
    assert trades and all(t.track == OPTIONS_C2_TRACK and "plan" in t.details for t in trades)
    assert all(t.exit_reason not in ("TARGET", "STOP_LOSS") for t in trades)  # no fixed stop or target


# ---------------------------------------------------------------- reports, settings, alerts

def test_three_way_comparison_and_c2_report(repos) -> None:
    rig = c2_rig(repos)
    ce = enter(rig)
    tick(rig, ce, price_at_gain(rig.track.plan, 2.0), ist(10, 7))
    tick(rig, ce, 105.0, ist(10, 9))
    add_trade(repos, OPTIONS_TRACK, 10, 5, -300.0, 70.0, day=DAY)
    add_trade(repos, OPTIONS_C3_TRACK, 10, 5, 450.0, 70.0, reason="TIME_STOP", day=DAY)
    text = format_comparison(build_comparison(repos, DAY, DAY))
    for expected in ("options_c vs options_c2 vs options_c3 vs options_c4", "options_c2 (ATR+trail)", "Largest single win",
                     "Avg MFE (best move in favour)", "trailing stop", "Rs -300.00 (n=1)", "Rs +450.00 (n=1)",
                     "WARNING: options_c2 (ATR+trail) has only 1 closed trade(s)"):
        assert expected in text, expected
    table = comparison_tables(repos, DAY, DAY)["comparison"]
    assert set(table[0]) == {"measure", "options_c (SL)", "options_c2 (ATR+trail)", "options_c3 (no SL)",
                             "options_c4 (trend)"}
    report = format_options_report(build_options_report(repos, DAY, DAY, OPTIONS_C2_TRACK))
    assert "NIFTY OPTIONS C2 (automatic ATR stop + trailing target)" in report
    assert "AUTO STOP AND TRAILING (options_c2) — 1 of 1 trade(s)" in report and "Reached breakeven    : 1 of 1" in report


def test_c2_settings_defaults_ranges_and_panel_group() -> None:
    s = options_settings()
    assert (s.options_c2_enabled, s.options_c2_capital, s.options_c2_atr_mult) == (False, 50_000, 1.0)
    assert (s.options_c2_min_stop_pts, s.options_c2_max_stop_pts, s.options_c2_max_loss_rupees) == (25, 60, 1500)
    assert (s.options_c2_breakeven_at_r, s.options_c2_trail_lock_pct) == (1.0, 50.0)
    assert (s.options_c2_time_stop_min, s.options_c2_time_stop_min_r) == (45, 0.5)
    assert (s.options_c2_daily_max_loss, s.options_c2_max_trades_per_day) == (2000, 3)
    with pytest.raises(ValueError, match="MIN_STOP_PTS"):
        options_settings(options_c2_min_stop_pts=70)
    for bad in ({"options_c2_atr_mult": 10}, {"options_c2_trail_lock_pct": 100}, {"options_c2_max_trades_per_day": 0}):
        with pytest.raises(ValueError):
            options_settings(**bad)
    fields = group("options_c2").fields
    assert {n for n in type(s).model_fields if n.startswith("options_c2_")} == set(fields)
    assert OPTIONS_C2.capital(s) == 50_000 and OPTIONS_C2.daily_max_loss(s) == 2000
    assert PROFILES[OPTIONS_C2_TRACK] is OPTIONS_C2 and OPTIONS_C2.off_for_day_on_error


def test_entry_alert_shows_the_automatic_stop() -> None:
    alerts = AlertManager(Captured())
    alerts.trade_entry(OPTIONS_C2_TRACK, {"symbol": "NIFTY15DEC2624000CE", "quantity": 75, "price": 100.2,
                                          "stops_text": "AUTO stop: futures 23972.29 ..."})
    [message] = alerts.notifier.messages
    assert "AUTO stop: futures 23972.29" in message and "Options C2 (ATR stop + trail)" in message


def test_monitor_reports_c2_daily_stop_and_switch_off() -> None:
    alerts = AlertManager(Captured())
    live = SimpleNamespace(engine=SimpleNamespace(executor=SimpleNamespace(realised_pnl_today=0.0)))
    c2 = SimpleNamespace(track=SimpleNamespace(executor=SimpleNamespace(realised_pnl_today=-2100.0),
                                               stopped_reason=None), disabled_reason=None)
    monitor = AlertMonitor(alerts, live, None, options_c2=c2)
    assert monitor.pnl_today() == {EQUITY_TRACK: 0.0, OPTIONS_C2_TRACK: -2100.0}
    monitor._check_options(ist(10, 0))
    assert alerts.notifier.messages == []
    c2.track.stopped_reason = "loss Rs -2,100.00 after charges"
    c2.disabled_reason = "1 error in a row"
    monitor._check_options(ist(10, 1))
    monitor._check_options(ist(10, 2))
    assert len(alerts.notifier.messages) == 2
    assert any("Options C2 stopped for the rest of the day" in m for m in alerts.notifier.messages)
    assert any("Options C2 (ATR stop + trail) switched OFF for today" in m for m in alerts.notifier.messages)
