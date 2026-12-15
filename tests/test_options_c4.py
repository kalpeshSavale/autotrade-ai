"""options_c4 (trend continuation) as a track: entry limits, the options_c2 exits with its own
numbers, its own journal, restart safety and the expiry-day modes. PAPER ONLY, fake ticks."""

from datetime import date, datetime, time, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from autotrade.alerts.manager import AlertManager
from autotrade.alerts.monitor import AlertMonitor
from autotrade.config import Settings
from autotrade.db.guard import DatabaseUnavailable
from autotrade.db.models import EQUITY_TRACK, OPTIONS_C4_TRACK, OPTIONS_TRACKS, Candle, Signal
from autotrade.db.repositories import Repositories
from autotrade.journal.skip_codes import skip_code
from autotrade.options.contracts import OptionsUniverse, build_universe
from autotrade.options.option_candles import build_recorder
from autotrade.options.profiles import OPTIONS_C2, OPTIONS_C4, PROFILES
from autotrade.options.setup import TRACK_CLASSES, shared_parts
from autotrade.options.shared_feed import OptionsShared
from autotrade.options.track_c2 import OptionsC2Track
from autotrade.options.track_c4 import OptionsC4Track
from autotrade.panel.settings_form import group
from autotrade.risk.settings_validator import options_c4_risk, worst_case_conflicts
from autotrade.settings_summary import format_settings_summary
from autotrade.strategy.trend_continuation import TrendContinuationStrategy
from autotrade.timeutils import UTC
from tests.conftest import FAKE_SECRETS
from tests.live_fakes import DAY, ist
from tests.options_fakes import GroupFeed, OptRig, options_settings, scrip_rows
from tests.test_alerts import Captured
from tests.test_options_c2 import enter, future, history, price_at_gain, signal, tick
from tests.test_options_c3 import LONG, SHORT
from tests.test_scripts import load_script
from tests.test_trend_continuation import random_candles

EXPIRY = date(2026, 12, 15)  # a Tuesday: NIFTY weekly expiry
ALWAYS_NEW_LEG = datetime.max.replace(tzinfo=UTC)


@pytest.fixture
def repos(db) -> Repositories:
    return Repositories.from_db(db)


@pytest.fixture
def new_leg_every_time(monkeypatch) -> None:
    """Switch off "one entry per trend leg" for tests of the OTHER limits."""
    monkeypatch.setattr("autotrade.options.track_c4.current_leg_start", lambda candles, cfg: ALWAYS_NEW_LEG)


def c4_rig(repos, **settings) -> OptRig:
    return OptRig(repos, profile=OPTIONS_C4, history=history(), settings=options_settings(**settings))


def lose(rig: OptRig, contract, at) -> None:
    """Exit through the hard cap (premium loss of Rs 1500 on 75 units = 20 rupees)."""
    tick(rig, contract, 79.0, at)
    assert rig.track.executor.position is None, rig.text


def skipped(repos) -> list[Signal]:
    return [s for s in repos.signals.find_between(ist(0, 0), ist(23, 59), track=OPTIONS_C4_TRACK)
            if s.outcome == "SKIPPED"]


# ---------------------------------------------------------------- profile and settings

def test_on_by_default_with_the_agreed_numbers() -> None:
    s = Settings(_env_file=None, **FAKE_SECRETS)
    assert OPTIONS_C4.enabled(s) and s.execution_mode == "paper"
    assert OPTIONS_C4.capital(s) == 50_000 and OPTIONS_C4.daily_max_loss(s) == 2000
    assert (s.options_c4_entry_start_time, s.options_c4_entry_end_time) == (time(9, 30), time(14, 0))
    assert (s.options_c4_max_trades_per_day, s.options_c4_cooldown_candles) == (3, 3)
    assert s.c4_expiry_day_mode == "next_expiry"
    assert PROFILES[OPTIONS_C4_TRACK] is OPTIONS_C4 and OPTIONS_C4.off_for_day_on_error
    assert OPTIONS_C4_TRACK in OPTIONS_TRACKS and TRACK_CLASSES[OPTIONS_C4_TRACK] is OptionsC4Track


