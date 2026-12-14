"""14 Dec 2026: the SmartAPI websocket could not connect for 30+ minutes from 12:21 IST
(WinError 10060 timeouts) while REST history and Telegram worked.

1. feed down > 60 s -> ALL new entries blocked (FEED_DOWN); resume after 2 healthy minutes
2. open positions checked with REST prices (shared poller, max once / 5 s, shared budget),
   exits marked "price source: REST fallback"
3. fresh login + new token + new socket after 10 min; clean exit after 30 min (never while
   an exit is pending); a restart continues the outage
4. DNS + TCP diagnosis in the Telegram alert; "Price feed BACK" with the downtime
5. downtime and FEED_DOWN skips in the 15:31 summary and the daily report
No network, no broker: every Angel One / socket call is faked.
"""

from __future__ import annotations

import importlib.util
import socket
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from autotrade.alerts.feed_alerts import FeedAlerts
from autotrade.alerts.manager import AlertManager
from autotrade.alerts.monitor import AlertMonitor
from autotrade.broker import feed_diagnostics as diag
from autotrade.broker.api_budget import ApiBudget, install_budget
from autotrade.broker.market_feed import FeedSessionRefresher, MarketFeed
from autotrade.broker.readonly_gateway import ReadOnlyGateway
from autotrade.broker.rest_ltp import RestLtpPoller, market_data_ltp
from autotrade.config import Settings
from autotrade.data.candle_aggregator import CandleAggregator
from autotrade.db.models import EQUITY_TRACK, OPTIONS_TRACK, Signal
from autotrade.db.repositories import Repositories
from autotrade.engine import feed_health as fh
from autotrade.engine.feed_health import FEED_DOWNTIME_KEY, FeedHealth, format_duration
from autotrade.engine.live_session import FEED_LOST_STOP, LiveSession
from autotrade.engine.reporter import EventReporter
from autotrade.engine.rest_exits import RestExitChecker
from autotrade.engine.trading_engine import TradingEngine
from autotrade.execution.costs import ChargeBreakdown
from autotrade.execution.paper_executor import OpenPaperPosition, PaperExecutor
from autotrade.journal.skip_codes import skip_code
from autotrade.log_redaction import REDACTOR
from autotrade.reports.daily_report import build_daily_report, format_daily_report
from autotrade.risk.risk_manager import FEED_DOWN_REASON, AccountSnapshot, RiskManager
from tests.conftest import FAKE_SECRETS
from tests.live_fakes import INSTRUMENTS, TOKENS, FakeFeed, ScriptedStrategy, ist, quote
from tests.options_fakes import OptRig, index_msg
from tests.test_options_track import enter

ROOT = Path(__file__).resolve().parent.parent
LONG = ("LONG", {"cross": True})


@pytest.fixture
def repos(db) -> Repositories:
    return Repositories.from_db(db)


@pytest.fixture(autouse=True)
def _no_budget():
    install_budget(None)
    yield
    install_budget(None)


@pytest.fixture(autouse=True)
def _no_leftover_fake_secrets():
    """Other tests register fake secrets such as "new" in the global log redactor; they
    would mask ordinary words in the lines checked here. Start clean, then restore."""
    saved = set(REDACTOR._secrets)  # noqa: SLF001
    REDACTOR._secrets.clear()  # noqa: SLF001
    yield
    REDACTOR._secrets.clear()  # noqa: SLF001
    REDACTOR._secrets.update(saved)  # noqa: SLF001


