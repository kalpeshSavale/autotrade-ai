"""10 Dec 2026 fixes, part 2: stalls (I18).

On 10 Dec the main loop spent 13:15-13:25 inside the history catch-up (retrying
rate-limited requests); nothing else ran meanwhile. These tests prove:
  * every Angel One call has a hard time limit (a call that hangs forever times out);
  * while the main loop is stuck in such a call, the TICK THREAD still closes an
    open position at its stop-loss;
  * the stall monitor writes a thread dump, names the main thread's top frame in the
    alert, and blocks new entries; after STALL_EXIT_MINUTES it asks to exit;
  * console output can never block the trader.
"""

from __future__ import annotations

import io
import queue
import sys
import threading
import time
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import MagicMock

import pytest

from autotrade.alerts.monitor import LoopWatchdog
from autotrade.broker.instruments import Instrument
from autotrade.broker.readonly_gateway import BrokerTimeoutError, ReadOnlyGateway
from autotrade.config import Settings
from autotrade.console import NonBlockingStream, install_nonblocking_console, restore_console
from autotrade.console import disable_quickedit as real_disable_quickedit
from autotrade.data.candle_aggregator import CandleAggregator
from autotrade.data.candles import CandleFetcher
from autotrade.db import mongo
from autotrade.db.repositories import Repositories
from autotrade.engine.catch_up import GapFiller
from autotrade.engine.live_session import LiveSession, TickWorker
from autotrade.engine.reporter import EventReporter
from autotrade.engine.trading_engine import TradingEngine
from autotrade.execution.paper_executor import PaperExecutor
from autotrade.options.isolation import IsolatedTrack
from autotrade.risk.risk_manager import LOOP_STALLED_REASON, AccountSnapshot
from tests.conftest import FAKE_SECRETS
from tests.live_fakes import ScriptedStrategy, ist, quote
from tests.options_fakes import OptRig
from tests.test_alerts import manager
from tests.test_options_track import enter

TOKEN, SYMBOL = "3499", "TATASTEEL"
TATA = Instrument(symbol=SYMBOL, trading_symbol=f"{SYMBOL}-EQ", token=TOKEN)


class Hang:
    """A broker SDK method that never answers until released."""

    def __init__(self) -> None:
        self.release = threading.Event()
        self.calls = 0

    def __call__(self, *_args: Any, **_kwargs: Any) -> Any:
        self.calls += 1
        self.release.wait(30)
        return {"status": True, "data": []}


class QueueFeed:
    """Thread-safe fake price feed (like MarketFeed: a queue drained by the tick thread)."""

    def __init__(self) -> None:
        self.alive = True
        self.connects = 0
        self._queue: queue.Queue[dict[str, Any]] = queue.Queue()

    def start(self) -> None:
        self.connects += 1

    def stop(self) -> None:
        pass

    def reconnect(self) -> None:
        self.connects += 1

    def put(self, message: dict[str, Any]) -> None:
        self._queue.put(message)

    def drain(self, timeout: float = 0.5) -> list[dict[str, Any]]:
        try:
            items = [self._queue.get(timeout=timeout)]
        except queue.Empty:
            return []
        while True:
            try:
                items.append(self._queue.get_nowait())
            except queue.Empty:
                return items


class NoWaitLimiter:
    def acquire(self) -> None:
        pass


