"""10 Dec 2026 fixes, part 1: daily loss pre-check margin (I17) and start-up state (I19).

The real 10 Dec numbers (options_c, lot 65, SL Rs 250, daily max loss Rs 500):
  trade 1  CE  entry 192.95, stop 189.10, exit 190.45 (best bid)  net Rs -238.98
  trade 2  PE  entry 164.80, stop 160.95, exit 160.10 (0.85 BELOW the stop)  net Rs -377.39
  -> day Rs -616.37: the daily max loss was broken by one trade.
With the pre-check, trade 2 would have been SKIPPED: 238.98 + (250.25 + charges + a
20% SL-fill margin of 50.05) is more than 500.
"""

from datetime import timedelta

import pytest

from autotrade.alerts.startup_state import collect_startup_state
from autotrade.db.models import EQUITY_TRACK, OPTIONS_C3_TRACK, OPTIONS_TRACK, Position
from autotrade.db.repositories import Repositories
from autotrade.options.executor import options_charge_rates
from autotrade.options.profiles import OPTIONS_C, OPTIONS_C3
from autotrade.risk.loss_precheck import worst_case_check
from autotrade.risk.risk_manager import MANUAL_KILL_SWITCH_KEY
from tests.live_fakes import ist
from tests.options_fakes import OptRig, options_settings
from tests.test_alerts import manager
from tests.test_loss_precheck import DEC_10, booked_loss, signal_and_tick

ALL_TRACKS = [EQUITY_TRACK, OPTIONS_TRACK, OPTIONS_C3_TRACK]


@pytest.fixture
def repos(db) -> Repositories:
    return Repositories.from_db(db)


# ---------------------------------------------------------------- FIX 1: the pre-check margin

def test_default_sl_slippage_buffer_is_20_percent() -> None:
    assert options_settings().options_sl_slippage_buffer_pct == 20.0
    assert options_settings(options_sl_slippage_buffer_pct="").options_sl_slippage_buffer_pct == 20.0


def test_10_dec_second_trade_is_blocked_with_the_real_numbers() -> None:
    settings = options_settings()
    rates = options_charge_rates(settings)
    check = worst_case_check("LONG", 164.80, 160.95, 65, -238.98, 500.0, rates,
                             settings.options_slippage_pct,
                             stop_buffer_pct=settings.options_sl_slippage_buffer_pct)
    assert check.stop_loss_rupees == 250.25  # (164.80 - 160.95) x 65
    assert check.slippage == 50.05  # 20% of the stop amount
    assert 65 < check.charges < 80
    assert check.worst_case == round(250.25 + check.charges + 50.05, 2)
    assert check.loss_if_stopped > 600  # 238.98 + ~372
    assert check.blocked
    # What really happened: the stop filled 0.85 below the stop price (Rs 55.25 extra).
    real_net = -377.39
    assert abs(real_net) - check.worst_case < 10  # the margin covers most of that slippage


def test_without_the_morning_loss_the_10_dec_trade_is_allowed() -> None:
    settings = options_settings()
    check = worst_case_check("LONG", 164.80, 160.95, 65, 0.0, 500.0, options_charge_rates(settings),
                             settings.options_slippage_pct, stop_buffer_pct=20.0)
    assert not check.blocked


def test_buffer_is_a_percentage_of_the_stop_amount_and_can_be_zero() -> None:
    settings = options_settings()
    rates = options_charge_rates(settings)
    zero = worst_case_check("LONG", 164.80, 160.95, 65, 0.0, 500.0, rates, 0.5, stop_buffer_pct=0)
    fifty = worst_case_check("LONG", 164.80, 160.95, 65, 0.0, 500.0, rates, 0.5, stop_buffer_pct=50)
    assert zero.slippage == 0 and abs(fifty.slippage - 250.25 / 2) <= 0.01


def test_options_track_uses_the_buffer_from_settings(repos) -> None:
    booked_loss(repos, OPTIONS_TRACK, -238.98)
    rig = OptRig(repos, day=DEC_10)
    signal_and_tick(rig)  # 1 lot of 75 at 150.20, stop 146.87 -> stop amount 249.75
    skipped = [line for line in rig.lines if "SKIPPED" in line]
    assert len(skipped) == 1 and "slippage Rs 49.95" in skipped[0]  # 20% of 249.75
    assert rig.track.executor.position is None


