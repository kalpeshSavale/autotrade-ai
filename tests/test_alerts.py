"""Telegram alert messages: wording, de-duplication, problem/resolved, trade and summary alerts,
the monitor (feed, kill switches, options, warm-up) and the main-loop watchdog."""

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from autotrade.alerts.manager import AlertManager
from autotrade.alerts.monitor import AlertMonitor, LoopWatchdog
from autotrade.config import Settings
from autotrade.db.models import EQUITY_TRACK, OPTIONS_TRACK
from autotrade.db.repositories import Repositories
from autotrade.engine.warmup_retry import WarmupRetrier
from autotrade.log_redaction import register_secrets
from tests.conftest import FAKE_SECRETS
from tests.live_fakes import INSTRUMENTS, ist
from tests.options_fakes import OptRig, opt_msg
from tests.test_live_session import make_session
from tests.test_options_track import enter

TOKEN = "123456789:AAHfakeFAKEfakeFAKEfakeFAKEfake_tok-en"


class Captured:
    """A notifier that just remembers the messages."""

    enabled = True

    def __init__(self) -> None:
        self.messages: list[str] = []

    def send(self, text: str) -> bool:
        from autotrade.log_redaction import redact_text

        self.messages.append(redact_text(text))  # the real notifier redacts too
        return True

    def close(self, timeout: float = 10.0) -> None:
        pass

    @property
    def text(self) -> str:
        return "\n---\n".join(self.messages)


class Clock:
    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now


def manager(start=None, trades=True):
    clock = Clock(start or ist(10, 0))
    sink = Captured()
    return AlertManager(sink, trades=trades, clock=clock), sink, clock


@pytest.fixture
def repos(db) -> Repositories:
    return Repositories.from_db(db)


# ---------------------------------------------------------------- format

def test_every_message_has_ist_time_track_and_paper_label() -> None:
    alerts, sink, _ = manager(ist(10, 35))
    alerts.send("Hello", ["line 1"], EQUITY_TRACK)
    alerts.send("Hi", [], OPTIONS_TRACK)
    alerts.send("System thing")
    assert sink.messages[0] == "10:35 IST | Equity (A) | PAPER\nHello\nline 1"
    assert sink.messages[1].startswith("10:35 IST | Options (C) | PAPER")
    assert sink.messages[2].startswith("10:35 IST | System | PAPER")


def test_started_and_stopped_messages() -> None:
    alerts, sink, _ = manager(ist(9, 5))
    settings = Settings(_env_file=None, **FAKE_SECRETS, capital=20000, options_track_enabled=True)
    alerts.started(settings, [EQUITY_TRACK, OPTIONS_TRACK])
    alerts.stopped("market closed (15:30 IST)", error=False, pnl={EQUITY_TRACK: 120.5, OPTIONS_TRACK: -80})
    alerts.stopped("error (ValueError: boom)", error=True)
    start, normal, error = sink.messages
    for expected in ["Bot STARTED", "Mode: PAPER", "Equity capital: Rs 20,000.00",
                     "Options capital: Rs 20,000.00", "Tracks: Equity (A), Options (C)",
                     "Trade alerts: ON"]:
        assert expected in start
    assert "Bot STOPPED (normal)" in normal and "Equity (A) P&L today: Rs +120.50" in normal
    assert "Options (C) P&L today: Rs -80.00" in normal
    assert "Bot STOPPED (ERROR)" in error and "ValueError: boom" in error


def test_no_secret_ever_reaches_a_message() -> None:
    register_secrets(TOKEN, *FAKE_SECRETS.values())
    alerts, sink, _ = manager()
    alerts.login_failed(f"bad pin {FAKE_SECRETS['angel_pin']} token {TOKEN}")
    alerts.database_event("down", {"error": f"auth failed for {FAKE_SECRETS['mongodb_uri']}"})
    alerts.send("x", [f"Authorization: Bearer eyJhbGciOiJIUzUxMiJ9.eyJzdWIiOiJ4In0.abc123def"])
    alerts.stopped(f"error (api key {FAKE_SECRETS['angel_api_key']})", error=True)
    for secret in [TOKEN, "fake-pin-9876", "fake-db-password", "fake-api-key-123", "eyJhbGci"]:
        assert secret not in sink.text, secret


# ---------------------------------------------------------------- de-duplication

