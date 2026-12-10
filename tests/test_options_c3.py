"""options_c3: the PAPER-ONLY experiment without stop-loss, target or daily loss limit.

Exits are ONLY: opposite EMA cross, 45-minute time stop, 15:15 forced exit (and the
manual kill switch). Every record carries track="options_c3". An error inside
options_c3 switches only options_c3 off; options_c and equity carry on.
Day: Wednesday 9 Dec 2026, expiry 15 Dec, lot 75, strikes every 50.
"""

from datetime import timedelta
from unittest.mock import MagicMock

import pytest

from autotrade.alerts.manager import AlertManager
from autotrade.alerts.monitor import AlertMonitor
from autotrade.broker.market_feed import MarketFeed
from autotrade.db.models import EQUITY_TRACK, OPTIONS_C3_TRACK, OPTIONS_TRACK
from autotrade.db.repositories import Repositories
from autotrade.engine.reporter import EventReporter
from autotrade.options.executor import OptionsOrderLockError
from autotrade.options.isolation import IsolatedTrack
from autotrade.options.profiles import OPTIONS_C3
from autotrade.options.setup import _refuse_if_switched_off_today
from autotrade.options.track import OptionsTrack
from autotrade.reports.daily_report import build_daily_report, format_all_tracks
from autotrade.risk.risk_manager import MANUAL_KILL_SWITCH_KEY
from autotrade.settings_summary import format_settings_summary
from tests.live_fakes import DAY, ist
from tests.options_fakes import GroupFeed, OptRig, ScriptedOptions, index_msg, opt_msg, options_settings
from tests.test_alerts import Captured, manager
from tests.test_options_isolation_and_day import TwoTracks

LONG = ("LONG", {"cross": True})
SHORT = ("SHORT", {"short_cross": True})


@pytest.fixture
def repos(db) -> Repositories:
    return Repositories.from_db(db)


def c3_rig(repos, **settings) -> OptRig:
    return OptRig(repos, profile=OPTIONS_C3, settings=options_settings(options_c3_enabled=True, **settings))


def enter(rig: OptRig, start, side=LONG, ltp=100.0):
    rig.track.strategy.script[start] = side
    rig.futures_candle(start)
    end = start + timedelta(minutes=5)
    rig.send(index_msg(24010, end + timedelta(seconds=1)))
    contract = rig.option(24000, "CE" if side[0] == "LONG" else "PE")
    rig.send(opt_msg(contract.token, ltp, end + timedelta(seconds=2), ltp - 0.2, ltp + 0.2))
    assert rig.track.executor.position is not None
    return contract


def c3_trades(repos):
    return repos.paper_trades.find_between(ist(0, 0), ist(23, 59), track=OPTIONS_C3_TRACK)


# ---------------------------------------------------------------- the three exits

def test_opposite_cross_exits(repos) -> None:
    rig = c3_rig(repos)
    ce = enter(rig, ist(10, 0), LONG)
    rig.track.strategy.script[ist(10, 5)] = (None, {"short_cross": True})  # futures cross down
    rig.futures_candle(ist(10, 5))
    rig.send(opt_msg(ce.token, 101.0, ist(10, 10, 5), 100.8, 101.2))
    [trade] = c3_trades(repos)
    assert trade.exit_reason == "OPPOSITE_CROSS" and trade.exit_price == 100.8  # at the bid


def test_time_stop_after_45_minutes_on_a_tick(repos) -> None:
    rig = c3_rig(repos)
    ce = enter(rig, ist(10, 0))
    rig.send(opt_msg(ce.token, 99.0, ist(10, 50, 1), 98.8, 99.2))  # 44:59 after the fill
    assert rig.track.executor.position is not None
    rig.send(opt_msg(ce.token, 99.0, ist(10, 50, 2), 98.8, 99.2))  # 45:00
    [trade] = c3_trades(repos)
    assert trade.exit_reason == "TIME_STOP" and trade.exit_time == ist(10, 50, 2)


def test_time_stop_without_a_tick_uses_the_last_quote(repos) -> None:
    rig = c3_rig(repos)
    enter(rig, ist(10, 0))
    rig.track.step(ist(10, 50, 3))
    [trade] = c3_trades(repos)
    assert trade.exit_reason == "TIME_STOP" and trade.exit_price == 99.8  # last bid