def test_bigger_buffer_blocks_a_trade_the_default_allows(repos) -> None:
    booked_loss(repos, OPTIONS_TRACK, -100.0)
    rig = OptRig(repos, day=DEC_10, settings=options_settings(options_sl_slippage_buffer_pct=100))
    signal_and_tick(rig)  # 100 + 249.75 + ~73 + 249.75 > 500
    assert rig.track.executor.position is None
    rig2 = OptRig(repos, day=DEC_10)  # same day and loss, default 20% margin
    assert rig2.track.executor.realised_pnl_today == -100.0
    signal_and_tick(rig2)  # 100 + 249.75 + ~73 + 49.95 < 500
    assert rig2.track.executor.position is not None


def test_options_c3_is_never_blocked_by_the_precheck(repos) -> None:
    booked_loss(repos, OPTIONS_C3_TRACK, -9000.0)
    rig = OptRig(repos, day=DEC_10, profile=OPTIONS_C3,
                 settings=options_settings(options_c3_enabled=True, options_sl_slippage_buffer_pct=200))
    alerts, sink, _ = manager(ist(10, 5, day=DEC_10))
    rig.track.reporter.listeners.append(alerts.on_report)
    signal_and_tick(rig)
    assert rig.track.executor.position is not None and rig.track.stopped_reason is None
    assert not any("pre-check" in line or "SKIPPED" in line for line in rig.lines)
    assert not any("BLOCKED" in m for m in sink.messages)


# ---------------------------------------------------------------- FIX 1: deduplicated Telegram alert

def test_blocked_entry_sends_one_deduplicated_telegram_alert(repos) -> None:
    booked_loss(repos, OPTIONS_TRACK, -238.98)
    alerts, sink, clock = manager(ist(10, 5, day=DEC_10), trades=False)  # even with trade alerts OFF
    reason = "daily loss pre-check: realised today Rs -238.98, worst case ..."
    assert alerts.entry_blocked(OPTIONS_TRACK, reason)
    clock.now = ist(10, 20, day=DEC_10)
    assert not alerts.entry_blocked(OPTIONS_TRACK, reason)  # within 30 minutes: only counted
    clock.now = ist(10, 36, day=DEC_10)
    assert alerts.entry_blocked(OPTIONS_TRACK, reason)  # reminder with the count
    assert len(sink.messages) == 2
    assert "Options (C)" in sink.messages[0] and "BLOCKED by the daily loss pre-check" in sink.messages[0]
    assert "3 entries blocked today" in sink.messages[1]


def test_blocked_entry_alert_comes_from_the_track_skip_event(repos) -> None:
    booked_loss(repos, OPTIONS_TRACK, -238.98)
    rig = OptRig(repos, day=DEC_10)
    alerts, sink, _ = manager(ist(10, 5, day=DEC_10), trades=False)
    rig.track.reporter.listeners.append(alerts.on_report)
    signal_and_tick(rig)
    assert len(sink.messages) == 1
    assert "BLOCKED by the daily loss pre-check" in sink.messages[0] and "Rs -238.98" in sink.messages[0]


# ---------------------------------------------------------------- FIX 1: the daily stop always fires

def test_daily_stop_fires_at_start_up_when_the_saved_state_is_missing(repos) -> None:
    booked_loss(repos, OPTIONS_TRACK, -616.37)  # e.g. the stop flag could not be saved (DB down)
    rig = OptRig(repos, day=DEC_10)
    assert rig.track.stopped_reason and "Rs -616.37" in rig.track.stopped_reason
    assert repos.system_state.get(OPTIONS_C.daily_stop_key)["trade_date"] == DEC_10.isoformat()


def test_daily_stop_fires_on_any_step_once_the_loss_reaches_the_limit(repos) -> None:
    rig = OptRig(repos, day=DEC_10)
    rig.track.executor.realised_pnl_today = -500.0  # exactly the limit, however it got there
    rig.track.step(ist(10, 0, day=DEC_10))
    assert rig.track.stopped_reason is not None
    signal_and_tick(rig)
    assert rig.track.executor.position is None and "options track stopped" in rig.text


def test_options_c3_never_stops_for_the_day(repos) -> None:
    rig = OptRig(repos, day=DEC_10, profile=OPTIONS_C3, settings=options_settings(options_c3_enabled=True))
    rig.track.executor.realised_pnl_today = -50_000.0
    rig.track.step(ist(10, 0, day=DEC_10))
    rig.track.exit_step(ist(10, 0, 1, day=DEC_10))
    assert rig.track.stopped_reason is None


# ---------------------------------------------------------------- FIX 3: start-up state