def test_same_problem_at_most_once_every_10_minutes_then_resolved() -> None:
    alerts, sink, clock = manager(ist(10, 0))
    assert alerts.problem("feed", "Price feed DOWN", ["no prices"]) is True
    for minutes in (1, 5, 9):
        clock.now = ist(10, minutes)
        assert alerts.problem("feed", "Price feed DOWN") is False
    clock.now = ist(10, 10)
    assert alerts.problem("feed", "Price feed DOWN") is True
    assert alerts.problem("mongodb", "MongoDB unavailable") is True  # a different problem: sent
    clock.now = ist(10, 14)
    assert alerts.resolved("feed") is True
    assert alerts.resolved("feed") is False  # only once
    assert alerts.resolved("never_happened") is False
    titles = [m.splitlines()[1] for m in sink.messages]
    assert titles == ["PROBLEM: Price feed DOWN", "PROBLEM (still going on): Price feed DOWN",
                      "PROBLEM: MongoDB unavailable", "RESOLVED: Price feed DOWN"]
    assert "Lasted about 14m" in sink.messages[-1]
    clock.now = ist(10, 15)
    assert alerts.problem("feed", "Price feed DOWN") is True  # a new outage is reported at once


def test_mongodb_alerts_include_atlas_hint_and_resolve() -> None:
    alerts, sink, clock = manager()
    alerts.database_event("down", {"error": "ServerSelectionTimeoutError: no servers", "retry_in": 5})
    alerts.database_event("still_down", {"attempt": 2})  # within 10 minutes: not repeated
    clock.now += timedelta(minutes=3)
    alerts.database_event("restored", {"saved": 4, "down_for": timedelta(minutes=3)})
    assert len(sink.messages) == 2
    assert "MongoDB unavailable" in sink.messages[0] and "NEW ENTRIES BLOCKED" in sink.messages[0]
    assert "Atlas" in sink.messages[0] and "Network Access" in sink.messages[0]
    assert "RESOLVED: MongoDB unavailable" in sink.messages[1] and "4 queued write(s)" in sink.messages[1]


# ---------------------------------------------------------------- trades

def test_equity_entry_and_exit_messages_from_the_real_reporter(repos) -> None:
    from tests.test_live_session_integration import Trader

    settings = Settings(_env_file=None, paper_slippage_pct=0.0)
    alerts, sink, _ = manager()
    trader = Trader(repos, settings, ist(9, 10))
    trader.reporter.listeners.append(alerts.on_report)
    trader.run(ist(9, 10), ist(10, 40))
    entry, exit_ = sink.messages
    assert entry == ("10:05 IST | Equity (A) | PAPER\nENTRY LONG SBIN\nQty 333 @ 100.00\n"
                     "Stop-loss 99.40 | target 101.20")
    trade = repos.paper_trades.collection.find_one({"symbol": "SBIN"})
    # Exit on the first tick at/after the target (10:23), not at the candle close.
    assert exit_.startswith(f"10:23 IST | Equity (A) | PAPER\nEXIT SBIN — TARGET\nQty 333 @ 101.20\n")
    assert f"NET Rs +{trade['net_pnl']:,.2f}" in exit_ and f"charges Rs {trade['charges']:,.2f}" in exit_


def test_options_entry_and_exit_messages(repos) -> None:
    alerts, sink, _ = manager()
    rig = OptRig(repos)
    rig.track.reporter.listeners.append(alerts.on_report)
    c = enter(rig, ist(10, 0))
    rig.send(opt_msg(c.token, 90.0, ist(10, 20), 89.9, 90.1))
    entry, exit_ = sink.messages
    assert entry.startswith(f"10:05 IST | Options (C) | PAPER\nENTRY BUY {c.trading_symbol}\n"
                            f"Qty {c.lot_size} @ 100.20")
    assert "ATM 24000 CE (1 lot)" in entry
    assert f"EXIT {c.trading_symbol} — STOP_LOSS" in exit_ and f"Qty {c.lot_size} @ 89.90" in exit_
    assert "NET Rs -" in exit_


def test_trade_messages_can_be_switched_off(repos) -> None:
    alerts, sink, _ = manager(trades=False)
    rig = OptRig(repos)
    rig.track.reporter.listeners.append(alerts.on_report)
    enter(rig, ist(10, 0))
    assert sink.messages == []
    settings = Settings(_env_file=None, **FAKE_SECRETS, alerts_trades="false")
    assert AlertManager.from_settings(settings, Captured()).trades is False
    assert Settings(_env_file=None, alerts_trades="").alerts_trades is True  # blank -> default ON