def load_script(name: str):
    spec = importlib.util.spec_from_file_location(f"script_{name}", ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Sink:
    enabled = True

    def __init__(self) -> None:
        self.messages: list[str] = []

    def send(self, text: str) -> None:
        self.messages.append(text)


class FakeRestFetch:
    """Stands in for getMarketData: returns the prices it is given and records each call."""

    def __init__(self, prices: dict | None = None) -> None:
        self.prices = prices or {}
        self.calls: list[dict] = []

    def __call__(self, groups: dict) -> dict:
        self.calls.append({k: list(v) for k, v in groups.items()})
        return {key: p for key, p in self.prices.items() if key[1] in groups.get(key[0], [])}


def fake_side(**fields):
    """A side track as LiveSession sees it (IsolatedTrack-like)."""
    base = dict(name="options_c", step=lambda now: None, on_messages=lambda *a: None,
                status=lambda: {}, held_key=lambda: None)
    return SimpleNamespace(**{**base, **fields})


class Clock:
    def __init__(self, at) -> None:
        self.now = at

    def __call__(self):
        return self.now


def equity_position(symbol="SBIN", entry=100.0, stop=99.4, target=101.2, at=None) -> OpenPaperPosition:
    return OpenPaperPosition(symbol=symbol, direction="LONG", quantity=10, entry_order_id="ORD-1",
                             signal_id="SIG-1", entry_time=at or ist(10, 0), entry_price=entry,
                             stop_loss=stop, target=target, last_price=entry,
                             entry_charges=ChargeBreakdown())


def make_live(repos, start, *, rest_prices=None, side_tracks=None, feed=None, alerts=None):
    """A single-threaded LiveSession with FeedHealth, REST fallback and fake alerts."""
    settings = Settings(_env_file=None, paper_slippage_pct=0, **FAKE_SECRETS)
    lines: list[str] = []
    reporter = EventReporter(repos.audit_log, print_fn=lines.append)
    executor = PaperExecutor(settings, repos)
    engine = TradingEngine(settings, repos, ScriptedStrategy({}), executor, reporter)
    health = FeedHealth(repos.system_state)
    executor.risk.feed_status = health
    clock = Clock(start)
    fetch = FakeRestFetch(rest_prices)
    poller = RestLtpPoller(fetch, clock=clock)
    sink = Sink()
    feed_alerts = FeedAlerts(alerts or AlertManager(sink, clock=clock), background=False,
                             run_diagnosis=lambda: diag.FeedDiagnosis(
                                 feed=diag.HostCheck(host="feed", dns_ok=True, addresses=["1.2.3.4"],
                                                     dns_ms=3, tcp_error="TimeoutError: timed out", tcp_ms=5000),
                                 control=diag.HostCheck(host="api", dns_ok=True, addresses=["5.6.7.8"],
                                                        dns_ms=2, tcp_ok=True, tcp_ms=20),
                                 verdict=diag.NETWORK_OK_FEED_UNREACHABLE))
    live = LiveSession(engine, CandleAggregator(started_at=start), feed or FakeFeed(), TOKENS, reporter,
                       side_tracks=side_tracks, feed_health=health, feed_alerts=feed_alerts,
                       rest_exits=RestExitChecker(poller, engine, INSTRUMENTS, side_tracks))
    live.start_feed(start)
    return SimpleNamespace(live=live, health=health, engine=engine, executor=executor, poller=poller,
                           fetch=fetch, clock=clock, lines=lines, sink=sink, alerts=feed_alerts)


def tick(rig, at, price=100.0):
    rig.clock.now = at
    rig.live.handle_messages([quote("3045", price, 10, at)], at)


def step(rig, at):
    rig.clock.now = at
    rig.live.step(at)


# ================================================================= 1. fail closed on feed loss

def test_entries_blocked_after_60s_without_prices() -> None:
    health = FeedHealth()
    health.start(ist(12, 0))
    health.on_messages(ist(12, 20, 0))
    assert health.check(ist(12, 21, 0), True) == [] and health.available  # 60 s: not yet
    assert health.check(ist(12, 21, 1), True) == [fh.LOST, fh.DIAGNOSE]
    assert not health.available and health.outage_open
    assert health.outage_since == ist(12, 20, 0)  # counted from the last price


def test_entries_resume_only_after_2_minutes_of_healthy_prices() -> None:
    health = FeedHealth()
    health.start(ist(12, 0))
    health.on_messages(ist(12, 20))
    health.check(ist(12, 21, 1), False)
    assert health.on_messages(ist(12, 30)) == [fh.BACK]
    assert health.last_downtime == 600 and not health.available and not health.outage_open
    for second in range(1, 120, 5):  # prices every 5 s
        health.on_messages(ist(12, 30) + timedelta(seconds=second))
        assert health.check(ist(12, 30) + timedelta(seconds=second), True) == []
        assert not health.available
    health.on_messages(ist(12, 32, 0))
    assert health.check(ist(12, 32, 0), True) == [fh.RESUMED] and health.available


def test_a_pause_while_recovering_restarts_the_2_minute_count() -> None:
    health = FeedHealth()
    health.start(ist(12, 0))
    health.on_messages(ist(12, 20))
    health.check(ist(12, 21, 1), False)
    health.on_messages(ist(12, 30, 0))
    health.on_messages(ist(12, 30, 30))  # 30 s pause (> 15 s): the count starts again at 12:30:30
    for second in range(35, 151, 5):
        health.on_messages(ist(12, 30) + timedelta(seconds=second))
    assert health.check(ist(12, 32, 20), True) == []  # 2 min after 12:30:00, not yet after 12:30:30
    for second in range(155, 211, 5):
        health.on_messages(ist(12, 30) + timedelta(seconds=second))
    assert health.check(ist(12, 33, 30), True) == [fh.RESUMED]


def test_no_outage_outside_market_hours() -> None:
    health = FeedHealth()
    health.start(ist(8, 50))
    assert health.check(ist(9, 10), False) == [] and health.available
    assert health.check(ist(9, 16, 1), False) == [fh.LOST, fh.DIAGNOSE]  # counted from 09:15


def test_risk_manager_refuses_entries_with_feed_down_reason(repos) -> None:
    risk = RiskManager(Settings(_env_file=None), repos.system_state)
    risk.feed_status = SimpleNamespace(available=False)
    decision = risk.check_entry("SBIN", "LONG", 100.0, ist(10, 0), AccountSnapshot())
    assert not decision.approved and decision.reason == FEED_DOWN_REASON
    assert skip_code(decision.reason) == "FEED_DOWN"
    risk.feed_status = SimpleNamespace(available=True)
    assert risk.check_entry("SBIN", "LONG", 100.0, ist(10, 0), AccountSnapshot()).approved


def test_equity_signal_during_outage_is_skipped_feed_down(repos) -> None:
    rig = make_live(repos, ist(12, 0))
    tick(rig, ist(12, 20))
    step(rig, ist(12, 21, 5))
    assert not rig.health.available
    signal = Signal(symbol="SBIN", timestamp=ist(12, 25), strategy="t", side="LONG", price=100,
                    reason="test")
    rig.engine.strategy = SimpleNamespace(evaluate_latest=lambda *a, **k: (
        signal if a[0] == "SBIN" else None, {}))
    from autotrade.db.models import Candle
    rig.engine.on_candle_batch([Candle(symbol="SBIN", timestamp=ist(12, 25), open=100, high=100,
                                       low=100, close=100, volume=1000)])
    assert rig.executor.pending_entries == {}  # never queued
    saved = repos.signals.collection.find_one({"signal_id": signal.signal_id})
    assert saved["skip_code"] == "FEED_DOWN"
    assert any("SKIPPED" in line and "price feed is down" in line for line in rig.lines)


def test_pending_entry_is_refused_when_prices_come_back_too_soon(repos) -> None:
    rig = make_live(repos, ist(12, 0))
    tick(rig, ist(12, 20))
    rig.executor.submit_signal(Signal(symbol="SBIN", timestamp=ist(12, 15), strategy="t", side="LONG",
                                      price=100, reason="test"))
    step(rig, ist(12, 21, 5))  # outage
    tick(rig, ist(12, 25))  # back, but not healthy for 2 minutes yet: the fill is refused
    assert rig.executor.open_positions == {} and rig.executor.pending_entries == {}
    assert any("SKIPPED" in line and "price feed is down" in line for line in rig.lines)


def test_options_entry_is_blocked_while_the_feed_is_down(repos) -> None:
    rig = OptRig(repos)
    rig.track.risk.feed_status = SimpleNamespace(available=False)
    rig.track.strategy.script[ist(10, 0)] = LONG
    rig.futures_candle(ist(10, 0))
    rig.send(index_msg(24010, ist(10, 5, 1)))
    assert rig.track.executor.position is None and rig.track.pending_entry is None
    saved = repos.signals.collection.find_one({"track": OPTIONS_TRACK})
    assert saved["skip_code"] == "FEED_DOWN"


# ================================================================= 2. REST fallback for open positions

def test_rest_poller_asks_at_most_every_5_seconds_and_only_when_wanted() -> None:
    clock = Clock(ist(12, 30))
    fetch = FakeRestFetch({("NSE", "3045"): 99.0, ("NFO", "555"): 80.0})
    poller = RestLtpPoller(fetch, clock=clock)
    assert poller.poll_once() == 0 and fetch.calls == []  # nobody wants a price: idle
    poller.want("positions", [("NSE", "3045"), ("NFO", "555")])
    assert poller.poll_once() == 2
    assert fetch.calls == [{"NFO": ["555"], "NSE": ["3045"]}]  # ONE request for all of them
    clock.now += timedelta(seconds=4)
    assert poller.poll_once() == 0 and len(fetch.calls) == 1
    clock.now += timedelta(seconds=1)
    assert poller.poll_once() == 2 and len(fetch.calls) == 2
    assert poller.latest("NSE", "3045") == (99.0, clock.now)
    clock.now += timedelta(seconds=31)
    assert poller.latest("NSE", "3045") is None  # too old
    poller.want("positions", [])
    clock.now += timedelta(seconds=10)
    assert poller.poll_once() == 0 and len(fetch.calls) == 2
    with pytest.raises(ValueError):
        RestLtpPoller(fetch, interval_seconds=2)


def test_rest_poller_uses_the_shared_budget_and_the_readonly_gateway() -> None:
    client = SimpleNamespace(_request=lambda *a, **k: None, getMarketData=lambda mode, groups: {
        "status": True, "data": {"fetched": [
            {"exchange": "NSE", "tradingSymbol": "SBIN-EQ", "symbolToken": "3045", "ltp": 571.8},
            {"exchange": "NFO", "tradingSymbol": "X", "symbolToken": "555", "ltp": 0}],
            "unfetched": []}})
    budget = ApiBudget()
    install_budget(budget)
    fetch = market_data_ltp(ReadOnlyGateway(client=client))
    assert fetch({"NSE": ["3045"], "NFO": ["555"]}) == {("NSE", "3045"): 571.8}
    assert budget.by_endpoint()["market_data"]["rest_ltp_fallback"] == 1


def test_equity_stop_loss_checked_with_rest_price_and_marked(repos) -> None:
    rig = make_live(repos, ist(12, 0), rest_prices={("NSE", "3045"): 99.0})
    rig.executor.restore_position(equity_position(at=ist(12, 0)))
    tick(rig, ist(12, 20, 0))
    step(rig, ist(12, 21, 1))  # outage opens: SBIN is wanted from REST
    assert rig.poller.active
    rig.poller.poll_once()
    step(rig, ist(12, 21, 2))
    trade = repos.paper_trades.find_between(ist(0, 0), ist(23, 59))[0]
    assert trade.exit_reason == "STOP_LOSS" and trade.exit_price == 99.0
    assert trade.details["price_source"] == "REST fallback"
    assert any("EXIT" in line and "price source: REST fallback" in line for line in rig.lines)


def test_rest_price_never_fills_an_entry_and_stops_when_feed_is_back(repos) -> None:
    rig = make_live(repos, ist(12, 0), rest_prices={("NSE", "3045"): 100.5, ("NSE", "1594"): 50.0})
    rig.executor.restore_position(equity_position(at=ist(12, 0)))
    rig.executor.submit_signal(Signal(symbol="INFY", timestamp=ist(12, 0), strategy="t", side="LONG",
                                      price=50, reason="test"))
    tick(rig, ist(12, 20, 0))
    step(rig, ist(12, 21, 1))
    rig.poller.poll_once()
    step(rig, ist(12, 21, 2))
    assert rig.fetch.calls == [{"NSE": ["3045"]}]  # only the HELD symbol
    assert "INFY" in rig.executor.pending_entries and "INFY" not in rig.executor.open_positions
    assert rig.executor.open_positions["SBIN"].last_price == 100.5  # inside stop/target: still open
    tick(rig, ist(12, 23))  # feed back
    step(rig, ist(12, 23, 1))
    assert not rig.poller.active


def test_options_stop_loss_with_rest_price_is_marked(repos) -> None:
    rig = OptRig(repos)
    contract = enter(rig, ist(10, 0))
    stop = rig.track.executor.position.stop_loss
    assert rig.track.held_key() == ("NFO", contract.token)
    rig.track.on_rest_price(contract.token, stop - 1, ist(10, 30))
    trade = repos.paper_trades.find_between(ist(0, 0), ist(23, 59), track=OPTIONS_TRACK)[0]
    assert trade.exit_reason == "STOP_LOSS" and trade.details["price_source"] == "REST fallback"
    assert "price source: REST fallback" in rig.text


def test_options_time_stop_uses_the_rest_price(repos) -> None:
    rig = OptRig(repos)
    contract = enter(rig, ist(10, 0))  # entry 10:05:02
    rig.track.on_rest_price(contract.token, 101.0, ist(10, 49))  # no exit yet
    assert rig.track.executor.position is not None
    rig.track.exit_step(ist(10, 50, 5))  # time stop by the clock: fills with the REST quote
    trade = repos.paper_trades.find_between(ist(0, 0), ist(23, 59), track=OPTIONS_TRACK)[0]
    assert trade.exit_reason == "TIME_STOP" and trade.details["price_source"] == "REST fallback"


def test_rest_exit_checker_feeds_options_tracks(repos) -> None:
    seen = []
    track = fake_side(held_key=lambda: ("NFO", "555"),
                      on_rest_price=lambda token, price, at: seen.append((token, price)))
    rig = make_live(repos, ist(12, 0), rest_prices={("NFO", "555"): 80.0}, side_tracks=[track])
    tick(rig, ist(12, 20))
    step(rig, ist(12, 21, 1))
    rig.poller.poll_once()
    step(rig, ist(12, 21, 2))
    step(rig, ist(12, 21, 3))  # same REST price again: not handed over twice
    assert seen == [("555", 80.0)]


# ================================================================= 3. recovery

class RestartFeed(FakeFeed):
    def __init__(self) -> None:
        super().__init__()
        self.full_restarts = 0

    def full_restart(self) -> str | None:
        self.full_restarts += 1
        return None


def run_outage(rig, minutes: int, start=ist(12, 21, 0)) -> None:
    at = start
    while at <= start + timedelta(minutes=minutes):
        step(rig, at)
        at += timedelta(seconds=10)


def test_fresh_login_after_10_minutes_and_exit_after_30(repos) -> None:
    feed = RestartFeed()
    rig = make_live(repos, ist(12, 0), feed=feed)
    tick(rig, ist(12, 20, 0))
    feed.alive = False
    run_outage(rig, 9, start=ist(12, 20, 10))
    assert feed.full_restarts == 0 and rig.live.exit_requested is None
    run_outage(rig, 2, start=ist(12, 29, 10))  # 10 min after the outage started (12:20:00)
    assert feed.full_restarts == 1
    assert any("fresh login, new feed token and new socket" in line for line in rig.lines)
    run_outage(rig, 18, start=ist(12, 31, 10))
    assert feed.full_restarts == 2 and rig.live.exit_requested is None  # 12:40 relogin again
    run_outage(rig, 2, start=ist(12, 49, 10))
    assert rig.live.exit_requested == FEED_LOST_STOP
    saved = repos.system_state.get(FEED_DOWNTIME_KEY)
    assert saved["open_since"] is not None  # the restarted trader continues this outage
    assert any("EXITING to restart" in m for m in rig.sink.messages)


def test_no_exit_while_an_options_exit_is_pending(repos) -> None:
    feed = RestartFeed()
    busy = fake_side(track=SimpleNamespace(pending_exit=("TIME_STOP", ist(12, 0))))
    rig = make_live(repos, ist(12, 0), feed=feed, side_tracks=[busy])
    tick(rig, ist(12, 20, 0))
    feed.alive = False
    run_outage(rig, 31, start=ist(12, 20, 10))
    assert rig.live.exit_requested is None
    assert any("exit is still being processed" in line for line in rig.lines)
    busy.track.pending_exit = None
    step(rig, ist(12, 52))
    assert rig.live.exit_requested == FEED_LOST_STOP


def test_run_returns_feed_lost_stop(repos) -> None:
    feed = RestartFeed()
    rig = make_live(repos, ist(12, 0), feed=feed)
    feed.alive = False
    times = iter(ist(12, 20) + timedelta(seconds=15 * k) for k in range(10_000))
    rig.live.handle_messages([quote("3045", 100, 10, ist(12, 20))], ist(12, 20))
    assert rig.live.run(lambda: next(times)) == FEED_LOST_STOP


def test_silent_connected_feed_with_no_price_since_start_is_not_restarted(repos) -> None:
    """An NSE holiday: the socket connects but no price ever comes. No relogin, no exit."""
    feed = RestartFeed()
    rig = make_live(repos, ist(9, 10), feed=feed)
    run_outage(rig, 40, start=ist(9, 15))
    assert feed.full_restarts == 0 and rig.live.exit_requested is None
    assert not rig.health.available  # still no entries


def test_restart_continues_an_open_outage(repos) -> None:
    first = FeedHealth(repos.system_state)
    first.start(ist(12, 0))
    first.on_messages(ist(12, 20))
    first.check(ist(12, 21, 1), False)
    first.save(ist(12, 50, 30))
    second = FeedHealth(repos.system_state)  # the restarted trader
    second.start(ist(12, 52))
    assert second.outage_open and not second.available and second.outages == 1
    assert second.check(ist(12, 52, 1), False) == [fh.DIAGNOSE]  # diagnose again at once
    assert fh.EXIT not in second.check(ist(13, 21), False)  # its own 30 minutes, from 12:52
    assert fh.EXIT in second.check(ist(13, 22, 1), False)
    second.on_messages(ist(13, 0))
    assert second.closed_seconds == 40 * 60  # 12:20 -> 13:00


def test_old_open_outage_is_closed_not_resumed(repos) -> None:
    repos.system_state.set(FEED_DOWNTIME_KEY, {"trade_date": "2026-12-09", "seconds": 0, "outages": 1,
                                               "open_since": ist(10, 0).isoformat(),
                                               "updated_at": ist(10, 5).isoformat()})
    health = FeedHealth(repos.system_state)
    health.start(ist(12, 0))
    assert health.available and health.closed_seconds == 300


def test_full_restart_forces_a_fresh_login_within_the_minute() -> None:
    logins = []
    session = SimpleNamespace(jwt_token=SimpleNamespace(get_secret_value=lambda: "j"),
                              feed_token=SimpleNamespace(get_secret_value=lambda: "f"), client_code="C")
    refresher = FeedSessionRefresher(lambda s: logins.append(1) or s, session, clock=lambda: 100.0)
    refresher()
    refresher()  # within a minute: reused
    assert len(logins) == 1
    feed = MarketFeed(session, "key", ["3045"], ws_factory=lambda *a, **k: SimpleNamespace(
        connect=lambda: None, close_connection=lambda: None), refresh_session=refresher)
    assert feed.full_restart() is None and len(logins) == 2 and feed.connects == 1


def test_full_restart_reports_a_failed_login() -> None:
    session = SimpleNamespace(jwt_token=SimpleNamespace(get_secret_value=lambda: "j"),
                              feed_token=SimpleNamespace(get_secret_value=lambda: "f"), client_code="C")

    def broken(_s):
        raise ConnectionError("WinError 10060")

    feed = MarketFeed(session, "key", ["3045"], ws_factory=lambda *a, **k: SimpleNamespace(
        connect=lambda: None, close_connection=lambda: None),
        refresh_session=FeedSessionRefresher(broken, session))
    assert "WinError 10060" in feed.full_restart() and feed.connects == 1  # new socket anyway


def test_exit_code_5_is_known_to_both_supervisors() -> None:
    runner = load_script("run_paper_trader")
    assert runner.FEED_LOST_EXIT_CODE == 5
    ps1 = (ROOT / "scripts" / "start_trading_day.ps1").read_text(encoding="utf-8")
    assert f"$FeedLostExitCode = {runner.FEED_LOST_EXIT_CODE}" in ps1
    unit = (ROOT / "deploy" / "systemd" / "autotrade-bot.service").read_text(encoding="utf-8")
    assert "RestartPreventExitStatus=3" in unit and "Restart=on-failure" in unit  # 5 is restarted


# ================================================================= 4. diagnostics and alerts

def test_check_host_ok_dns_failure_and_tcp_timeout() -> None:
    resolve_ok = lambda host, port, type=None: [(2, 1, 6, "", ("1.2.3.4", port))]  # noqa: E731
    closed = []
    ok = diag.check_host("h", resolve=resolve_ok,
                         connect=lambda addr, timeout: SimpleNamespace(close=lambda: closed.append(addr)))
    assert ok.dns_ok and ok.tcp_ok and ok.addresses == ["1.2.3.4"] and closed == [("h", 443)]

    def no_dns(*a, **k):
        raise socket.gaierror(11001, "getaddrinfo failed")

    bad_dns = diag.check_host("h", resolve=no_dns)
    assert not bad_dns.dns_ok and "getaddrinfo failed" in bad_dns.dns_error and "TCP 443 not tried" in bad_dns.text()

    def timeout(*a, **k):
        raise TimeoutError("[WinError 10060] timed out")

    slow = diag.check_host("h", resolve=resolve_ok, connect=timeout)
    assert slow.dns_ok and not slow.tcp_ok and "10060" in slow.tcp_error


def test_verdicts() -> None:
    up, down = diag.HostCheck(host="x", tcp_ok=True), diag.HostCheck(host="y")
    assert diag.verdict(up, up) == "network OK / feed host reachable"
    assert diag.verdict(down, up) == "network OK / feed host unreachable"
    assert diag.verdict(down, down) == "network DOWN / feed host unreachable"
    result = diag.diagnose(check=lambda host: up if host == diag.API_HOST else down)
    assert result.verdict == diag.NETWORK_OK_FEED_UNREACHABLE
    assert diag.FEED_HOST == "smartapisocket.angelone.in" and diag.API_HOST == "apiconnect.angelone.in"


def test_down_alert_with_diagnosis_at_first_failure_and_every_10_minutes(repos) -> None:
    feed = RestartFeed()
    rig = make_live(repos, ist(12, 0), feed=feed)
    tick(rig, ist(12, 21, 0))
    feed.alive = False
    run_outage(rig, 25, start=ist(12, 21, 10))
    down = [m for m in rig.sink.messages if "Price feed DOWN" in m]
    assert len(down) == 3 and rig.alerts.diagnoses == 3  # 12:22:01, 12:32:01, 12:42:01
    assert "PROBLEM: Price feed DOWN" in down[0] and "still going on" in down[1]
    assert "Network check: network OK / feed host unreachable" in down[0]
    assert "NEW ENTRIES BLOCKED" in down[0]


def test_feed_back_alert_says_how_long_it_was_down(repos) -> None:
    rig = make_live(repos, ist(12, 0))
    tick(rig, ist(12, 21, 0))
    step(rig, ist(12, 22, 5))
    tick(rig, ist(12, 52, 30))
    back = [m for m in rig.sink.messages if "Price feed BACK" in m]
    assert len(back) == 1 and "after 31m 30s of downtime" in back[0]
    assert any("price feed BACK after 31m 30s" in line for line in rig.lines)


def test_old_feed_alert_is_not_sent_twice_when_feed_health_is_on() -> None:
    sent: list[str] = []
    alerts = AlertManager(SimpleNamespace(enabled=True, send=sent.append), clock=lambda: ist(11, 10))
    live = SimpleNamespace(feed=SimpleNamespace(alive=False), last_message_at=ist(11, 0),
                           feed_health=FeedHealth())
    AlertMonitor(alerts, live)._check_feed(ist(11, 10))
    assert sent == []


def test_format_duration() -> None:
    assert format_duration(42) == "42s" and format_duration(754) == "12m 34s"
    assert format_duration(3725) == "1h 02m"


# ================================================================= 5. summary and daily report

def test_daily_report_counts_downtime_and_feed_down_skips(repos) -> None:
    health = FeedHealth(repos.system_state)
    health.start(ist(12, 0))
    health.on_messages(ist(12, 20, 30))
    health.check(ist(12, 21, 31), False)
    health.on_messages(ist(12, 52, 30))  # 32 minutes down
    for n, code in enumerate(["FEED_DOWN", "FEED_DOWN", "TIME_WINDOW"]):
        repos.signals.insert(Signal(symbol="SBIN", timestamp=ist(12, 25 + n), strategy="t", side="LONG",
                                    price=100, reason="x", skip_code=code))
    report = build_daily_report(repos, ist(12, 0).date(), EQUITY_TRACK)
    assert report.feed_downtime_seconds == 32 * 60 and report.feed_outages == 1
    assert report.feed_down_skips == 2
    text = format_daily_report(report)
    assert "Feed downtime : 32m 00s (1 outage)" in text
    assert "FEED_DOWN     : 2 signal(s) skipped" in text
    assert build_daily_report(repos, ist(12, 0).date(), OPTIONS_TRACK).feed_down_skips == 0


def test_daily_report_without_outages_says_none(repos) -> None:
    text = format_daily_report(build_daily_report(repos, ist(12, 0).date()))
    assert "Feed downtime : none" in text and "FEED_DOWN     : 0" in text


def test_1531_summary_includes_downtime_and_skips(repos, monkeypatch) -> None:
    runner = load_script("run_paper_trader")
    monkeypatch.setattr(runner, "ist_today", lambda: ist(12, 0).date())
    repos.system_state.set(FEED_DOWNTIME_KEY, {"trade_date": "2026-12-09", "seconds": 1830.0,
                                               "outages": 2, "open_since": None, "updated_at": None})
    repos.signals.insert(Signal(symbol="SBIN", timestamp=ist(12, 25), strategy="t", side="LONG",
                                price=100, reason="x", skip_code="FEED_DOWN"))
    sink = Sink()
    runner.send_daily_summaries(AlertManager(sink, clock=lambda: ist(15, 31)), repos, {}, [EQUITY_TRACK])
    assert "Price feed down: 30m 30s (2 outages)" in sink.messages[0]
    assert "FEED_DOWN skips: 1" in sink.messages[0]


def test_1531_summary_from_memory_counts_feed_down_skips(monkeypatch) -> None:
    runner = load_script("run_paper_trader")
    monkeypatch.setattr(runner, "utc_now", lambda: ist(15, 30, 5))
    health = FeedHealth()
    health.start(ist(12, 0))
    health.on_messages(ist(12, 20))
    health.check(ist(12, 21, 1), False)
    health.on_messages(ist(12, 30))
    health.on_report("engine", "skipped", "x", {"reason": FEED_DOWN_REASON})
    health.on_report("options", "skipped", "x", {"reason": FEED_DOWN_REASON})
    health.on_report("engine", "skipped", "x", {"reason": "outside entry window"})
    sink = Sink()
    executor = SimpleNamespace(realised_pnl_today=0.0, closed_today=[])
    runner.send_daily_summaries(AlertManager(sink, clock=lambda: ist(15, 31)),
                                SimpleNamespace(guard=SimpleNamespace(available=False)), {},
                                [EQUITY_TRACK], executors={EQUITY_TRACK: executor}, feed_health=health)
    assert "Price feed down: 10m 00s (1 outage)" in sink.messages[0]
    assert "FEED_DOWN skips: 1" in sink.messages[0]


def test_heartbeat_shows_feed_status(repos) -> None:
    rig = make_live(repos, ist(12, 0))
    tick(rig, ist(12, 20))
    step(rig, ist(12, 21, 5))
    beat = rig.live.write_heartbeat(ist(12, 21, 5))
    assert beat["feed_status"] == "down" and beat["entries_allowed_by_feed"] is False
    assert beat["feed_downtime_today_s"] == 65.0
