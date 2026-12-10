"""10 Dec 2026 fixes, part 3: restarts and rate limits (I20-I23).

What happened: the trader was started 4 times between 12:19 and 13:04. Every start
asked Angel One for history for ~50 symbols (warm-up) and again for all 50 at the
first candle close (catch-up), each rate-limited request was retried 4 times, and
the rate limit lasted the whole afternoon. check_setup then FAILED at 12:50 on the
RELIANCE candle check, so the start script gave up.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from datetime import timedelta
from pathlib import Path
from unittest.mock import MagicMock

import mongomock
import pandas as pd
import pytest

from autotrade import setup_check as sc
from autotrade.broker.rate_limit_breaker import RateLimitBreaker, RateLimitPaused, is_rate_limit_error
from autotrade.broker.readonly_gateway import ReadOnlyGateway
from autotrade.config import Settings
from autotrade.data.candle_aggregator import AggregatedCandle
from autotrade.data.candles import CandleFetchError, CandleFetcher
from autotrade.data.warmup import load_warmup
from autotrade.db.models import Candle
from autotrade.db.repositories import Repositories
from autotrade.engine.catch_up import GapFiller, warm_up
from autotrade.engine.reporter import EventReporter
from autotrade.engine.trading_engine import TradingEngine
from autotrade.engine.warmup_retry import WarmupRetrier
from autotrade.execution.paper_executor import PaperExecutor
from autotrade.single_instance import (ALREADY_RUNNING_EXIT_CODE, AlreadyRunningError,
                                       SingleInstanceLock, is_running)
from tests.conftest import FAKE_SECRETS
from tests.live_fakes import DAY, INSTRUMENTS, FakeFetcher, ScriptedStrategy, ist
from tests.test_daily_start import SCRIPTS
from tests.test_scripts import load_script
from tests.test_setup_check import EQUITY_MAP, NOW, fake_client

PROJECT = Path(__file__).resolve().parent.parent
RATE_LIMITED = {"status": False, "message": "Access denied because of exceeding access rate",
                "errorcode": "", "data": None}
TOO_MANY = {"status": False, "message": "Too many requests", "errorcode": "AB1021", "data": None}
OK = {"status": True, "data": [["2024-01-02T09:15:00+05:30", 1, 1, 1, 1, 1]]}


def flat(symbol: str, t) -> float:
    return 100.0


class Clock:
    def __init__(self, t: float = 1_000_000.0) -> None:
        self.t = t
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.t += seconds


class NoWaitLimiter:
    def acquire(self) -> None:
        pass


@pytest.fixture
def repos(db) -> Repositories:
    return Repositories.from_db(db)


def make_engine(repos: Repositories) -> TradingEngine:
    settings = Settings(_env_file=None, **FAKE_SECRETS)
    return TradingEngine(settings, repos, ScriptedStrategy({}), PaperExecutor(settings, repos),
                         EventReporter(None, print_fn=lambda line: None))


# ---------------------------------------------------------------- single instance

def test_second_trader_start_is_refused_with_the_pid(tmp_path) -> None:
    path = tmp_path / "paper_trader.lock"
    first = SingleInstanceLock(path)
    first.acquire()
    try:
        with pytest.raises(AlreadyRunningError) as info:
            SingleInstanceLock(path).acquire()
        assert info.value.pid == os.getpid()
        assert f"already running (PID {os.getpid()})" in str(info.value)
        assert is_running(path) == os.getpid()
    finally:
        first.release()
    assert is_running(path) is None  # free again


def test_run_paper_trader_exits_with_already_running(tmp_path, monkeypatch, capsys) -> None:
    script = load_script("run_paper_trader")
    monkeypatch.setattr(script, "LOG_DIR", tmp_path)
    monkeypatch.setattr(script, "run", lambda *_: pytest.fail("a second trader must not start"))
    holder = SingleInstanceLock(tmp_path / "paper_trader.lock")
    holder.acquire()
    try:
        assert script.main([]) == ALREADY_RUNNING_EXIT_CODE == 3
        assert f"already running (PID {os.getpid()})" in capsys.readouterr().out
        assert script.main(["--is-running"]) == 3
    finally:
        holder.release()
    assert script.main(["--is-running"]) == 0


def test_lock_held_by_another_process_and_released_when_it_dies(tmp_path) -> None:
    path = tmp_path / "paper_trader.lock"
    code = ("import sys, time; sys.path.insert(0, sys.argv[1]);"
            "from autotrade.single_instance import SingleInstanceLock;"
            "lock = SingleInstanceLock(__import__('pathlib').Path(sys.argv[2])); lock.acquire();"
            "print(__import__('os').getpid(), flush=True); time.sleep(60)")
    child = subprocess.Popen([sys.executable, "-c", code, str(PROJECT), str(path)],
                             stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout is not None
        child_pid = int(child.stdout.readline().strip())  # the venv launcher starts a child python
        assert is_running(path) == child_pid
        os.kill(child_pid, signal.SIGTERM)  # like a crash or closing the window: no clean-up
    finally:
        child.kill()
        child.wait(timeout=10)
    deadline = time.monotonic() + 10
    while is_running(path) is not None and time.monotonic() < deadline:
        time.sleep(0.1)
    assert is_running(path) is None  # no stale lock after a crash or a closed window


# ---------------------------------------------------------------- rate-limit circuit breaker

def test_breaker_pauses_for_3_minutes_and_retries_never_extend_it() -> None:
    clock = Clock()
    breaker = RateLimitBreaker(clock=clock, sleep=clock.sleep)
    assert breaker.pause_seconds == 180
    assert breaker.trip("exceeding access rate")
    until = breaker.blocked_until
    clock.t += 100
    assert not breaker.trip("again")  # a second rate-limit answer during the pause
    assert breaker.blocked_until == until  # ... does not extend it
    with pytest.raises(RateLimitPaused):
        breaker.before_request()
    assert breaker.refused == 1
    clock.t = until + 0.1
    breaker.before_request()  # pause over


def test_breaker_resumes_slowly_after_the_pause() -> None:
    clock = Clock()
    breaker = RateLimitBreaker(pause_seconds=180, resume_interval=3, resume_window=120,
                               clock=clock, sleep=clock.sleep)
    breaker.trip("AB1021")
    clock.t = breaker.blocked_until
    for _ in range(4):
        breaker.before_request()
    assert clock.sleeps == [3, 3, 3]  # one request every 3 s while resuming
    clock.t += 200  # resume window over: normal speed
    clock.sleeps.clear()
    breaker.before_request()
    breaker.before_request()
    assert clock.sleeps == []


def test_breaker_pause_survives_a_restart(tmp_path) -> None:
    clock = Clock()
    state = tmp_path / "history_rate_limit.json"
    RateLimitBreaker(state_file=state, clock=clock).trip("exceeding access rate")
    again = RateLimitBreaker(state_file=state, clock=clock)
    assert again.is_open() and 179 < again.seconds_left() <= 180


def test_rate_limit_answers_are_recognised() -> None:
    for text in ("Access denied because of exceeding access rate", "Broker error AB1021: Too many requests",
                 "rate limit"):
        assert is_rate_limit_error(text)
    assert not is_rate_limit_error("Connection reset")


def test_breaker_pauses_all_history_calls_for_every_symbol() -> None:
    client = MagicMock()
    client.getCandleData.side_effect = [TOO_MANY] + [OK] * 10
    clock = Clock()
    breaker = RateLimitBreaker(clock=clock, sleep=clock.sleep)
    fetcher = CandleFetcher(ReadOnlyGateway(client=client), NoWaitLimiter(), sleep=clock.sleep,
                            breaker=breaker)
    with pytest.raises(CandleFetchError, match="paused"):
        fetcher.fetch(INSTRUMENTS["SBIN"], ist(9, 15), ist(10, 0))
    for symbol in ("INFY", "TCS", "SBIN"):  # every other request during the pause: refused locally
        with pytest.raises(CandleFetchError, match="paused"):
            fetcher.fetch(INSTRUMENTS[symbol], ist(9, 15), ist(10, 0))
    assert client.getCandleData.call_count == 1
    assert clock.sleeps == []  # nobody waited: the main loop is never held up
    clock.t = breaker.blocked_until + 1
    fetcher.fetch(INSTRUMENTS["TCS"], ist(9, 15), ist(10, 0))
    assert client.getCandleData.call_count == 2


def test_background_loader_waits_during_the_pause_without_counting_attempts() -> None:
    paused = {"on": True}
    loads: list[str] = []
    retrier = WarmupRetrier([INSTRUMENTS["SBIN"], INSTRUMENTS["INFY"]],
                            load=lambda inst, at: loads.append(inst.symbol) or pd.DataFrame(),
                            waits=(0, 300), paused=lambda: paused["on"])
    assert retrier.run_once() == 0 and loads == []
    assert retrier.failing(1) == []  # no attempt counted during the pause
    paused["on"] = False
    assert retrier.run_once() == 2 and sorted(loads) == ["INFY", "SBIN"]


# ---------------------------------------------------------------- gentle mid-day catch-up

def store_history(repos: Repositories, symbols: list[str], until) -> None:
    fetcher = FakeFetcher(flat)
    for symbol in symbols:
        frame = fetcher.fetch(INSTRUMENTS[symbol], ist(9, 15, day=DAY - timedelta(days=7)), until)
        repos.candles.upsert_dataframe(symbol, frame)


def test_restart_with_a_small_gap_downloads_nothing_at_warm_up(repos) -> None:
    symbols = ["SBIN", "INFY", "TCS"]
    store_history(repos, symbols, ist(12, 40))  # the last saved candle: 12:40-12:45
    fetcher = FakeFetcher(flat)
    engine = make_engine(repos)
    result = warm_up(engine, fetcher, [INSTRUMENTS[s] for s in symbols], ist(13, 4),
                     EventReporter(None, print_fn=lambda line: None), defer_under=timedelta(minutes=30))
    assert fetcher.calls == []  # no bulk history request at all
    assert result.requests == 0 and sorted(result.deferred) == sorted(symbols)
    assert result.deferred["SBIN"] == ist(12, 45)
    assert len(engine.history("SBIN")) > 200  # indicators warmed up from MongoDB


def test_restart_with_a_big_gap_still_downloads(repos) -> None:
    store_history(repos, ["SBIN"], ist(11, 55))  # 69 minutes missing
    fetcher = FakeFetcher(flat)
    load = load_warmup(repos.candles.find_dataframe("SBIN", ist(9, 15, day=DAY - timedelta(days=10)),
                                                    ist(13, 4)),
                       fetcher, INSTRUMENTS["SBIN"], ist(13, 4), defer_under=timedelta(minutes=30))
    assert load.requested and load.deferred_from is None and len(fetcher.calls) == 1


def agg(symbol: str, start, partial: bool) -> AggregatedCandle:
    return AggregatedCandle(candle=Candle(symbol=symbol, timestamp=start, open=100, high=101, low=99,
                                          close=100, volume=1000), partial=partial)


def test_first_candle_after_restart_uses_no_bulk_history(repos) -> None:
    symbols = ["SBIN", "INFY", "TCS"]
    store_history(repos, symbols, ist(13, 0))
    engine = make_engine(repos)
    for s in symbols:
        engine.load_history(s, repos.candles.find_dataframe(s, ist(9, 15, day=DAY - timedelta(days=10)),
                                                            ist(13, 5)))
    fetcher = FakeFetcher(flat)
    sleeps: list[float] = []
    retrier = WarmupRetrier([], load=lambda inst, at: pd.DataFrame(), clock=lambda: ist(13, 20, 3),
                            spacing_seconds=2.0, sleep=sleeps.append)
    filler = GapFiller(fetcher, INSTRUMENTS, EventReporter(None, print_fn=lambda line: None),
                       background=retrier, background_under=timedelta(minutes=30))
    # Restarted at 13:12: the 13:10 candle is partial for every symbol.
    candles, no_signal = filler.fill(engine, [agg(s, ist(13, 10), partial=True) for s in symbols])
    assert fetcher.calls == []  # 10 Dec: "Catching up 50 partial/missing candles" -> now nothing
    assert no_signal == set(symbols) and retrier.waiting_symbols() == set(symbols)
    assert [c.timestamp for c in candles] == [ist(13, 10)] * 3
    engine.on_candle_batch(candles, skip_signals=no_signal)

    # Background: one symbol at a time, with a pause between requests.
    assert retrier.run_once() == 3
    assert len(fetcher.calls) == 3 and sleeps == [2.0, 2.0]
    assert retrier.apply_ready(engine, EventReporter(None, print_fn=lambda line: None)) == 3
    assert retrier.waiting_symbols() == set()
    _, no_signal = filler.fill(engine, [agg(s, ist(13, 15), partial=False) for s in symbols])
    assert no_signal == set()  # gaps filled: signals allowed again
    assert len(fetcher.calls) == 3


def test_a_gap_of_30_minutes_or_more_is_downloaded_at_once(repos) -> None:
    store_history(repos, ["SBIN"], ist(12, 0))
    engine = make_engine(repos)
    engine.load_history("SBIN", repos.candles.find_dataframe("SBIN", ist(9, 15, day=DAY - timedelta(days=10)),
                                                             ist(12, 5)))
    fetcher = FakeFetcher(flat)
    retrier = WarmupRetrier([], load=lambda inst, at: pd.DataFrame())
    filler = GapFiller(fetcher, INSTRUMENTS, EventReporter(None, print_fn=lambda line: None),
                       background=retrier, background_under=timedelta(minutes=30))
    filler.fill(engine, [agg("SBIN", ist(12, 40), partial=False)])  # 12:05-12:40 missing
    assert len(fetcher.calls) == 1 and retrier.waiting_symbols() == set()


# ---------------------------------------------------------------- check_setup

def run_checks(tmp_path, client, mongo_factory=mongomock.MongoClient):
    env = tmp_path / ".env"
    env.write_text("# test\n", encoding="utf-8")
    settings = Settings(_env_file=None, **FAKE_SECRETS)
    return sc.run_checks(env_path=env, settings_factory=lambda: settings, mongo_client_factory=mongo_factory,
                         gateway_factory=lambda key: ReadOnlyGateway(client=client),
                         instrument_loader=lambda: EQUITY_MAP,
                         fetcher_factory=lambda gw: CandleFetcher(gw, sleep=lambda s: None),
                         now_factory=lambda: NOW)


def test_check_setup_rate_limit_is_a_warning_when_login_and_mongodb_pass(tmp_path) -> None:
    client = fake_client()
    client.getCandleData.return_value = RATE_LIMITED
    results = {r.name: r for r in run_checks(tmp_path, client)}
    candles = results["RELIANCE 5-min candles"]
    assert candles.status == "WARN" and "rate limit" in candles.detail
    assert results["SmartAPI login"].status == "PASS" and results["MongoDB ping + indexes"].status == "PASS"
    assert client.getCandleData.call_count == 1  # not retried 4 times any more


def test_check_setup_rate_limit_is_a_failure_when_mongodb_fails_too(tmp_path) -> None:
    client = fake_client()
    client.getCandleData.return_value = TOO_MANY

    def broken_mongo(*_args, **_kwargs):
        raise RuntimeError("SSL handshake failed")

    results = {r.name: r for r in run_checks(tmp_path, client, broken_mongo)}
    assert results["RELIANCE 5-min candles"].status == "FAIL"


def test_check_setup_script_exits_0_with_a_warning(monkeypatch, capsys) -> None:
    script = load_script("check_setup")
    warn = sc.CheckResult(name="RELIANCE 5-min candles", status="WARN", detail="Angel One rate limit")
    monkeypatch.setattr(script, "run_checks", lambda **kw: [sc.CheckResult(name="SmartAPI login", status="PASS"), warn])
    monkeypatch.setattr(script, "send_failure_alert", lambda results: pytest.fail("no alert for a warning"))
    assert script.main(["--alert"]) == 0
    assert "ALL CHECKS PASSED (1 warning(s): RELIANCE 5-min candles)" in capsys.readouterr().out


# ---------------------------------------------------------------- start_trading_day.ps1 (the 12:47 gap)

def test_start_script_retries_setup_checks_and_knows_the_new_exit_codes() -> None:
    raw = (SCRIPTS / "start_trading_day.ps1").read_bytes()
    assert raw.isascii()
    code = raw.decode()
    assert "'scripts\\run_paper_trader.py' '--is-running'" in code  # never two traders
    assert "$MaxSetupAttempts = 15" in code and "$SetupRetryWaitSeconds = 120" in code
    assert "Wait-OrStop $SetupRetryWaitSeconds" in code  # a failed check is retried (unless stopped)
    assert "$AlreadyRunningExitCode = 3" in code and "$StallExitCode = 4" in code
    loop = code[code.index("3. paper trader"):]
    assert "$code -eq $AlreadyRunningExitCode" in loop and "break" in loop
    assert "Restart $restarts of $MaxRestartsPerDay" in loop  # exit code 4 is restarted


def test_trader_stall_exit_code_matches_the_start_script() -> None:
    script = load_script("run_paper_trader")
    code = (SCRIPTS / "start_trading_day.ps1").read_text()
    assert f"$StallExitCode = {script.STALL_EXIT_CODE}" in code
    assert f"$AlreadyRunningExitCode = {ALREADY_RUNNING_EXIT_CODE}" in code