def test_forced_exit_at_15_15(repos) -> None:
    rig = c3_rig(repos, options_time_stop_min=120)  # so the time stop is after 15:15
    ce = enter(rig, ist(13, 50))
    rig.send(opt_msg(ce.token, 97.0, ist(15, 14, 59), 96.8, 97.2))
    assert rig.track.executor.position is not None
    rig.send(opt_msg(ce.token, 97.0, ist(15, 15), 96.8, 97.2))
    [trade] = c3_trades(repos)
    assert trade.exit_reason == "SQUARE_OFF" and trade.exit_time == ist(15, 15)


def test_kill_switch_still_stops_options_c3(repos) -> None:
    rig = c3_rig(repos)
    ce = enter(rig, ist(10, 0))
    repos.system_state.set(MANUAL_KILL_SWITCH_KEY, True)
    rig.track.step(ist(10, 10))
    rig.send(opt_msg(ce.token, 100.0, ist(10, 10, 1), 99.8, 100.2))
    assert [t.exit_reason for t in c3_trades(repos)] == ["KILL_SWITCH"]
    rig.track.strategy.script[ist(10, 30)] = LONG
    rig.futures_candle(ist(10, 30))
    assert "manual kill switch is ON" in rig.text and rig.track.executor.position is None


# ---------------------------------------------------------------- no stop-loss / target / daily limit

def test_no_stop_loss_and_no_target_ever_fire(repos) -> None:
    rig = c3_rig(repos)
    ce = enter(rig, ist(10, 0))
    t = ist(10, 5, 10)
    for price in (60.0, 5.0, 0.5, 300.0, 1000.0, 40.0):  # far past any options_c stop or target
        t += timedelta(minutes=5)
        rig.send(opt_msg(ce.token, price, t, price - 0.1, price + 0.1))
        rig.track.step(t)
        assert rig.track.executor.position is not None, price
    rig.send(opt_msg(ce.token, 40.0, ist(10, 50, 2), 39.9, 40.1))
    assert [t.exit_reason for t in c3_trades(repos)] == ["TIME_STOP"]


def test_no_daily_loss_exit_or_stop_for_the_day(repos) -> None:
    rig = c3_rig(repos)
    reasons = []
    for start in (ist(10, 0), ist(11, 0), ist(12, 0)):  # three big losers, Rs ~7,000 each
        ce = enter(rig, start)
        end = start + timedelta(minutes=5)
        for k in range(1, 9):  # unrealised far below -Rs 500: no DAILY_LOSS exit
            at = end + timedelta(minutes=5 * k)
            rig.send(opt_msg(ce.token, 5.0, at, 4.9, 5.1))
            rig.track.step(at)
            if k < 9 and at < end + timedelta(minutes=45, seconds=2):
                assert rig.track.executor.position is not None
        rig.send(opt_msg(ce.token, 5.0, end + timedelta(minutes=45, seconds=2), 4.9, 5.1))
        reasons += [t.exit_reason for t in c3_trades(repos)][len(reasons):]
    assert reasons == ["TIME_STOP"] * 3
    assert rig.track.executor.realised_pnl_today < -15_000
    assert rig.track.stopped_reason is None and rig.track.daily_max_loss is None
    assert repos.system_state.get(OPTIONS_C3.daily_stop_key) is None
    assert "daily max loss" not in rig.text and "DAILY_LOSS" not in rig.text


# ---------------------------------------------------------------- own labels, records, capital

def test_every_record_is_labelled_options_c3(repos) -> None:
    rig = c3_rig(repos)
    ce = enter(rig, ist(10, 0))
    rig.send(opt_msg(ce.token, 104.0, ist(10, 50, 2), 103.8, 104.2))
    assert {d["track"] for d in repos.signals.collection.find({})} == {OPTIONS_C3_TRACK}
    assert {d["track"] for d in repos.paper_orders.collection.find({})} == {OPTIONS_C3_TRACK}
    assert {d["track"] for d in repos.paper_trades.collection.find({})} == {OPTIONS_C3_TRACK}
    assert {d["track"] for d in repos.positions.collection.find({})} == {OPTIONS_C3_TRACK}
    assert {d["track"] for d in repos.batch_stats.collection.find({})} == {OPTIONS_C3_TRACK}
    sig = repos.signals.collection.find_one({})
    assert sig["outcome"] == "ENTERED" and sig["strategy"] == OPTIONS_C3.strategy_name
    trade = c3_trades(repos)[0]
    assert trade.details["stops"] is False and trade.details["lots"] == 1
    # Neither options_c nor equity sees any of it.
    for track in (OPTIONS_TRACK, EQUITY_TRACK):
        assert repos.paper_trades.find_between(ist(0, 0), ist(23, 59), track=track) == []
        assert repos.paper_orders.count_entries_between(ist(0, 0), ist(23, 59), track=track) == 0
        assert repos.positions.find_open(track=track) == []
    assert "OPTIONS-C3 10:05" in rig.text and "NO stop-loss, NO target" in rig.text
    assert repos.audit_log.count({"event": "options_c3.entry"}) == 1