def test_exit_settings_start_equal_to_options_c2_but_are_separate() -> None:
    s = Settings(_env_file=None, **FAKE_SECRETS, options_c4_max_stop_pts=50)
    for name in ("atr_mult", "min_stop_pts", "max_loss_rupees", "breakeven_at_r", "trail_lock_pct", "time_stop_min",
                 "time_stop_min_r", "daily_max_loss", "max_trades_per_day", "sl_slippage_buffer_pct", "capital"):
        assert getattr(s, f"options_c4_{name}") == getattr(s, f"options_c2_{name}"), name
    assert (s.options_c4_max_stop_pts, s.options_c2_max_stop_pts) == (50, 60)


@pytest.mark.parametrize("bad", [{"options_c4_min_stop_pts": 70}, {"options_c4_rsi_long_min": 80},
                                 {"options_c4_rsi_short_min": 50}, {"c4_expiry_day_mode": "tomorrow"},
                                 {"options_c4_entry_end_time": "15:30"}, {"options_c4_entry_start_time": "14:30"},
                                 {"options_c4_max_trades_per_day": 0}, {"options_c4_cooldown_candles": -1}])
def test_bad_settings_are_refused(bad) -> None:
    with pytest.raises(ValueError):
        options_settings(**bad)


def test_every_c4_setting_is_in_the_panel_and_the_summary() -> None:
    names = {n for n in Settings.model_fields if n.startswith("options_c4_") or n == "c4_expiry_day_mode"}
    assert set(group("options_c4").fields) == names
    text = format_settings_summary(Settings(_env_file=None, **FAKE_SECRETS))
    assert "OPTIONS C4" in text and "1 entry per trend leg" in text and "on an expiry day: next_expiry" in text


def test_worst_case_validator_covers_c4() -> None:
    assert options_c4_risk(options_settings()).ok
    conflict = options_settings(options_c4_daily_max_loss=1000)  # one trade can lose Rs 1500 + costs
    assert [r.track for r in worst_case_conflicts(conflict)] == [OPTIONS_C4_TRACK]
    assert worst_case_conflicts(options_settings(options_c4_daily_max_loss=1000, options_c4_enabled=False)) == []


# ---------------------------------------------------------------- the real rules on a live track

def test_a_real_signal_from_closed_candles_buys_the_atm_option(repos) -> None:
    """Real strategy (not scripted): candle by candle, the track signals on exactly the candle the
    rules say, and buys 1 lot of the ATM CALL / PUT."""
    frame = random_candles(3)
    window = [s for s in TrendContinuationStrategy().generate_signals("F", frame)
              if time(9, 30) <= (s.timestamp + timedelta(minutes=5)).astimezone(ist(0, 0).tzinfo).time() <= time(14, 0)]
    first = window[0]
    day = first.timestamp.astimezone(ist(0, 0).tzinfo).date()
    rig = OptRig(repos, profile=OPTIONS_C4, settings=options_settings(), day=day, real_strategy=True,
                 history=frame[frame["timestamp"] < first.timestamp - timedelta(minutes=10)])
    start = first.timestamp - timedelta(minutes=10)
    for _, row in frame[(frame["timestamp"] >= start) & (frame["timestamp"] <= first.timestamp)].iterrows():
        assert rig.track.pending_entry is None
        rig.track._on_candle(Candle(symbol=rig.track.future_symbol, interval="FIVE_MINUTE", **{
            **row.to_dict(), "timestamp": row["timestamp"].to_pydatetime(), "volume": int(row["volume"])}), False)
    pending = rig.track.pending_entry
    assert pending is not None, rig.text
    assert pending.signal.side == first.side and pending.option_type == ("CE" if first.side == "LONG" else "PE")
    [saved] = repos.signals.find_between(first.timestamp, first.timestamp, track=OPTIONS_C4_TRACK)
    assert saved.strategy == OPTIONS_C4.strategy_name and "pullback to EMA 9" in saved.reason
    [stat] = repos.batch_stats.find_between(pending.known_at, pending.known_at, OPTIONS_C4_TRACK)
    assert stat.conditions["all_long" if first.side == "LONG" else "all_short"] == 1 and stat.signals == 1


