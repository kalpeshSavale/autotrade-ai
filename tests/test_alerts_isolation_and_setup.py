"""A Telegram outage (or a broken alert) never changes trading; setup script; summary line;
end-of-day alerts from the runner."""

import importlib.util
from pathlib import Path

import mongomock
import pytest
import requests

from autotrade.alerts.manager import AlertManager
from autotrade.alerts.monitor import AlertMonitor, LoopWatchdog
from autotrade.alerts.telegram import TelegramApi, TelegramError, TelegramNotifier
from autotrade.config import Settings
from autotrade.db import mongo
from autotrade.db.models import EQUITY_TRACK, OPTIONS_TRACK
from autotrade.db.repositories import Repositories
from autotrade.settings_summary import format_settings_summary
from tests.conftest import FAKE_SECRETS
from tests.live_fakes import ist
from tests.test_alerts import Captured
from tests.test_live_session_integration import Trader
from tests.test_telegram_sender import CHAT, TOKEN, FakeHttp, FakeResponse

ROOT = Path(__file__).resolve().parent.parent


def load_script(name: str):
    spec = importlib.util.spec_from_file_location(f"script_{name}", ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------- isolation

def run_day(alert_setup=None) -> tuple[list[tuple], list[str]]:
    """One full simulated paper day on a fresh database; returns (trades, console lines)."""
    db = mongomock.MongoClient(tz_aware=True)["autotrade_test"]
    mongo.ensure_indexes(db)
    repos = Repositories.from_db(db)
    trader = Trader(repos, Settings(_env_file=None, paper_slippage_pct=0.0), ist(9, 10))
    if alert_setup is not None:
        alert_setup(trader)
    trader.run(ist(9, 10), ist(15, 30))
    trades = sorted((t["symbol"], t["entry_price"], t["exit_price"], t["exit_reason"], t["net_pnl"])
                    for t in repos.paper_trades.collection.find())
    return trades, trader.lines


def test_telegram_outage_never_affects_trading() -> None:
    baseline_trades, baseline_lines = run_day()
    assert len(baseline_trades) == 3  # SBIN target, INFY stop-loss, TCS square-off

    http = FakeHttp([requests.ConnectionError(f"Telegram down /bot{TOKEN}/sendMessage")] * 10_000)
    notifier = TelegramNotifier(TelegramApi(TOKEN, http=http), CHAT, retry_waits=(0.001, 0.001))
    alerts = AlertManager(notifier)

    def attach(trader) -> None:
        trader.reporter.listeners.append(alerts.on_report)
        trader.session.watchers.append(AlertMonitor(alerts, trader.session,
                                                    watchdog=LoopWatchdog(alerts)))

    trades, lines = run_day(attach)
    notifier.close(timeout=2)
    assert trades == baseline_trades
    assert lines == baseline_lines
    assert http.calls and notifier.sent == 0  # it really tried, and Telegram really failed


def test_broken_alert_code_never_affects_trading() -> None:
    baseline_trades, baseline_lines = run_day()

    def boom(*args, **kwargs):
        raise RuntimeError("alert bug")

    def attach(trader) -> None:
        trader.reporter.listeners.append(boom)
        trader.session.watchers.append(boom)

    trades, lines = run_day(attach)
    assert trades == baseline_trades and lines == baseline_lines


# ---------------------------------------------------------------- startup summary

def test_summary_shows_alerts_on_or_off_never_the_token() -> None:
    off = format_settings_summary(Settings(_env_file=None, **FAKE_SECRETS))
    assert "Telegram alerts    : OFF" in off and "telegram_setup.py" in off
    on_settings = Settings(_env_file=None, **FAKE_SECRETS, telegram_bot_token=TOKEN,
                           telegram_chat_id=CHAT, alerts_trades=False)
    on = format_settings_summary(on_settings)
    assert "Telegram alerts    : ON" in on and "entry/exit messages OFF" in on
    assert TOKEN not in on and TOKEN.split(":")[1] not in on and CHAT not in on


# ---------------------------------------------------------------- setup script

class ScriptApi:
    def __init__(self, updates, fail_send: bool = False) -> None:
        self.updates = updates
        self.fail_send = fail_send
        self.calls: list[tuple[str, dict]] = []

    def call(self, method: str, **params):
        self.calls.append((method, params))
        if method == "getMe":
            return {"username": "my_autotrade_bot", "first_name": "AutoTrade"}
        if method == "getUpdates":
            return self.updates
        if self.fail_send:
            raise TelegramError("Telegram refused the request: Bad Request: chat not found", permanent=True)
        return {}


UPDATES = [{"update_id": 1, "message": {"chat": {"id": 555111222, "type": "private",
                                                  "first_name": "Test", "username": "tester"}}},
           {"update_id": 2, "my_chat_member": {"chat": {"id": -100777, "type": "group", "title": "Desk"}}}]


def run_setup(monkeypatch, settings, api):
    script = load_script("telegram_setup")
    monkeypatch.setattr(script, "get_settings", lambda: settings)
    out: list[str] = []
    code = script.main([], api_factory=lambda token: api, say=out.append)
    return code, "\n".join(out)


def test_setup_prints_chat_ids_without_the_token(monkeypatch) -> None:
    api = ScriptApi(UPDATES)
    code, out = run_setup(monkeypatch, Settings(_env_file=None, telegram_bot_token=TOKEN), api)
    assert code == 0
    assert "TELEGRAM_CHAT_ID=555111222" in out and "private: Test (@tester)" in out
    assert "TELEGRAM_CHAT_ID=-100777" in out and "group: Desk" in out
    assert TOKEN not in out
    assert [c[0] for c in api.calls] == ["getMe", "getUpdates"]  # no message sent yet


def test_setup_sends_a_test_message_when_chat_id_is_set(monkeypatch) -> None:
    api = ScriptApi([])
    settings = Settings(_env_file=None, telegram_bot_token=TOKEN, telegram_chat_id="555111222")
    code, out = run_setup(monkeypatch, settings, api)
    assert code == 0 and "Test message sent" in out
    method, params = api.calls[-1]
    assert method == "sendMessage" and params["chat_id"] == "555111222"
    assert "IST | System | PAPER" in params["text"] and TOKEN not in params["text"]


def test_setup_explains_missing_token_or_bad_chat(monkeypatch) -> None:
    code, out = run_setup(monkeypatch, Settings(_env_file=None), ScriptApi([]))
    assert code == 1 and "@BotFather" in out
    settings = Settings(_env_file=None, telegram_bot_token=TOKEN, telegram_chat_id="1")
    code, out = run_setup(monkeypatch, settings, ScriptApi([], fail_send=True))
    assert code == 1 and "Test message FAILED" in out and "chat not found" in out
    code, out = run_setup(monkeypatch, Settings(_env_file=None, telegram_bot_token=TOKEN), ScriptApi([]))
    assert code == 1 and "send 'hi'" in out


def test_setup_with_real_api_class_and_wrong_token(monkeypatch) -> None:
    http = FakeHttp([FakeResponse(401, {"ok": False, "description": "Unauthorized"})])
    code, out = run_setup(monkeypatch, Settings(_env_file=None, telegram_bot_token=TOKEN),
                          TelegramApi(TOKEN, http=http))
    assert code == 1 and "Unauthorized" in out and TOKEN not in out


# ---------------------------------------------------------------- runner: end of day

@pytest.fixture
def runner(monkeypatch):
    script = load_script("run_paper_trader")
    monkeypatch.setattr(script, "get_settings", lambda: Settings(_env_file=None))
    waited: list = []
    monkeypatch.setattr(script, "wait_until", lambda target, max_seconds=120: waited.append(target))
    script.waited = waited
    return script


class Closing(Captured):
    closed = False

    def close(self, timeout: float = 10.0) -> None:
        self.closed = True


def test_end_of_day_summary_per_track_at_1531_then_stopped(runner, monkeypatch, db) -> None:
    repos = Repositories.from_db(db)
    trader = Trader(repos, Settings(_env_file=None, paper_slippage_pct=0.0), ist(9, 10))
    trader.run(ist(9, 10), ist(15, 30))
    monkeypatch.setattr(runner, "utc_now", lambda: ist(15, 30, 5))
    monkeypatch.setattr(runner, "ist_today", lambda now=None: ist(12, 0).date())
    sink = Closing()
    alerts = AlertManager(sink, clock=lambda: ist(15, 31))
    runner.finish_alerts(alerts, sink, repos, trader.executor, None, "market closed (15:30 IST)", False,
                         [EQUITY_TRACK, OPTIONS_TRACK])
    assert runner.waited == [ist(15, 31)]
    equity, options, stopped = sink.messages
    net = round(sum(t["net_pnl"] for t in repos.paper_trades.collection.find()), 2)
    assert equity.startswith("15:31 IST | Equity (A) | PAPER\nEnd-of-day summary\nTrades: 3 (winners 1")
    assert f"NET: Rs {net:+,.2f}" in equity
    assert options.startswith("15:31 IST | Options (C) | PAPER\nEnd-of-day summary\nTrades: 0")
    assert "Bot STOPPED (normal)" in stopped and "market closed" in stopped
    assert sink.closed


def test_stop_after_an_error_mid_day_sends_no_summary(runner, monkeypatch) -> None:
    monkeypatch.setattr(runner, "utc_now", lambda: ist(11, 0))
    sink = Closing()
    alerts = AlertManager(sink, clock=lambda: ist(11, 0))
    runner.finish_alerts(alerts, sink, None, None, None, "login failed", True, [EQUITY_TRACK])
    assert len(sink.messages) == 1 and "Bot STOPPED (ERROR)" in sink.messages[0]
    assert runner.waited == [] and sink.closed


def test_end_of_day_summary_from_memory_when_mongodb_is_down(runner, monkeypatch) -> None:
    monkeypatch.setattr(runner, "utc_now", lambda: ist(15, 30, 5))
    sink = Closing()
    alerts = AlertManager(sink, clock=lambda: ist(15, 31))

    class Executor:
        realised_pnl_today = -42.5

    runner.finish_alerts(alerts, sink, None, Executor(), None, "market closed (15:30 IST)", False,
                         [EQUITY_TRACK])
    assert "from memory" in sink.messages[0] and "Rs -42.50" in sink.messages[0]
    assert "Bot STOPPED (normal)" in sink.messages[1]
