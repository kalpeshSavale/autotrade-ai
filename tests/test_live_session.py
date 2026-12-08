"""Live session loop: heartbeat, feed watchdog/reconnect, waiting for the open, stopping."""

from datetime import timedelta

import pytest

from autotrade.config import Settings
from autotrade.data.candle_aggregator import CandleAggregator
from autotrade.db.repositories import Repositories
from autotrade.engine.live_session import HEARTBEAT_KEY, LiveSession, wait_for_market_open
from autotrade.engine.reporter import EventReporter
from autotrade.engine.trading_engine import TradingEngine
from autotrade.execution.paper_executor import PaperExecutor
from tests.live_fakes import TOKENS, FakeFeed, ScriptedStrategy, ist, quote


@pytest.fixture
def repos(db) -> Repositories:
    return Repositories.from_db(db)


def make_session(repos: Repositories, started_at, **kwargs):
    settings = Settings(_env_file=None)
    lines: list[str] = []
    reporter = EventReporter(repos.audit_log, print_fn=lines.append)
    engine = TradingEngine(settings, repos, ScriptedStrategy({}), PaperExecutor(settings, repos), reporter)
    feed = FakeFeed()
    session = LiveSession(engine, CandleAggregator(started_at=started_at), feed, TOKENS, reporter, **kwargs)
    return session, feed, lines


def test_heartbeat_written_every_30_seconds(repos) -> None:
    session, feed, _ = make_session(repos, ist(10, 0))
    session.start_feed(ist(10, 0))
    session.handle_messages([quote("3045", 100, 10, ist(10, 0, 1))], ist(10, 0, 1))
    session.step(ist(10, 0, 1))
    beat = repos.system_state.get(HEARTBEAT_KEY)
    assert beat["at"] == ist(10, 0, 1) and beat["status"] == "running" and beat["ticks"] == 1
    assert beat["mode"] == "paper" and beat["feed_connected"] is True
    session.step(ist(10, 0, 20))
    assert repos.system_state.get(HEARTBEAT_KEY)["at"] == ist(10, 0, 1)  # not yet
    session.step(ist(10, 0, 31))
    assert repos.system_state.get(HEARTBEAT_KEY)["at"] == ist(10, 0, 31)


def test_dead_feed_is_reconnected_with_growing_waits(repos) -> None:
    session, feed, lines = make_session(repos, ist(10, 0), reconnect_wait_seconds=(10, 40))
    session.start_feed(ist(10, 0))
    feed.alive = False
    session.step(ist(10, 0, 5))  # too soon after connecting: no check yet
    assert feed.connects == 1
    session.step(ist(10, 0, 10))
    assert feed.connects == 2 and "price feed is disconnected — reconnecting (attempt 1" in lines[-1]
    session.step(ist(10, 0, 15))
    assert feed.connects == 2  # waits 10 s before the next try
    session.step(ist(10, 0, 20))
    assert feed.connects == 3
    session.step(ist(10, 0, 39))
    assert feed.connects == 3  # now waits 20 s
    session.step(ist(10, 0, 40))
    assert feed.connects == 4
    assert repos.audit_log.recent(event="engine.warning")


def test_silent_feed_in_market_hours_is_reconnected(repos) -> None:
    session, feed, lines = make_session(repos, ist(10, 0), stale_feed_seconds=60)
    session.start_feed(ist(10, 0))
    session.handle_messages([quote("3045", 100, 10, ist(10, 0, 1))], ist(10, 0, 1))
    session.step(ist(10, 0, 50))
    assert feed.connects == 1
    session.step(ist(10, 1, 2))
    assert feed.connects == 2 and "no prices for 61 seconds" in lines[-1]


def test_no_reconnect_for_silence_before_the_open(repos) -> None:
    session, feed, _ = make_session(repos, ist(9, 0))
    session.start_feed(ist(9, 0))
    for minute in range(1, 15):
        session.step(ist(9, minute))
    assert feed.connects == 1  # no ticks before 09:15 is normal


def test_holiday_warning_when_no_ticks_after_open(repos) -> None:
    session, feed, lines = make_session(repos, ist(9, 14))
    session.start_feed(ist(9, 14))
    session.step(ist(9, 21))
    assert any("Is today an NSE holiday?" in line for line in lines)


def test_run_stops_at_1530(repos) -> None:
    session, feed, _ = make_session(repos, ist(15, 29, 58))
    times = iter([ist(15, 29, 58), ist(15, 29, 59), ist(15, 29, 59), ist(15, 30)])
    reason = session.run(clock=lambda: next(times))
    assert reason.startswith("market closed") and session.status == "stopped"
    assert feed.connects == 1


def test_run_stops_when_asked(repos) -> None:
    session, _, _ = make_session(repos, ist(11, 0))
    assert session.run(clock=lambda: ist(11, 0), should_stop=lambda: True) == "stop requested"


def test_wait_for_market_open_sleeps_until_just_before_0915(repos) -> None:
    lines: list[str] = []
    clock = {"now": ist(9, 0)}
    beats = []

    def sleep(seconds: float) -> None:
        clock["now"] += timedelta(seconds=seconds)

    wait_for_market_open(lambda: clock["now"], sleep, EventReporter(None, print_fn=lines.append),
                         heartbeat=beats.append)
    assert clock["now"] == ist(9, 14)  # one minute before the open
    assert "Waiting until 09:14" in lines[0]
    assert len(beats) == 28  # every 30 s for 14 minutes


def test_wait_for_market_open_returns_at_once_after_open() -> None:
    calls = []
    wait_for_market_open(lambda: ist(10, 0), calls.append, EventReporter(None, print_fn=calls.append))
    assert calls == []