def test_entry_is_one_lot_buy_only_with_the_c2_stop_plan(repos) -> None:
    rig = c4_rig(repos)
    contract = enter(rig)
    pos, plan = rig.track.executor.position, rig.track.plan
    assert isinstance(rig.track, OptionsC2Track) and pos.quantity == contract.lot_size
    assert plan.stop_points == pytest.approx(37.71, abs=0.01) and plan.hard_cap_rupees == 1500
    [order] = repos.paper_orders.collection.find()
    assert (order["side"], order["track"]) == ("BUY", OPTIONS_C4_TRACK)
    assert [p.symbol for p in repos.positions.find_open(track=OPTIONS_C4_TRACK)] == [contract.trading_symbol]


def test_c4_uses_its_own_exit_numbers(repos) -> None:
    rig = c4_rig(repos, options_c4_atr_mult=2.0, options_c4_max_stop_pts=50, options_c4_max_loss_rupees=900)
    enter(rig)
    assert rig.track.plan.stop_points == 50 and rig.track.plan.hard_cap_rupees == 900


@pytest.mark.parametrize("how, reason", [("futures", "AUTO_STOP"), ("cap", "HARD_CAP"), ("trail", "TRAIL_STOP"),
                                         ("time", "TIME_STOP"), ("cross", "OPPOSITE_CROSS"),
                                         ("clock", "SQUARE_OFF")])
def test_exits_are_the_c2_exits(repos, how, reason) -> None:
    rig = c4_rig(repos)
    ce = enter(rig)
    if how == "futures":
        future(rig, rig.track.plan.futures_stop, ist(10, 7))
        tick(rig, ce, 90.0, ist(10, 7, 2))
    elif how == "cap":
        tick(rig, ce, 79.0, ist(10, 7))
    elif how == "trail":
        tick(rig, ce, price_at_gain(rig.track.plan, 2.0), ist(10, 7))
        tick(rig, ce, 104.0, ist(10, 9))
    elif how == "time":
        tick(rig, ce, 100.0, ist(10, 51))
    elif how == "cross":
        rig.track.strategy.script[ist(10, 10)] = (None, {"short_cross": True})
        rig.futures_candle(ist(10, 10))
        tick(rig, ce, 99.0, ist(10, 15, 5))
    else:
        tick(rig, ce, price_at_gain(rig.track.plan, 0.8), ist(10, 45))  # above 0.5R: no time stop
        tick(rig, ce, price_at_gain(rig.track.plan, 0.8), ist(15, 15))
    [trade] = repos.paper_trades.find_between(ist(0, 0), ist(23, 59), track=OPTIONS_C4_TRACK)
    assert trade.exit_reason == reason and trade.details["plan"]["exit_reason"] == reason


# ---------------------------------------------------------------- limits

@pytest.mark.parametrize("start, entered", [((9, 20), False), ((9, 25), True), ((13, 50), True), ((14, 0), False)])
def test_entry_window_0930_to_1400(repos, start, entered) -> None:
    rig = c4_rig(repos)
    signal(rig, ist(*start))
    assert (rig.track.executor.position is not None) == entered
    if not entered:
        assert [s.skip_code for s in skipped(repos)] == ["TIME_WINDOW"]


def test_c4_window_is_not_the_window_of_the_other_tracks(repos) -> None:
    rig = c4_rig(repos, options_c4_entry_start_time="10:30")
    signal(rig, ist(10, 0))
    assert "entry window 10:30-14:00" in skipped(repos)[0].skip_reason


