"""11 Dec 2026, MongoDB down from 14:56 (SSL handshake failures) until after 15:30:
* item 2: the Atlas IP auto-add now also runs DURING the session;
* item 3: the "MongoDB unavailable" alert goes out at once, successful Telegram
  deliveries are logged, and the 15:31 summary is built from memory."""

import importlib.util
import logging
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from pymongo.errors import ServerSelectionTimeoutError

from autotrade.alerts.manager import AlertManager
from autotrade.alerts.telegram import TelegramNotifier
from autotrade.config import Settings
from autotrade.db.guard import DbGuard
from autotrade.db.models import EQUITY_TRACK, OPTIONS_C3_TRACK, Signal
from autotrade.execution.paper_executor import PaperExecutor
from autotrade.ops.atlas_access import AtlasAccessResult
from autotrade.ops.atlas_recovery import AtlasIpRecovery, is_handshake_error
from tests.conftest import FAKE_SECRETS
from tests.db_fakes import ManualClock, Outage, flaky_ping, make_flaky_repos
from tests.live_fakes import ist

SSL_ERROR = ("ServerSelectionTimeoutError: SSL handshake failed: ac-f4qrwxy-shard-00-02.ivvifmo.mongodb.net:27017: "
             "[SSL: TLSV1_ALERT_INTERNAL_ERROR] tlsv1 alert internal error (_ssl.c:1032)")
TIMEOUT_ERROR = "ServerSelectionTimeoutError: ac-f4qrwxy-shard-00-02.ivvifmo.mongodb.net:27017: timed out"


class Sink:
    enabled = True

    def __init__(self) -> None:
        self.messages: list[str] = []

    def send(self, text: str) -> bool:
        self.messages.append(text)
        return True

    def close(self, timeout: float = 10.0) -> None:
        pass


# ---------------------------------------------------------------- item 2: Atlas IP recovery

def test_handshake_errors_are_recognised() -> None:
    assert is_handshake_error(SSL_ERROR)
    assert not is_handshake_error(TIMEOUT_ERROR)  # a timeout is usually the internet, not Atlas
    assert not is_handshake_error(None)


def make_recovery(clock, outcome: str = "added"):
    calls: list[tuple] = []
    sent: list[tuple] = []

    def ensure(settings, ip, host=None):
        calls.append((ip, host))
        return AtlasAccessResult(outcome=outcome, ip=ip, reason="test reason",
                                 delete_after=clock() + timedelta(days=7))

    recovery = AtlasIpRecovery(Settings(_env_file=None), send=lambda t, lines: sent.append((t, lines)),
                               ensure=ensure, ip_lookup=lambda: "203.0.113.7", clock=clock, background=False)
    return recovery, calls, sent


def test_atlas_ip_added_at_once_then_at_most_every_10_minutes() -> None:
    clock = ManualClock(ist(14, 56))
    recovery, calls, sent = make_recovery(clock)
    assert not recovery.on_db_event("down", {"error": TIMEOUT_ERROR})  # 14:55:59: plain timeout
    assert recovery.on_db_event("still_down", {"error": SSL_ERROR})  # 14:56:10: SSL -> at once
    assert calls == [("203.0.113.7", calls[0][1])]
    assert sent[0][0] == "MongoDB Atlas: this computer's IP was added automatically"
    assert "TEMPORARY" in sent[0][1][0] and "203.0.113.7" in sent[0][1][0]
    clock.now = ist(15, 5)
    assert not recovery.on_db_event("still_down", {"error": SSL_ERROR})  # 9 minutes later: not yet
    clock.now = ist(15, 6, 1)
    assert recovery.on_db_event("still_down", {"error": SSL_ERROR})  # 10 minutes: again
    assert len(calls) == 2
    assert not recovery.on_db_event("restored", {})


def test_atlas_refusal_is_reported_on_telegram() -> None:
    recovery, _, sent = make_recovery(ManualClock(ist(14, 56)), outcome="refused")
    recovery.on_db_event("down", {"error": SSL_ERROR})
    assert sent[0][0] == "MongoDB Atlas: automatic IP update did NOT work"
    assert any("Network Access" in line for line in sent[0][1])


def test_atlas_update_runs_in_the_background_and_never_twice_at_once() -> None:
    import threading
    release = threading.Event()
    calls: list[str] = []

    def slow_ensure(settings, ip, host=None):
        calls.append(ip)
        release.wait(5)
        return AtlasAccessResult(outcome="already_present", ip=ip)

    recovery = AtlasIpRecovery(Settings(_env_file=None), send=lambda t, lines: None, ensure=slow_ensure,
                               ip_lookup=lambda: "203.0.113.7", every=timedelta(0))
    assert recovery.on_db_event("down", {"error": SSL_ERROR})  # returns at once
    assert not recovery.on_db_event("still_down", {"error": SSL_ERROR})  # still running
    release.set()
    recovery.join(5)
    assert calls == ["203.0.113.7"]


def test_guard_ssl_outage_triggers_the_atlas_update(db) -> None:
    clock = ManualClock(ist(14, 55))
    recovery, calls, _ = make_recovery(clock)
    guard = DbGuard(clock=clock, listener=recovery.on_db_event)

    def failing_write(*_a):
        raise ServerSelectionTimeoutError(SSL_ERROR)

    guard.call("audit_log", "log", failing_write, ("x",), {})
    assert not guard.available and len(calls) == 1


def test_trader_wires_atlas_recovery_to_the_database_listener() -> None:
    source = (Path(__file__).resolve().parent.parent / "scripts" / "run_paper_trader.py").read_text(encoding="utf-8")
    assert "atlas_recovery.on_db_event(event, info)" in source