def wait_for(condition, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return condition()


@pytest.fixture
def repos(db) -> Repositories:
    return Repositories.from_db(db)


# ---------------------------------------------------------------- hard time limits

def test_a_hanging_angel_one_call_times_out() -> None:
    hang = Hang()
    client = MagicMock()
    client.getCandleData.side_effect = hang
    client.ltpData.side_effect = hang
    client.generateSession.side_effect = hang
    gateway = ReadOnlyGateway(client=client, timeout_seconds=0.3)
    try:
        for call in (lambda: gateway.get_candle_data({}), lambda: gateway.ltp_data("NSE", "X", "1"),
                     lambda: gateway.login("C1", "1234", "123456")):
            started = time.monotonic()
            with pytest.raises(BrokerTimeoutError, match="within 0.3s"):
                call()
            assert time.monotonic() - started < 2.0
    finally:
        hang.release.set()


def test_fast_calls_and_errors_pass_through_unchanged() -> None:
    client = MagicMock()
    client.ltpData.return_value = {"status": True, "data": {"ltp": 101.5}}
    client.getCandleData.side_effect = ConnectionError("reset")
    gateway = ReadOnlyGateway(client=client, timeout_seconds=1)
    assert gateway.ltp_data("NSE", "X", "1")["data"]["ltp"] == 101.5
    with pytest.raises(ConnectionError):
        gateway.get_candle_data({})


def test_login_uses_the_broker_timeout_setting() -> None:
    from autotrade.broker import session as broker_session

    captured: dict[str, Any] = {}

    class Gateway:
        def __init__(self, api_key: str, timeout_seconds: float) -> None:
            captured["timeout"] = timeout_seconds

        def login(self, *_args: Any) -> Any:
            return {"status": False, "message": "refused"}

    settings = Settings(_env_file=None, broker_timeout_seconds=7, **FAKE_SECRETS)
    original = broker_session.ReadOnlyGateway
    broker_session.ReadOnlyGateway = Gateway  # type: ignore[misc]
    try:
        with pytest.raises(broker_session.LoginError):
            broker_session.login(settings, totp_factory=lambda s: "123456")
    finally:
        broker_session.ReadOnlyGateway = original  # type: ignore[misc]
    assert captured["timeout"] == 7


def test_mongodb_timeouts_come_from_settings() -> None:
    seen: dict[str, Any] = {}
    settings = Settings(_env_file=None, mongodb_socket_timeout_ms=8000, **FAKE_SECRETS)
    mongo.create_client(settings, client_factory=lambda uri, **kw: seen.update(kw))
    assert seen["serverSelectionTimeoutMS"] == 5000 and seen["connectTimeoutMS"] == 5000
    assert seen["socketTimeoutMS"] == 8000


# ---------------------------------------------------------------- the 10 Dec stall, replayed

class StallDay:
    """Equity paper position on TATASTEEL; the history API then hangs during a catch-up."""

    def __init__(self, db, tmp_path) -> None:
        self.settings = Settings(_env_file=None, paper_slippage_pct=0, **FAKE_SECRETS)
        self.repos = Repositories.from_db(db)
        self.lines: list[str] = []
        self.executor = PaperExecutor(self.settings, self.repos)
        self.reporter = EventReporter(None, print_fn=self.lines.append)
        self.engine = TradingEngine(self.settings, self.repos,
                                    ScriptedStrategy({(SYMBOL, ist(14, 20)): "LONG"}),
                                    self.executor, self.reporter)
        self.feed = QueueFeed()
        self.session = LiveSession(self.engine, CandleAggregator(started_at=ist(14, 15)), self.feed,
                                   {TOKEN: SYMBOL}, self.reporter)
        self.session.start_feed(ist(14, 15))
        self.volume = 1_000_000
        self.hang = Hang()
        client = MagicMock()
        client.getCandleData.side_effect = self.hang
        gateway = ReadOnlyGateway(client=client, timeout_seconds=1.5)
        self.fetcher = CandleFetcher(gateway, NoWaitLimiter(), max_retries=0)
        self.alerts, self.sink, _ = manager()
        self.dog = LoopWatchdog(self.alerts, clock=datetime.now, stuck_after=timedelta(milliseconds=200),
                                dump_dir=tmp_path)
        self.dog.clock = lambda: datetime.now().astimezone()

    def msg(self, price: float, at: datetime) -> dict[str, Any]:
        self.volume += 500
        return quote(TOKEN, price, self.volume, at)

    def open_position(self) -> None:
        t = ist(14, 20)
        while t < ist(14, 25):
            self.session.handle_messages([self.msg(165.0, t)], t)
            self.session.step(t)
            t += timedelta(seconds=10)
        self.session.handle_messages([self.msg(165.20, ist(14, 25, 1))], ist(14, 25, 1))
        self.session.step(ist(14, 25, 4))
        assert SYMBOL in self.executor.open_positions
        assert self.executor.open_positions[SYMBOL].stop_loss == 164.21


def test_hanging_history_call_stall_dump_and_tick_thread_still_exits_at_stop_loss(db, tmp_path) -> None:
    day = StallDay(db, tmp_path)
    day.open_position()
    # No ticks 14:25-14:35 (feed problem); a tick in the 14:35 candle. When that candle
    # closes, the catch-up must download the missing 14:25/14:30 candles: the call HANGS.
    day.session.handle_messages([day.msg(164.90, ist(14, 36))], ist(14, 36))
    day.session.gap_filler = GapFiller(day.fetcher, {SYMBOL: TATA}, day.reporter)
    day.executor.risk.loop_status = day.dog

    tick_clock = {"now": ist(14, 40, 5)}
    worker = TickWorker(day.session, lambda: tick_clock["now"], drain_timeout=0.05)
    worker.start()
    day.dog.beat()
    step = threading.Thread(target=day.session.step, args=(ist(14, 40, 3),), name="fake-main-loop")
    step.start()
    try:
        assert wait_for(lambda: day.hang.calls == 1), "the catch-up download should be running"
        day.dog.main_thread_id = step.ident

        # 1. The tick thread closes the position at the stop-loss WHILE the main loop hangs.
        day.feed.put(day.msg(164.00, ist(14, 40, 10)))
        assert wait_for(lambda: SYMBOL not in day.executor.open_positions, timeout=1.0)
        assert step.is_alive(), "the exit happened while the main loop was still stuck"
        trade = day.repos.paper_trades.find_between(ist(0, 0), ist(23, 59))[0]
        assert trade.exit_reason == "STOP_LOSS" and trade.exit_price == 164.00
        assert trade.exit_time == ist(14, 40, 10)

        # 2. Stall monitor: thread dump, top frame in the alert, new entries blocked.
        time.sleep(0.3)
        day.dog.check()
        assert not day.executor.risk.loop_ok()
        decision = day.executor.risk.check_entry("INFY", "LONG", 1500.0, ist(14, 40, 10), AccountSnapshot())
        assert not decision.approved and decision.reason == LOOP_STALLED_REASON
        dumps = list(tmp_path.glob("stall_*.log"))
        assert len(dumps) == 1
        dump = dumps[0].read_text(encoding="utf-8")
        assert "Main thread top frame" in dump and "call_with_timeout" in dump
        alert = day.sink.messages[-1]
        assert "Main loop STUCK" in alert and "Main thread is at:" in alert
        assert "readonly_gateway.py" in alert and "in call_with_timeout" in alert
        assert "NEW ENTRIES BLOCKED" in alert and str(dumps[0]) in alert

        # 3. The hanging call gives up after its time limit; the main loop carries on.
        step.join(timeout=5)
        assert not step.is_alive()
        day.dog.beat()
        day.dog.check()
        assert day.executor.risk.loop_ok() and "RESOLVED: Main loop STUCK" in day.sink.messages[-1]
    finally:
        day.hang.release.set()
        worker.stop()
        step.join(timeout=5)


def test_catch_up_download_does_not_hold_the_lock(db, tmp_path) -> None:
    day = StallDay(db, tmp_path)
    day.open_position()
    day.session.handle_messages([day.msg(164.90, ist(14, 36))], ist(14, 36))
    day.session.gap_filler = GapFiller(day.fetcher, {SYMBOL: TATA}, day.reporter)
    step = threading.Thread(target=day.session.step, args=(ist(14, 40, 3),))
    step.start()
    try:
        assert wait_for(lambda: day.hang.calls == 1)
        got = day.session.lock.acquire(timeout=0.5)
        assert got, "the tick thread must be able to take the lock during a download"
        day.session.lock.release()
    finally:
        day.hang.release.set()
        step.join(timeout=5)


def test_stall_monitor_asks_to_exit_after_the_limit() -> None:
    alerts, sink, _ = manager()
    reasons: list[str] = []
    dog = LoopWatchdog(alerts, clock=lambda: datetime.now().astimezone(),
                       stuck_after=timedelta(milliseconds=50), exit_after=timedelta(milliseconds=150),
                       on_exit=reasons.append)
    dog.beat()
    time.sleep(0.08)
    dog.check()
    assert reasons == [] and not dog.available
    time.sleep(0.1)
    dog.check()
    dog.check()
    assert len(reasons) == 1 and "main loop stalled" in reasons[0]


def test_options_exits_run_on_the_tick_thread_without_the_main_loop(repos) -> None:
    rig = OptRig(repos)
    enter(rig, ist(10, 0))
    assert rig.track.executor.position is not None
    session = LiveSession(MagicMock(), CandleAggregator(started_at=ist(9, 0)), QueueFeed(), {},
                          rig.track.reporter, side_tracks=[IsolatedTrack(rig.track, rig.track.reporter)])
    session.engine.on_tick = lambda tick: None
    # 46 minutes later, no option tick at all and the main loop never ran: the tick
    # thread's exit checks still close it at the time stop (last known quote).
    session.process_ticks([], ist(10, 51))
    assert rig.track.executor.position is None
    trades = repos.paper_trades.find_between(ist(0, 0), ist(23, 59), track=rig.track.name)
    assert [t.exit_reason for t in trades] == ["TIME_STOP"]


def test_options_entries_are_blocked_while_the_main_loop_is_stalled(repos) -> None:
    rig = OptRig(repos)

    class Stalled:
        available = False

    rig.track.risk.loop_status = Stalled()
    enter(rig, ist(10, 0))
    assert rig.track.executor.position is None and LOOP_STALLED_REASON in rig.text


def test_tick_thread_error_stops_the_trader_like_before(repos) -> None:
    feed = QueueFeed()
    feed.drain = MagicMock(side_effect=RuntimeError("feed exploded"))  # type: ignore[method-assign]
    session = LiveSession(MagicMock(), CandleAggregator(started_at=ist(9, 0)), feed, {},
                          EventReporter(None, print_fn=lambda line: None))
    worker = TickWorker(session, lambda: ist(10, 0))
    worker.start()
    assert wait_for(lambda: not worker.alive)
    with pytest.raises(RuntimeError, match="feed exploded"):
        worker.raise_if_failed()


def test_threaded_run_uses_the_tick_thread(db) -> None:
    settings = Settings(_env_file=None, **FAKE_SECRETS)
    repos = Repositories.from_db(db)
    engine = TradingEngine(settings, repos, ScriptedStrategy({}), PaperExecutor(settings, repos),
                           EventReporter(None, print_fn=lambda line: None))
    feed = QueueFeed()
    session = LiveSession(engine, CandleAggregator(started_at=ist(10, 0)), feed, {TOKEN: SYMBOL},
                          engine.reporter, exit_thread=True, sleep=lambda s: time.sleep(0.01))
    for k in range(5):
        feed.put(quote(TOKEN, 165.0 + k, 1000 + k, ist(10, 0, k + 1)))
    loops = {"n": 0}

    def stop() -> bool:
        loops["n"] += 1
        return session.ticks >= 5 or loops["n"] > 300

    assert session.run(lambda: ist(10, 0, 30), should_stop=stop) == "stop requested"
    assert session.ticks == 5 and session.worker is not None and not session.worker.alive


# ---------------------------------------------------------------- console never blocks

class BlockedConsole(io.StringIO):
    """Like a console window in QuickEdit selection mode: write() does not return."""

    def __init__(self) -> None:
        super().__init__()
        self.unblock = threading.Event()

    def write(self, text: str) -> int:
        self.unblock.wait(10)
        return super().write(text)


def test_print_never_blocks_even_when_the_window_is_frozen() -> None:
    target = BlockedConsole()
    stream = NonBlockingStream(target, max_items=10)
    started = time.monotonic()
    for k in range(50):
        stream.write(f"line {k}\n")
    assert time.monotonic() - started < 0.5  # never waited for the window
    assert stream.dropped > 0  # the queue filled up: lines dropped, trading not blocked
    target.unblock.set()
    assert stream.drain(3.0)
    assert "line 0" in target.getvalue()


def test_install_and_restore_console_streams() -> None:
    original_out, original_err = sys.stdout, sys.stderr
    _, out, err = install_nonblocking_console()
    try:
        assert isinstance(sys.stdout, NonBlockingStream) and isinstance(sys.stderr, NonBlockingStream)
        print("hello from the trader")
    finally:
        restore_console(out, err)
    assert sys.stdout is original_out and sys.stderr is original_err


def test_disable_quickedit_clears_the_quickedit_bit() -> None:
    class Kernel32:
        def __init__(self) -> None:
            self.set_to: int | None = None

        def GetStdHandle(self, _which: int) -> int:  # noqa: N802 - Windows API name
            return 7

        def GetConsoleMode(self, _handle: int, mode_ref: Any) -> int:  # noqa: N802
            mode_ref._obj.value = 0x0040 | 0x0001 | 0x0080
            return 1

        def SetConsoleMode(self, _handle: int, mode: int) -> int:  # noqa: N802
            self.set_to = mode
            return 1

    kernel = Kernel32()
    if sys.platform == "win32":
        assert real_disable_quickedit(kernel) is True
        assert kernel.set_to is not None and not kernel.set_to & 0x0040 and kernel.set_to & 0x0080
    else:  # pragma: no cover
        assert real_disable_quickedit(kernel) is False