def test_three_full_candles_wait_after_an_exit(repos, new_leg_every_time) -> None:
    rig = c4_rig(repos)
    lose(rig, enter(rig, ist(10, 0)), ist(10, 7))  # exit inside the 10:05 candle: free again from 10:25
    signal(rig, ist(10, 15))  # closes 10:20: too early
    assert rig.track.executor.position is None
    [skip] = skipped(repos)
    assert skip.skip_code == "COOLDOWN" and "until 10:25" in skip.skip_reason
    rig.track.daily_max_loss = 100_000  # only the waiting time is tested here
    enter(rig, ist(10, 20))  # closes 10:25: allowed


def test_at_most_three_trades_per_day(repos, new_leg_every_time) -> None:
    rig = c4_rig(repos, options_c4_cooldown_candles=0)
    for hour in (10, 11, 12):
        ce = enter(rig, ist(hour, 0))
        tick(rig, ce, price_at_gain(rig.track.plan, 2.0), ist(hour, 7))
        tick(rig, ce, 104.0, ist(hour, 8))
        assert rig.track.executor.position is None
    signal(rig, ist(13, 0))
    assert rig.track.executor.position is None
    assert skipped(repos)[-1].skip_code == "MAX_TRADES"


def test_one_entry_per_trend_leg_until_the_emas_cross_again(repos) -> None:
    rig = c4_rig(repos, options_c4_cooldown_candles=0)
    rig.track.daily_max_loss = 100_000
    for i in range(6):  # rising futures: a new up leg
        rig.futures_candle(ist(9, 15) + timedelta(minutes=5 * i), 24010 + 10 * i)
    lose(rig, enter(rig, ist(10, 0)), ist(10, 7))
    signal(rig, ist(10, 30))
    assert rig.track.executor.position is None and skipped(repos)[-1].skip_code == "LEG_USED"
    for i in range(8):  # falling futures: EMA 9 crosses below EMA 21 -> a new leg
        rig.futures_candle(ist(10, 40) + timedelta(minutes=5 * i), 23990 - 15 * i)
    enter(rig, ist(11, 30), side=SHORT)


def test_a_skipped_signal_does_not_use_up_the_leg(repos) -> None:
    rig = c4_rig(repos)
    signal(rig, ist(9, 20))  # before the window
    assert skipped(repos) and rig.track.last_entry is None
    enter(rig, ist(10, 0))


def test_daily_max_loss_and_open_risk_precheck(repos, new_leg_every_time) -> None:
    rig = c4_rig(repos, options_c4_cooldown_candles=0)
    lose(rig, enter(rig, ist(10, 0)), ist(10, 7))  # about Rs -1,650 with charges
    signal(rig, ist(11, 0))  # R ~1,400 more could break the Rs 2,000 limit
    assert rig.track.executor.position is None
    assert skipped(repos)[-1].skip_code == "daily_loss_precheck"
    rig.track.executor.realised_pnl_today = -2001.0
    rig.track.step(ist(11, 10))
    assert repos.system_state.get("options_c4_daily_stop")["trade_date"] == DAY.isoformat()
    assert repos.system_state.get("options_c2_daily_stop") is None
    assert rig.track.stopped_reason and skip_code(rig.track._entry_block_reason(ist(11, 10))) == "DAILY_LOSS"


# ---------------------------------------------------------------- restart safety

def test_restart_remembers_the_last_entry_and_exit(repos) -> None:
    rig = c4_rig(repos)
    lose(rig, enter(rig, ist(10, 0)), ist(10, 7))
    again = c4_rig(repos)
    again.track.start(ist(10, 10))
    assert again.track.last_entry is not None and again.track.last_exit == ist(10, 7)
    assert skip_code(again.track._entry_block_reason(ist(10, 15))) == "COOLDOWN"
    assert skip_code(again.track._entry_block_reason(ist(11, 0))) == "LEG_USED"  # still the same trend