def test_own_capital_options_c3_capital(repos) -> None:
    rig = c3_rig(repos, options_capital=1000, options_c3_capital=200_000)
    enter(rig, ist(10, 0))  # 75 x 100.2 = Rs 7,515: too much for options_c's Rs 1,000, fine here
    assert rig.track.capital == 200_000


def test_options_c3_capital_too_small_for_one_lot_skips(repos) -> None:
    small = c3_rig(repos, options_c3_capital=5000)
    small.track.strategy.script[ist(11, 0)] = LONG
    small.futures_candle(ist(11, 0))
    small.send(index_msg(24010, ist(11, 5, 1)))
    small.send(opt_msg(small.option(24000, "CE").token, 100.0, ist(11, 5, 2), 99.8, 100.2))
    assert small.track.executor.position is None and "more than options capital Rs 5,000.00" in small.text


def test_buy_only_lock_and_one_lot_still_apply(repos) -> None:
    rig = c3_rig(repos)
    ce = enter(rig, ist(10, 0))
    assert rig.track.executor.position.quantity == 75  # exactly 1 lot
    with pytest.raises(OptionsOrderLockError):
        rig.track.executor.buy_to_open(ce, 100, 100, ist(10, 6), None, "ltp")  # max 1 open
    pe = rig.option(24000, "PE")
    with pytest.raises(OptionsOrderLockError):
        rig.track.executor.sell_to_close(pe.trading_symbol, 100, 100, ist(10, 6), "TEST", "ltp")


def test_entry_window_still_applies(repos) -> None:
    rig = c3_rig(repos)
    rig.track.strategy.script[ist(14, 0)] = LONG  # known 14:05: after the 14:00 window
    rig.futures_candle(ist(14, 0))
    rig.send(index_msg(24010, ist(14, 5, 1)))
    rig.send(opt_msg(rig.option(24000, "CE").token, 100.0, ist(14, 5, 2), 99.8, 100.2))
    assert rig.track.executor.position is None and "outside options entry window" in rig.text


def test_restart_reloads_an_open_c3_position_without_a_stop(repos) -> None:
    rig = c3_rig(repos)
    enter(rig, ist(10, 0))
    again = c3_rig(repos)  # a restart the same day
    pos = again.track.executor.position
    assert pos is not None and pos.stop_loss is None and pos.target is None
    assert OptRig(repos).track.executor.position is None  # options_c does not pick it up


# ---------------------------------------------------------------- side by side with options_c

def c3_beside(day: TwoTracks, repos, settings, script, explode_at=None) -> IsolatedTrack:
    reporter = EventReporter(repos.audit_log, print_fn=day.lines.append, event_prefix="options_c3")
    track = OptionsTrack(settings, repos, day.universe, reporter, feed=GroupFeed(),
                         started_at=ist(9, 10), profile=OPTIONS_C3)
    strategy = ScriptedOptions(script)
    if explode_at is not None:
        real = strategy.evaluate_latest

        def evaluate(symbol, candles, now=None):
            if now is not None and now >= explode_at:
                raise RuntimeError("c3 bug!")
            return real(symbol, candles, now)

        strategy.evaluate_latest = evaluate  # type: ignore[method-assign]
    track.strategy = strategy  # type: ignore[assignment]
    track.start(ist(9, 10))
    track.subscribe()
    isolated = IsolatedTrack(track, reporter, max_errors=1, label=OPTIONS_C3.tag,
                             system_state=repos.system_state, disabled_key=OPTIONS_C3.disabled_key,
                             close_on_disable=True)
    day.session.side_tracks.append(isolated)
    return isolated


SCRIPT = {ist(10, 0): LONG, ist(11, 0): SHORT}