# ---------------------------------------------------------------- item 3: alerts with MongoDB down

def test_mongodb_down_alert_is_sent_within_two_minutes(db) -> None:
    """The heartbeat (every 30 s) is a MongoDB write: the first one after the outage
    marks the database down, and the listener sends the alert at that moment."""
    from autotrade.engine.live_session import LiveSession
    import inspect
    assert inspect.signature(LiveSession).parameters["heartbeat_seconds"].default <= 30

    outage, sink = Outage(), Sink()
    clock = ManualClock(ist(14, 55, 30))
    alerts = AlertManager(sink, clock=clock)
    guard = DbGuard(ping=flaky_ping(outage), clock=clock, listener=alerts.database_event)
    repos = guard.wrap(make_flaky_repos(db, outage))
    outage.down = True
    clock.now = ist(14, 55, 59)  # next heartbeat write, <= 30 s after the outage began
    repos.system_state.set("paper_trader_heartbeat", {"status": "running"})
    assert len(sink.messages) == 1
    assert "14:55 IST" in sink.messages[0] and "PROBLEM: MongoDB unavailable" in sink.messages[0]
    assert "NEW ENTRIES BLOCKED" in sink.messages[0]


def test_successful_telegram_delivery_is_logged(caplog) -> None:
    api = SimpleNamespace(call=lambda method, **params: {"message_id": 1})
    notifier = TelegramNotifier(api, "123", retry_waits=())
    with caplog.at_level(logging.INFO, logger="autotrade.alerts.telegram"):
        assert notifier.deliver("14:55 IST | System | PAPER\nPROBLEM: MongoDB unavailable\nmore")
    assert "Telegram alert delivered: 14:55 IST | System | PAPER | PROBLEM: MongoDB unavailable" in caplog.text


@pytest.fixture
def runner(monkeypatch):
    path = Path(__file__).resolve().parent.parent / "scripts" / "run_paper_trader.py"
    spec = importlib.util.spec_from_file_location("script_run_paper_trader_dec11", path)
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    monkeypatch.setattr(script, "get_settings", lambda: Settings(_env_file=None))
    monkeypatch.setattr(script, "wait_until", lambda target, max_seconds=120: None)
    return script


def trade(net: float, gross: float, charges: float):
    return SimpleNamespace(net_pnl=net, gross_pnl=gross, charges=charges)


def test_1531_summary_built_from_memory_when_mongodb_is_down(runner, monkeypatch) -> None:
    monkeypatch.setattr(runner, "utc_now", lambda: ist(15, 30, 5))
    sink = Sink()
    alerts = AlertManager(sink, clock=lambda: ist(15, 31))
    guard = SimpleNamespace(available=False)  # MongoDB down
    repos = SimpleNamespace(guard=guard)
    equity = SimpleNamespace(realised_pnl_today=-191.32, closed_today=[
        trade(-89.89, -72.75, 17.14), trade(-22.63, -9.35, 13.28), trade(-78.8, -61.44, 17.36)])
    c3 = SimpleNamespace(realised_pnl_today=0.0, closed_today=[])
    runner.send_daily_summaries(alerts, repos, {EQUITY_TRACK: -191.32, OPTIONS_C3_TRACK: 0.0},
                                [EQUITY_TRACK, OPTIONS_C3_TRACK],
                                executors={EQUITY_TRACK: equity, OPTIONS_C3_TRACK: c3})
    assert len(sink.messages) == 2
    text = sink.messages[0]
    assert "End-of-day summary" in text and "Trades: 3 (winners 0, losers 3)" in text
    assert "Gross: Rs -143.54" in text and "Charges: Rs 47.78" in text and "NET: Rs -191.32" in text
    assert "Built from the trader's memory" in text
    assert "Trades: 0" in sink.messages[1]


def test_executor_remembers_closed_trades_while_mongodb_is_down(db) -> None:
    outage = Outage()
    clock = ManualClock(ist(10, 0))
    guard = DbGuard(ping=flaky_ping(outage), clock=clock)
    repos = guard.wrap(make_flaky_repos(db, outage))
    executor = PaperExecutor(Settings(_env_file=None, paper_slippage_pct=0, **FAKE_SECRETS), repos)
    executor.submit_signal(Signal(symbol="SBIN", timestamp=ist(10, 0), strategy="t", side="LONG", price=100,
                                  reason="test"))
    executor.on_tick("SBIN", 100.0, ist(10, 5))
    outage.down = True
    executor.on_tick("SBIN", 100.0, ist(15, 15))  # 15:15 square-off with MongoDB down
    assert [t.symbol for t in executor.closed_today] == ["SBIN"]
    assert executor.closed_today[0].exit_reason == "SQUARE_OFF"


def test_monitor_lists_every_tracks_executor() -> None:
    from autotrade.alerts.monitor import AlertMonitor
    equity = object()
    live = SimpleNamespace(engine=SimpleNamespace(executor=equity))
    c3 = SimpleNamespace(track=SimpleNamespace(executor="c3-executor"))
    monitor = AlertMonitor(AlertManager(Sink()), live, options=None, options_c3=c3)
    assert monitor.executors() == {EQUITY_TRACK: equity, OPTIONS_C3_TRACK: "c3-executor"}


def test_memory_summary_without_trade_list_falls_back_to_pnl(runner) -> None:
    sink = Sink()
    runner.memory_summary(AlertManager(sink, clock=lambda: ist(15, 31)), EQUITY_TRACK,
                          SimpleNamespace(realised_pnl_today=-5.0), -5.0)
    assert "from memory" in sink.messages[0] and "Rs -5.00" in sink.messages[0]
