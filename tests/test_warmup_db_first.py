"""Bug fix #4: warm-up reads MongoDB first and downloads only missing candles;
failed symbols are retried in the background; history requests respect
per-second AND per-minute limits."""

from datetime import date, datetime, timedelta

import pandas as pd
import pytest

from autotrade.broker.rate_limiter import MultiWindowRateLimiter
from autotrade.data.candles import CandleFetcher, history_rate_limiter
from autotrade.data.warmup import expected_days, load_warmup, missing_from
from autotrade.db.repositories import Repositories
from autotrade.engine.catch_up import HOLIDAYS_KEY, warm_up
from autotrade.engine.reporter import EventReporter
from autotrade.engine.trading_engine import TradingEngine
from autotrade.engine.warmup_retry import WarmupRetrier
from autotrade.execution.paper_executor import PaperExecutor
from tests.db_fakes import ManualClock
from tests.live_fakes import DAY, INSTRUMENTS, FakeFetcher, ScriptedStrategy, ist

SBIN = INSTRUMENTS["SBIN"]


def flat(symbol: str, t: datetime) -> float:
    return 100.0


class HolidayFetcher(FakeFetcher):
    """Like FakeFetcher, but the market was closed on `holiday`."""

    def __init__(self, holiday: date) -> None:
        super().__init__(flat)
        self.holiday = holiday

    def fetch(self, instrument, start, end, interval="FIVE_MINUTE"):
        frame = super().fetch(instrument, start, end, interval)
        if frame.empty:
            return frame
        dates = frame["timestamp"].dt.tz_convert("Asia/Kolkata").dt.date
        return frame[dates != self.holiday].reset_index(drop=True)


def make_engine(db, settings, lines=None) -> TradingEngine:
    repos = Repositories.from_db(db)
    reporter = EventReporter(None, print_fn=(lines.append if lines is not None else lambda _l: None))
    return TradingEngine(settings, repos, ScriptedStrategy({}), PaperExecutor(settings, repos), reporter)


# ---------------------------------------------------------------- pure logic

def test_expected_days_skip_weekends_and_known_holidays() -> None:
    assert expected_days(DAY, 3) == [date(2026, 12, 4), date(2026, 12, 7), date(2026, 12, 8)]
    assert expected_days(DAY, 3, {date(2026, 12, 7)}) == [date(2026, 12, 3), date(2026, 12, 4),
                                                          date(2026, 12, 8)]


def test_missing_from_empty_database_is_the_oldest_needed_day() -> None:
    assert missing_from(pd.DataFrame(), ist(11, 0)) == ist(9, 15, day=date(2026, 12, 4))


def test_missing_from_complete_database_is_none() -> None:
    stored = FakeFetcher(flat).fetch(SBIN, ist(9, 0, day=date(2026, 12, 4)), ist(10, 55))
    assert missing_from(stored, ist(11, 0)) is None


def test_missing_from_finds_todays_gap() -> None:
    stored = FakeFetcher(flat).fetch(SBIN, ist(9, 0, day=date(2026, 12, 4)), ist(10, 30))
    assert missing_from(stored, ist(11, 0)) == ist(10, 35)


def test_missing_from_detects_an_incomplete_earlier_day() -> None:
    full = FakeFetcher(flat).fetch(SBIN, ist(9, 0, day=date(2026, 12, 4)), ist(10, 55))
    stamps = full["timestamp"].dt.tz_convert("Asia/Kolkata")
    holed = full[~((stamps.dt.date == date(2026, 12, 7)) & (stamps.dt.hour >= 14))]
    assert missing_from(holed, ist(11, 0)) == ist(9, 15, day=date(2026, 12, 7))


def test_load_warmup_downloads_only_the_missing_part() -> None:
    fetcher = FakeFetcher(flat)
    stored = fetcher.fetch(SBIN, ist(9, 0, day=date(2026, 12, 4)), ist(10, 30))
    fetcher.calls.clear()
    load = load_warmup(stored, fetcher, SBIN, ist(11, 0))
    assert fetcher.calls == [("SBIN", ist(10, 35), ist(11, 0))]
    assert len(load.downloaded) == 5  # 10:35 ... 10:55
    assert load.frame["timestamp"].is_monotonic_increasing
    assert len(load.frame) == 3 * 75 + 21  # three full days + today 09:15-10:55


# ---------------------------------------------------------------- warm_up() with MongoDB

def test_second_start_uses_mongodb_and_makes_no_requests(db, settings) -> None:
    instruments = list(INSTRUMENTS.values())
    first = FakeFetcher(flat)
    result = warm_up(make_engine(db, settings), first, instruments, ist(11, 0), EventReporter(None, print))
    assert result.requests == 3 and result.from_db == 0
    assert len(first.calls) == 3

    lines: list[str] = []
    second = FakeFetcher(flat)
    engine = make_engine(db, settings, lines)
    again = warm_up(engine, second, instruments, ist(11, 2), engine.reporter)
    assert second.calls == []  # everything came from MongoDB
    assert again.requests == 0 and again.loaded == result.loaded
    assert "0 downloaded from Angel One in 0 request(s)" in lines[-1]


def test_restart_later_fetches_only_the_new_candles(db, settings) -> None:
    instruments = list(INSTRUMENTS.values())
    warm_up(make_engine(db, settings), FakeFetcher(flat), instruments, ist(11, 0), EventReporter(None, print))
    later = FakeFetcher(flat)
    warm_up(make_engine(db, settings), later, instruments, ist(12, 1), EventReporter(None, print))
    assert sorted(later.calls) == sorted((s, ist(11, 0), ist(12, 1)) for s in INSTRUMENTS)