def test_daily_summary_message() -> None:
    alerts, sink, _ = manager(ist(15, 31))
    alerts.daily_summary(EQUITY_TRACK, trades=3, winners=2, gross=540.0, charges=120.25, net=419.75)
    assert sink.messages[0] == ("15:31 IST | Equity (A) | PAPER\nEnd-of-day summary\n"
                                "Trades: 3 (winners 2, losers 1)\nGross: Rs +540.00\n"
                                "Charges: Rs 120.25\nNET: Rs +419.75")


# ---------------------------------------------------------------- monitor

def options_stub(stopped=None, disabled=None, pnl=0.0):
    return SimpleNamespace(track=SimpleNamespace(stopped_reason=stopped,
                                                 executor=SimpleNamespace(realised_pnl_today=pnl)),
                           disabled_reason=disabled)


def test_feed_down_more_than_2_minutes_in_market_hours(repos) -> None:
    session, feed, _ = make_session(repos, ist(9, 50))
    alerts, sink, clock = manager()
    monitor = AlertMonitor(alerts, session)
    session.last_message_at = ist(9, 59, 30)
    feed.alive = False
    for t in (ist(10, 0), ist(10, 1), ist(10, 1, 20)):
        clock.now = t
        monitor.check(t)
    assert sink.messages == []  # not yet 2 minutes since the last tick
    clock.now = ist(10, 1, 30)
    monitor.check(clock.now)
    assert "PROBLEM: Price feed DOWN" in sink.text and "feed disconnected" in sink.text
    clock.now = ist(10, 5)
    monitor.check(clock.now)
    assert len(sink.messages) == 1  # de-duplicated
    feed.alive, session.last_message_at = True, ist(10, 6)
    clock.now = ist(10, 6)
    monitor.check(clock.now)
    assert "RESOLVED: Price feed DOWN" in sink.messages[-1]


def test_no_feed_alert_outside_market_hours(repos) -> None:
    session, feed, _ = make_session(repos, ist(8, 0))
    alerts, sink, clock = manager()
    monitor = AlertMonitor(alerts, session)
    feed.alive = False
    for t in (ist(8, 0), ist(9, 0), ist(15, 31), ist(16, 0)):
        clock.now = t
        monitor.check(t)
    assert sink.messages == []


def test_manual_kill_switch_and_daily_loss_alerts(repos) -> None:
    session, _, _ = make_session(repos, ist(10, 0))
    alerts, sink, clock = manager()
    monitor = AlertMonitor(alerts, session, options_stub(pnl=-75.0))
    monitor._check_feed = lambda now: None  # no ticks in this test; feed alerts tested elsewhere
    monitor.check(ist(10, 0))
    assert sink.messages == []
    repos.system_state.set("kill_switch", True)
    session.engine.check_kill_switch(ist(10, 1))
    session.engine.executor.realised_pnl_today = 210.0
    monitor.check(ist(10, 1))
    monitor.check(ist(10, 2))  # still on: no second message
    assert len(sink.messages) == 1
    assert "KILL SWITCH ON (manual)" in sink.messages[0]
    assert "Equity (A) P&L today: Rs +210.00" in sink.messages[0]
    assert "Options (C) P&L today: Rs -75.00" in sink.messages[0]
    repos.system_state.set("kill_switch", False)
    repos.system_state.set("daily_loss_kill_switch", {"trade_date": "2026-12-09"})
    session.engine.check_kill_switch(ist(10, 3))
    monitor.check(ist(10, 3))
    assert "Manual kill switch is OFF again" in sink.messages[1]
    assert "KILL SWITCH ON (daily loss limit)" in sink.messages[2]
    assert sink.messages[2].startswith("10:00 IST | Equity (A)")


def test_options_daily_stop_and_auto_disable_alerts(repos) -> None:
    session, _, _ = make_session(repos, ist(10, 0))
    alerts, sink, _ = manager()
    options = options_stub()
    monitor = AlertMonitor(alerts, session, options)
    monitor._check_feed = lambda now: None
    monitor.check(ist(10, 0))
    options.track.stopped_reason = "loss Rs -512.30 after charges"
    options.track.executor.realised_pnl_today = -512.3
    monitor.check(ist(11, 0))
    options.disabled_reason = "20 errors in a row"
    monitor.check(ist(11, 1))
    monitor.check(ist(11, 2))
    assert len(sink.messages) == 2
    assert "Options (C)" in sink.messages[0] and "KILL SWITCH ON (daily loss limit)" in sink.messages[0]
    assert "Options (C) P&L today: Rs -512.30" in sink.messages[0]
    assert "Options track switched OFF for today" in sink.messages[1]
    assert "20 errors in a row" in sink.messages[1] and "equity track continues" in sink.messages[1]