def test_no_entries_while_the_last_trade_is_unknown(repos, monkeypatch) -> None:
    rig = c4_rig(repos)

    def down(*args, **kwargs):
        raise DatabaseUnavailable("MongoDB is down")

    monkeypatch.setattr(type(repos.paper_trades), "find_between", down)
    rig.track._past_loaded = False
    assert "last options_c4 trade is not known" in rig.track._entry_block_reason(ist(10, 0))
    monkeypatch.undo()
    assert rig.track._entry_block_reason(ist(10, 0)) is None  # read again as soon as MongoDB is back


def test_near_misses_and_candle_line_use_the_c4_conditions(repos) -> None:
    rig = c4_rig(repos)
    flags = {"trend_up": True, "pullback": True, "resume_up": True, "above_vwap": True, "rsi_ok": True}
    rig.track.strategy.script[ist(10, 0)] = (None, flags)
    rig.futures_candle(ist(10, 0))
    [line] = [x for x in rig.lines if "NEAR MISS" in x]
    assert line.startswith("OPTIONS-C4") and "LONG NIFTY29DEC26FUT (failed: volume multiple)" in line
    assert "pullback: 1, resume: 1" in rig.text


# ---------------------------------------------------------------- expiry day

def universe(mode: str, day: date = EXPIRY) -> OptionsUniverse:
    return build_universe(scrip_rows(), day, same_day_expiry=mode == "same")


def test_next_expiry_and_same_day_universe() -> None:
    assert universe("next_expiry").expiry == date(2026, 12, 22) and universe("next_expiry").expiry_day
    assert universe("same").expiry == EXPIRY
    before = date(2026, 12, 14)  # not an expiry day: the mode makes no difference
    assert universe("same", before).expiry == universe("next_expiry", before).expiry == EXPIRY
    assert not universe("same", before).expiry_day


def expiry_rig(repos, mode: str) -> OptRig:
    rig = OptRig(repos, profile=OPTIONS_C4, settings=options_settings(c4_expiry_day_mode=mode), day=EXPIRY,
                 same_day_expiry=mode == "same")
    frame = history()
    frame["timestamp"] += EXPIRY - DAY
    rig.track.load_history(frame)
    return rig


@pytest.mark.parametrize("mode, expiry", [("next_expiry", "2026-12-22"), ("same", "2026-12-15")])
def test_contract_bought_on_an_expiry_day(repos, mode, expiry) -> None:
    rig = expiry_rig(repos, mode)
    signal(rig, ist(10, 0, day=EXPIRY))
    pos = rig.track.executor.position
    assert pos is not None, rig.text
    assert pos.contract.expiry.isoformat() == expiry
    assert pos.entry_snapshot["expiry_day"] is True and "today is an options expiry day" in rig.text


def test_skip_mode_takes_no_trades_on_an_expiry_day_only(repos) -> None:
    rig = expiry_rig(repos, "skip")
    signal(rig, ist(10, 0, day=EXPIRY))
    assert rig.track.executor.position is None
    [skip] = repos.signals.find_between(ist(0, 0, day=EXPIRY), ist(23, 0, day=EXPIRY), track=OPTIONS_C4_TRACK)
    assert skip.skip_code == "EXPIRY_DAY"
    normal_day = c4_rig(repos, c4_expiry_day_mode="skip")
    enter(normal_day)


def test_same_mode_never_replaces_the_strikes_of_the_other_tracks() -> None:
    holder, feed, s = OptionsShared(), GroupFeed(), options_settings()
    shared, ltp = shared_parts(holder, s, universe("next_expiry"), MagicMock(), feed, "options_c")
    own, own_ltp = shared_parts(holder, s, universe("same"), MagicMock(), feed, "options_c4")
    assert own is not shared and own_ltp is ltp  # still ONE index price poller
    shared.update(24000.0, ist(10, 0, day=EXPIRY))
    own.update(24000.0, ist(10, 0, day=EXPIRY))
    assert set(feed.groups) == {"options_strikes", "options_strikes_options_c4"}
    assert not set(shared.tokens) & set(own.tokens)
    assert set(shared.tokens) == set(feed.groups["options_strikes"][2])