def test_full_day_options_c_and_c3_in_parallel(repos) -> None:
    settings = options_settings(paper_slippage_pct=0, options_c3_enabled=True)
    day = TwoTracks(repos, settings, dict(SCRIPT))
    c3 = c3_beside(day, repos, settings, dict(SCRIPT))
    day.run(ist(9, 14), ist(10, 10))
    # Both hold the SAME 24000 CE at the same time: one position record per track.
    held = {p.track: p.symbol for t in (OPTIONS_TRACK, OPTIONS_C3_TRACK) for p in repos.positions.find_open(track=t)}
    assert held == {OPTIONS_TRACK: day.ce.trading_symbol, OPTIONS_C3_TRACK: day.ce.trading_symbol}
    day.run(ist(10, 10, 10), ist(15, 31))

    c = repos.paper_trades.find_between(ist(0, 0), ist(23, 59), track=OPTIONS_TRACK)
    assert [(t.symbol[-7:], t.exit_reason) for t in c] == [("24000CE", "TARGET"), ("24000PE", "STOP_LOSS")]
    e = c3_trades(repos)
    assert [(t.symbol[-7:], t.exit_reason) for t in e] == [("24000CE", "TIME_STOP"), ("24000PE", "TIME_STOP")]
    assert e[0].entry_time == c[0].entry_time and e[0].entry_price == c[0].entry_price  # same fill model
    assert e[1].net_pnl < -500 < c[1].net_pnl  # without a stop the PUT lost more
    equity = repos.paper_trades.find_between(ist(0, 0), ist(23, 59))
    assert [(t.symbol, t.exit_reason) for t in equity] == [("SBIN", "TARGET")]
    assert c3.errors_total == 0 and day.isolated.errors_total == 0

    report = build_daily_report(repos, DAY, OPTIONS_C3_TRACK)
    assert len(report.trades) == 2 and report.entries == 2
    assert "NIFTY OPTIONS C3 (EXPERIMENT" in format_all_tracks(repos, DAY)
    beat = day.session.write_heartbeat(ist(15, 31))
    assert beat["track_options_c3"]["entries_today"] == 2 and beat["track_options_c3"]["experiment"] is True
    assert beat["track_options_c"]["experiment"] is False


def test_an_error_in_c3_switches_only_c3_off(repos) -> None:
    settings = options_settings(paper_slippage_pct=0, options_c3_enabled=True)
    day = TwoTracks(repos, settings, dict(SCRIPT))
    c3 = c3_beside(day, repos, settings, dict(SCRIPT), explode_at=ist(10, 25))  # while holding the CE
    day.run(ist(9, 14), ist(15, 31))  # must not raise

    assert c3.disabled_reason == "1 error in a row"
    state = repos.system_state.get(OPTIONS_C3.disabled_key)
    assert state["trade_date"] == DAY.isoformat()
    # Its open CALL was closed at the last known price; nothing more after that.
    assert [(t.symbol[-7:], t.exit_reason) for t in c3_trades(repos)] == [("24000CE", "TRACK_DISABLED")]
    assert repos.positions.find_open(track=OPTIONS_C3_TRACK) == []
    # options_c and equity: exactly as on a normal day.
    c = repos.paper_trades.find_between(ist(0, 0), ist(23, 59), track=OPTIONS_TRACK)
    assert [(t.symbol[-7:], t.exit_reason) for t in c] == [("24000CE", "TARGET"), ("24000PE", "STOP_LOSS")]
    equity = repos.paper_trades.find_between(ist(0, 0), ist(23, 59))
    assert [(t.symbol, t.exit_reason) for t in equity] == [("SBIN", "TARGET")]
    assert day.isolated.disabled_reason is None and day.isolated.errors_total == 0
    text = "\n".join(day.lines)
    assert "OPTIONS-C3 track error (RuntimeError: c3 bug!)" in text
    assert "OPTIONS-C3 track switched OFF for today: 1 error in a row. Equity and the other options " \
           "track continue." in text
    # A restart today does not start it again.
    with pytest.raises(RuntimeError, match="switched off earlier today"):
        _refuse_if_switched_off_today(repos, OPTIONS_C3, ist(15, 40))
    _refuse_if_switched_off_today(repos, OPTIONS_C3, ist(9, 0) + timedelta(days=1))  # tomorrow: fine