def test_holidays_are_detected_and_remembered(db, settings) -> None:
    holiday = date(2026, 12, 7)  # pretend Monday was a market holiday
    instruments = list(INSTRUMENTS.values())
    engine = make_engine(db, settings)
    result = warm_up(engine, HolidayFetcher(holiday), instruments, ist(11, 0), engine.reporter)
    assert result.holidays == ["2026-12-07"]
    assert engine.repos.system_state.get(HOLIDAYS_KEY) == ["2026-12-07"]

    fetcher = HolidayFetcher(holiday)
    warm_up(make_engine(db, settings), fetcher, instruments, ist(11, 2), engine.reporter)
    assert all(start.date() != holiday for _s, start, _e in fetcher.calls)
    assert len(fetcher.calls) <= 1  # at most the first symbol, for the day before the holiday


def test_failed_symbols_are_reported_for_background_retry(db, settings) -> None:
    lines: list[str] = []
    engine = make_engine(db, settings, lines)
    result = warm_up(engine, FakeFetcher(flat, fail_for={"TCS"}), list(INSTRUMENTS.values()),
                     ist(11, 0), engine.reporter)
    assert list(result.failed) == ["TCS"]
    assert any("warm-up failed for TCS" in line and "retrying in the background" in line
               for line in lines)


# ---------------------------------------------------------------- background retry

class FlakyLoad:
    def __init__(self, failures: int) -> None:
        self.failures = failures
        self.calls = 0

    def __call__(self, instrument, at):
        self.calls += 1
        if self.calls <= self.failures:
            raise RuntimeError("Access denied because of exceeding access rate")
        return FakeFetcher(flat).fetch(instrument, at - timedelta(days=5), at)


def test_retrier_backs_off_then_succeeds() -> None:
    clock = ManualClock(ist(9, 20))
    load = FlakyLoad(failures=2)
    retrier = WarmupRetrier([SBIN], load, clock=clock, waits=(30, 300))
    assert retrier.run_once() == 0 and load.calls == 0  # first try only after 30 s
    clock.advance(seconds=30)
    assert retrier.run_once() == 0 and load.calls == 1
    clock.advance(seconds=59)
    assert retrier.run_once() == 0 and load.calls == 1  # waits 60 s after the 1st failure
    clock.advance(seconds=1)
    retrier.run_once()
    clock.advance(seconds=120)
    assert retrier.run_once() == 1 and load.calls == 3
    assert retrier.pending == [] and retrier.ready.qsize() == 1


def test_retrier_gives_up_at_market_close() -> None:
    clock = ManualClock(ist(15, 29))
    retrier = WarmupRetrier([SBIN], FlakyLoad(failures=99), clock=clock, stop_at=ist(15, 30))
    clock.advance(minutes=2)
    retrier.run_once()
    assert retrier.pending == []


def test_apply_ready_merges_without_losing_live_candles(db, settings) -> None:
    lines: list[str] = []
    engine = make_engine(db, settings, lines)
    live = FakeFetcher(lambda s, t: 123.0).fetch(SBIN, ist(10, 0), ist(10, 10))  # 3 live candles
    engine.load_history("SBIN", live)
    clock = ManualClock(ist(10, 15))
    retrier = WarmupRetrier([SBIN], FlakyLoad(failures=0), clock=clock, waits=(0, 0))
    retrier.run_once()
    assert retrier.apply_ready(engine, engine.reporter) == 1
    history = engine.history("SBIN")
    assert history["timestamp"].is_unique and history["timestamp"].is_monotonic_increasing
    assert len(history) > 3 * 75
    assert engine.repos.candles.count() > 0
    assert any("Warm-up recovered for SBIN" in line for line in lines)


def test_retrier_thread_starts_and_stops() -> None:
    clock = ManualClock(ist(10, 0))
    retrier = WarmupRetrier([SBIN], FlakyLoad(failures=0), clock=clock, waits=(0, 0))
    retrier.start()
    for _ in range(50):
        if retrier.ready.qsize():
            break
        import time
        time.sleep(0.05)
    retrier.stop()
    assert retrier.ready.qsize() == 1


# ---------------------------------------------------------------- rate limits

class FakeTime:
    def __init__(self) -> None:
        self.t = 0.0

    def clock(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += seconds


def test_multi_window_limiter_respects_second_and_minute() -> None:
    ft = FakeTime()
    limiter = MultiWindowRateLimiter([(2, 1.0), (90, 60.0)], clock=ft.clock, sleep=ft.sleep)
    times = []
    for _ in range(200):
        limiter.acquire()
        times.append(ft.t)
    for i, t in enumerate(times):
        assert sum(1 for u in times[i:] if u - t < 1.0) <= 2
        assert sum(1 for u in times[i:] if u - t < 60.0) <= 90
    assert times[-1] >= 120  # 200 calls at <= 90/minute need more than 2 minutes


def test_multi_window_limiter_rejects_bad_limits() -> None:
    with pytest.raises(ValueError):
        MultiWindowRateLimiter([(0, 1.0)])


def test_default_fetcher_uses_conservative_two_window_limit() -> None:
    limiter = history_rate_limiter()
    assert limiter.limits == [(2, 1.0), (90, 60.0)]
    assert isinstance(CandleFetcher(gateway=object())._limiter, MultiWindowRateLimiter)