def test_only_c4_can_ever_get_a_same_day_contract(repos) -> None:
    """The mode belongs to options_c4: the other tracks always use the next expiry."""
    from autotrade.options import setup
    seen = {}

    def fake_universe(rows, today, underlying, roll, holidays, same_day_expiry=False):
        seen[current] = same_day_expiry
        raise RuntimeError("stop here")

    original, setup.build_universe = setup.build_universe, fake_universe
    try:
        for current, profile in PROFILES.items():
            with pytest.raises(RuntimeError, match="stop here"):
                setup.build_options_track(options_settings(c4_expiry_day_mode="same"), repos, [], None, None, None,
                                          ist(9, 0, day=EXPIRY), profile=profile)
    finally:
        setup.build_universe = original
    assert seen == {"options_c": False, "options_c2": False, "options_c3": False, "options_c4": True}


def test_chart_candles_cover_every_universe(db) -> None:
    recorder = build_recorder([universe("next_expiry"), universe("same")], db)
    expiries = {s[5:12] for s in recorder.token_to_symbol.values()}
    assert expiries == {"15DEC26", "22DEC26"}


# ---------------------------------------------------------------- runner, alerts

def test_version_parameters_hold_the_entry_limits_and_exits() -> None:
    script = load_script("run_paper_trader")
    s = options_settings()
    c2, c4 = script.exit_params(OPTIONS_C2, s), script.exit_params(OPTIONS_C4, s)
    assert set(c2) == {"atr_mult", "min_stop_pts", "max_stop_pts", "max_loss_rupees", "breakeven_at_r",
                       "trail_lock_pct", "time_stop_min", "time_stop_min_r"}  # unchanged: same c2 version id
    assert c2.items() <= c4.items()
    assert (c4["entry_window"], c4["cooldown_candles"], c4["expiry_day_mode"]) == ("09:30-14:00", 3, "next_expiry")
    assert script.exit_params(PROFILES["options_c3"], s) is None


def test_monitor_reports_c4_daily_stop_and_switch_off_once() -> None:
    alerts = AlertManager(Captured())
    live = SimpleNamespace(engine=SimpleNamespace(executor=SimpleNamespace(realised_pnl_today=0.0)))
    c4 = SimpleNamespace(track=SimpleNamespace(executor=SimpleNamespace(realised_pnl_today=-2100.0),
                                               stopped_reason="loss Rs -2,100.00"), disabled_reason="1 error in a row")
    monitor = AlertMonitor(alerts, live, None, options_c4=c4)
    assert monitor.pnl_today() == {EQUITY_TRACK: 0.0, OPTIONS_C4_TRACK: -2100.0}
    monitor._check_options(ist(10, 1))
    monitor._check_options(ist(10, 2))
    assert len(alerts.notifier.messages) == 2
    assert any("Options C4 stopped for the rest of the day" in m for m in alerts.notifier.messages)
    assert any("Options C4 (trend continuation) switched OFF" in m for m in alerts.notifier.messages)


def test_started_message_names_the_c4_capital() -> None:
    alerts = AlertManager(Captured())
    alerts.started(options_settings(), [EQUITY_TRACK, OPTIONS_C4_TRACK])
    assert "Options C4 capital: Rs 50,000" in alerts.notifier.messages[0]


@pytest.mark.parametrize("text, code", [("cooldown: waiting 3 full candles after the last exit", "COOLDOWN"),
                                        ("trend leg already used: max 1 entry", "LEG_USED"),
                                        ("options expiry day: options_c4 takes no new trades", "EXPIRY_DAY")])
def test_skip_codes(text, code) -> None:
    assert skip_code(text) == code


def test_long_and_short_map_to_call_and_put(repos, new_leg_every_time) -> None:
    for start, side, kind in ((ist(10, 0), LONG, "CE"), (ist(12, 0), SHORT, "PE")):
        rig = c4_rig(repos)
        assert enter(rig, start, side).option_type == kind
        rig.track.close_now(start + timedelta(minutes=10), "KILL_SWITCH")