def test_market_feed_keeps_a_token_another_group_still_needs() -> None:
    feed = MarketFeed(MagicMock(), "api", ["3045"], ws_factory=MagicMock())
    ws = MagicMock()
    feed._ws, feed.connected = ws, True
    feed.set_group("options_strikes", 3, 2, ["A", "B"])
    feed.set_group("options_c3_strikes", 3, 2, ["B", "C"])
    ws.reset_mock()
    feed.set_group("options_strikes", 3, 2, ["A"])  # options_c no longer needs B; options_c3 does
    ws.unsubscribe.assert_not_called()
    feed.set_group("options_c3_strikes", 3, 2, ["C"])  # now nobody needs B
    ws.unsubscribe.assert_called_once_with("autotrade1", 3, [{"exchangeType": 2, "tokens": ["B"]}])


# ---------------------------------------------------------------- start-up summary and Telegram

def test_startup_summary_marks_the_experiment() -> None:
    off = format_settings_summary(options_settings())
    assert "Options C3 (EXPERIMENT): OFF" in off
    on = format_settings_summary(options_settings(options_c3_enabled=True))
    assert "OPTIONS C3 — EXPERIMENT: no stop-loss, no daily limit, paper only" in on
    assert "C3 capital         : Rs 200,000" in on and "C3 stop / target   : NONE" in on
    assert "C3 daily max loss  : NONE" in on


def test_telegram_entry_exit_and_summary_carry_the_c3_label(repos) -> None:
    alerts, sink, _ = manager(ist(10, 0))
    rig = c3_rig(repos)
    rig.track.reporter.listeners.append(alerts.on_report)
    ce = enter(rig, ist(10, 0))
    rig.send(opt_msg(ce.token, 104.0, ist(10, 50, 2), 103.8, 104.2))
    entry, exit_ = sink.messages
    assert "Options C3 (EXPERIMENT, no SL) | PAPER" in entry and "ENTRY BUY" in entry
    assert "NO stop-loss, NO target (experiment)" in entry
    assert "Options C3 (EXPERIMENT, no SL)" in exit_ and "TIME_STOP" in exit_
    alerts.daily_summary(OPTIONS_C3_TRACK, 1, 1, 300.0, 70.0, 230.0)
    assert "Options C3 (EXPERIMENT, no SL) | PAPER\nEnd-of-day summary" in sink.messages[-1]
    alerts.started(options_settings(options_c3_enabled=True), [EQUITY_TRACK, OPTIONS_C3_TRACK])
    assert "Options C3 capital: Rs 200,000.00 (EXPERIMENT" in sink.messages[-1]


def test_monitor_reports_c3_switched_off_and_its_pnl() -> None:
    from types import SimpleNamespace

    alerts = AlertManager(Captured())
    live = SimpleNamespace(engine=SimpleNamespace(executor=SimpleNamespace(realised_pnl_today=10.0)))
    c3 = SimpleNamespace(track=SimpleNamespace(executor=SimpleNamespace(realised_pnl_today=-900.0)),
                         disabled_reason=None)
    monitor = AlertMonitor(alerts, live, None, options_c3=c3)
    assert monitor.pnl_today() == {EQUITY_TRACK: 10.0, OPTIONS_C3_TRACK: -900.0}
    monitor._check_options(ist(10, 0))
    assert alerts.notifier.messages == []
    c3.disabled_reason = "1 error in a row"
    monitor._check_options(ist(10, 1))
    monitor._check_options(ist(10, 2))
    [message] = alerts.notifier.messages
    assert "Options C3 (EXPERIMENT, no SL) switched OFF for today" in message


# ---------------------------------------------------------------- settings and database

def test_options_c3_settings_defaults_and_blank_values() -> None:
    s = options_settings()
    assert s.options_c3_enabled is False and s.options_c3_capital == 200_000
    assert options_settings(options_c3_enabled="", options_c3_capital="").options_c3_capital == 200_000
    assert OPTIONS_C3.enabled(options_settings(options_c3_enabled=True)) is True
    assert OPTIONS_C3.daily_max_loss(s) is None and OPTIONS_C3.use_stops is False
    assert s.execution_mode == "paper"


def test_old_one_per_symbol_positions_index_is_replaced(db) -> None:
    from autotrade.db import mongo

    db[mongo.POSITIONS].create_index([("symbol", 1)], unique=True, name="uniq_symbol")
    mongo.ensure_indexes(db)
    info = db[mongo.POSITIONS].index_information()
    assert "uniq_symbol" not in info
    assert list(info["uniq_symbol_track"]["key"]) == [("symbol", 1), ("track", 1)]
    assert info["uniq_symbol_track"]["unique"] is True