def test_warmup_alert_only_when_one_symbol_fails_over_15_minutes(repos) -> None:
    """11 Dec 2026: no alert for a few short failures; one symbol failing > 15 min alerts."""
    clock = Clock(ist(9, 0))

    def load(inst, at):
        if inst.symbol == "TCS" and clock.now >= ist(9, 5):
            import pandas as pd
            return pd.DataFrame()
        raise RuntimeError("history API error")

    retrier = WarmupRetrier([INSTRUMENTS["TCS"], INSTRUMENTS["INFY"]], load, clock=clock, waits=(1, 1))
    session, _, _ = make_session(repos, ist(9, 0), warmup_retrier=retrier)
    alerts, sink, _ = manager()
    alerts.clock = clock
    monitor = AlertMonitor(alerts, session)
    monitor._check_feed = lambda now: None
    for minute in range(1, 16):  # 2 symbols failing, then only INFY, for 15 minutes: quiet
        clock.now = ist(9, minute)
        retrier.run_once()
        monitor.check(clock.now)
    assert sink.messages == []
    clock.now = ist(9, 16, 30)  # INFY has now been failing for more than 15 minutes
    retrier.run_once()
    monitor.check(clock.now)
    assert len(sink.messages) == 1
    assert "Warm-up still failing" in sink.messages[0] and "more than 15 minutes: INFY" in sink.messages[0]
    retrier.stop_at = ist(9, 40)  # retries end (as at 15:30): the problem is closed
    clock.now = ist(9, 40)
    retrier.run_once()
    monitor.check(clock.now)
    assert "RESOLVED: Warm-up still failing" in sink.messages[1]


def test_warmup_alert_at_once_when_five_symbols_fail(repos) -> None:
    clock = Clock(ist(9, 0))
    from autotrade.broker.instruments import Instrument
    five_instruments = [Instrument(symbol=f"SYM{n}", trading_symbol=f"SYM{n}-EQ", token=str(900 + n))
                        for n in range(5)]

    def load(inst, at):
        raise RuntimeError("history API error")

    four = WarmupRetrier(five_instruments[:4], load, clock=clock, waits=(1, 1))
    session, _, _ = make_session(repos, ist(9, 0), warmup_retrier=four)
    alerts, sink, _ = manager()
    alerts.clock = clock
    monitor = AlertMonitor(alerts, session)
    monitor._check_feed = lambda now: None
    clock.now = ist(9, 1)
    four.run_once()
    monitor.check(clock.now)
    assert sink.messages == []  # 4 symbols: not yet
    five = WarmupRetrier(five_instruments, load, clock=clock, waits=(1, 1))
    session.warmup_retrier = five
    clock.now = ist(9, 2)
    five.run_once()
    monitor.check(clock.now)
    assert len(sink.messages) == 1 and "5 symbol(s) failing" in sink.messages[0]


def test_main_loop_stuck_watchdog() -> None:
    alerts, sink, clock = manager()
    dog = LoopWatchdog(alerts, clock=clock)
    dog.check()  # no beat yet: nothing to say
    dog.beat(ist(10, 0))
    clock.now = ist(10, 1)
    dog.check()
    assert sink.messages == [] and dog.available  # exactly 60 seconds is fine
    clock.now = ist(10, 1, 1)
    dog.check()
    assert not dog.available  # stalled: new entries blocked
    clock.now = ist(10, 5)
    dog.check()
    assert len(sink.messages) == 1 and "Main loop STUCK" in sink.messages[0]
    dog.beat(ist(10, 6))
    clock.now = ist(10, 6, 10)
    dog.check()
    assert "RESOLVED: Main loop STUCK" in sink.messages[-1]


def test_monitor_beats_the_watchdog_from_the_main_loop(repos) -> None:
    session, _, _ = make_session(repos, ist(10, 0))
    alerts, _, _ = manager()
    dog = LoopWatchdog(alerts)
    session.watchers.append(AlertMonitor(alerts, session, watchdog=dog))
    session.start_feed(ist(10, 0))
    session.step(ist(10, 0, 5))
    assert dog.last_beat == ist(10, 0, 5)