def _day_with_history(repos: Repositories) -> None:
    booked_loss(repos, OPTIONS_TRACK, -238.98)
    booked_loss(repos, OPTIONS_TRACK, -377.39)
    booked_loss(repos, EQUITY_TRACK, 120.50)
    repos.system_state.set(OPTIONS_C.daily_stop_key, {"trade_date": DEC_10.isoformat(),
                                                      "reason": "loss Rs -616.37 after charges"})
    repos.positions.upsert(Position(symbol="NIFTY15DEC2625900PE", quantity=65, avg_price=150.0,
                                    opened_at=ist(13, 0, day=DEC_10), track=OPTIONS_C3_TRACK))


def test_startup_state_per_track(repos) -> None:
    _day_with_history(repos)
    states = {s.track: s for s in collect_startup_state(repos, options_settings(), ALL_TRACKS,
                                                        ist(13, 4, day=DEC_10))}
    assert states[OPTIONS_TRACK].net_pnl == -616.37 and states[OPTIONS_TRACK].trades == 2
    assert states[OPTIONS_TRACK].kill_switch and "daily max loss" in states[OPTIONS_TRACK].kill_switch
    assert states[EQUITY_TRACK].net_pnl == 120.50 and states[EQUITY_TRACK].kill_switch is None
    assert states[OPTIONS_C3_TRACK].open_positions == ["NIFTY15DEC2625900PE"]
    assert states[OPTIONS_C3_TRACK].kill_switch is None  # no daily limit for the experiment


def test_bot_started_message_lists_every_track_and_kill_switch_alert_is_immediate(repos) -> None:
    _day_with_history(repos)
    settings = options_settings(options_c3_enabled=True)
    states = collect_startup_state(repos, settings, ALL_TRACKS, ist(13, 4, day=DEC_10))
    alerts, sink, _ = manager(ist(13, 4, day=DEC_10))
    alerts.started(settings, ALL_TRACKS, states)
    started = sink.messages[0]
    assert "Bot STARTED" in started
    assert "Options (C):" in started and "P&L today: Rs -616.37 after charges (2 closed trades)" in started
    assert "Kill switch: ON" in started and "Equity (A):" in started and "Rs +120.50" in started
    assert "Open positions: NIFTY15DEC2625900PE" in started

    assert alerts.startup_kill_switches(states) == 1  # sent at once, not after the first check
    assert "KILL SWITCH ON (daily loss limit)" in sink.messages[1] and "Already ON at start-up" in sink.messages[1]
    # The monitor finds the same stop a moment later: not sent twice.
    assert not alerts.kill_switch("daily loss limit", OPTIONS_TRACK, {OPTIONS_TRACK: -616.37})
    assert len(sink.messages) == 2


def test_equity_loss_over_the_limit_counts_as_kill_switch_on(repos) -> None:
    booked_loss(repos, EQUITY_TRACK, -2500.0)  # 2% of Rs 1,00,000 = Rs 2,000 limit
    states = collect_startup_state(repos, options_settings(), [EQUITY_TRACK], ist(10, 0, day=DEC_10))
    assert states[0].kill_switch and "daily loss limit" in states[0].kill_switch


def test_manual_kill_switch_at_start_up_is_one_system_alert(repos) -> None:
    repos.system_state.set(MANUAL_KILL_SWITCH_KEY, True)
    states = collect_startup_state(repos, options_settings(), ALL_TRACKS, ist(10, 0, day=DEC_10))
    assert all(s.kill_switch == "manual kill switch" for s in states)
    alerts, sink, _ = manager(ist(10, 0, day=DEC_10))
    assert alerts.startup_kill_switches(states) == 1
    assert "KILL SWITCH ON (manual)" in sink.messages[0] and "System" in sink.messages[0]


def test_startup_state_never_raises_when_mongodb_fails(repos) -> None:
    class Broken:
        def __getattr__(self, name):
            raise RuntimeError("MongoDB down")

    states = collect_startup_state(Broken(), options_settings(), [EQUITY_TRACK], ist(10, 0, day=DEC_10))
    assert states[0].error and "state unknown" in states[0].lines()[1]


def test_kill_switch_alert_is_sent_again_on_another_day() -> None:
    alerts, sink, clock = manager(ist(10, 0, day=DEC_10))
    assert alerts.kill_switch("daily loss limit", OPTIONS_TRACK, {})
    clock.now = ist(10, 0, day=DEC_10 + timedelta(days=1))
    assert alerts.kill_switch("daily loss limit", OPTIONS_TRACK, {})
    assert len(sink.messages) == 2
