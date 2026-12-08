"""Warm-up history, gap filling, LTP refresh, the daily report, and executor events."""

from datetime import date
from unittest.mock import MagicMock

import pytest

from autotrade.config import Settings
from autotrade.data.candle_aggregator import AggregatedCandle
from autotrade.data.warmup import warmup_frame
from autotrade.db.models import Candle, Signal
from autotrade.db.repositories import Repositories
from autotrade.engine.catch_up import GapFiller, refresh_open_prices, warm_up
from autotrade.engine.reporter import EventReporter, plural, rupees
from autotrade.engine.trading_engine import TradingEngine
from autotrade.execution.paper_executor import PaperExecutor
from autotrade.reports.daily_report import build_daily_report, format_daily_report
from autotrade.timeutils import IST
from tests.live_fakes import DAY, INSTRUMENTS, FakeFetcher, ScriptedStrategy, ist

FLAT = lambda symbol, t: 100.0  # noqa: E731


@pytest.fixture
def repos(db) -> Repositories:
    return Repositories.from_db(db)


def make_engine(repos):
    settings = Settings(_env_file=None, paper_slippage_pct=0.0)
    lines: list[str] = []
    reporter = EventReporter(repos.audit_log, print_fn=lines.append)
    engine = TradingEngine(settings, repos, ScriptedStrategy({}), PaperExecutor(settings, repos), reporter)
    return engine, reporter, lines


# ---------- warm-up ----------

def test_warmup_keeps_three_previous_trading_days_plus_closed_candles_today() -> None:
    frame = warmup_frame(FakeFetcher(FLAT), INSTRUMENTS["SBIN"], ist(10, 2))  # Wed 10:02
    days = sorted(set(frame["timestamp"].dt.tz_convert(IST).dt.date))
    assert days == [date(2026, 12, 4), date(2026, 12, 7), date(2026, 12, 8), DAY]  # skips the weekend
    today = frame[frame["timestamp"].dt.tz_convert(IST).dt.date == DAY]
    assert len(today) == 9  # 09:15 .. 09:55 (the 10:00 candle has not closed yet)


def test_warm_up_loads_engine_and_mongodb_and_reports_failures(repos) -> None:
    engine, reporter, lines = make_engine(repos)
    fetcher = FakeFetcher(FLAT, fail_for={"TCS"})
    result = warm_up(engine, fetcher, list(INSTRUMENTS.values()), ist(9, 0), reporter)
    assert result.loaded == {"SBIN": 225, "INFY": 225} and "TCS" in result.failed
    assert len(engine.history("SBIN")) == 225 and repos.candles.count({"symbol": "INFY"}) == 225
    assert any("warm-up failed for TCS" in line for line in lines)


# ---------- gap filling ----------

def agg(symbol: str, start, partial: bool) -> AggregatedCandle:
    return AggregatedCandle(candle=Candle(symbol=symbol, timestamp=start, open=1, high=1, low=1,
                                          close=1, volume=7), partial=partial)


def test_gap_filler_replaces_partial_and_fills_missing_candles(repos) -> None:
    engine, reporter, _ = make_engine(repos)
    engine.add_history([Candle(symbol="SBIN", timestamp=ist(10, 0), open=1, high=1, low=1, close=1, volume=1)])
    filler = GapFiller(FakeFetcher(FLAT), INSTRUMENTS, reporter)
    candles, still_partial = filler.fill(engine, [agg("SBIN", ist(10, 20), partial=True)])
    assert still_partial == set()
    assert candles[0].open == 100.0 and candles[0].volume == 15000  # the history-API candle
    times = list(engine.history("SBIN")["timestamp"].dt.tz_convert(IST).dt.strftime("%H:%M"))
    assert times == ["10:00", "10:05", "10:10", "10:15"]  # the missing 10:05-10:15 were filled


def test_gap_filler_keeps_partial_flag_when_api_fails(repos) -> None:
    engine, reporter, _ = make_engine(repos)
    filler = GapFiller(FakeFetcher(FLAT, fail_for={"SBIN"}), INSTRUMENTS, reporter)
    candles, still_partial = filler.fill(engine, [agg("SBIN", ist(10, 20), partial=True)])
    assert still_partial == {"SBIN"} and candles[0].volume == 7


def test_gap_filler_does_nothing_when_history_is_complete(repos) -> None:
    engine, reporter, _ = make_engine(repos)
    engine.add_history([Candle(symbol="SBIN", timestamp=ist(10, 15), open=1, high=1, low=1, close=1, volume=1)])
    fetcher = FakeFetcher(FLAT)
    candles, partial = GapFiller(fetcher, INSTRUMENTS, reporter).fill(engine, [agg("SBIN", ist(10, 20), False)])
    assert fetcher.calls == [] and partial == set() and candles[0].volume == 7
    # First candle of the day after yesterday's history is not a gap either.
    engine.add_history([Candle(symbol="INFY", timestamp=ist(15, 25, day=date(2026, 12, 8)), open=1,
                               high=1, low=1, close=1, volume=1)])
    GapFiller(fetcher, INSTRUMENTS, reporter).fill(engine, [agg("INFY", ist(9, 15), False)])
    assert fetcher.calls == []


def test_refresh_open_prices_uses_ltp(repos) -> None:
    engine, _, _ = make_engine(repos)
    engine.executor.submit_signal(Signal(symbol="SBIN", timestamp=ist(10, 0), strategy="t", side="LONG",
                                         price=100, reason="t"))
    engine.executor.on_tick("SBIN", 100.0, ist(10, 5))
    gateway = MagicMock()
    gateway.ltp_data.return_value = {"status": True, "data": {"ltp": 104.25}}
    assert refresh_open_prices(engine, gateway, INSTRUMENTS) == 1
    gateway.ltp_data.assert_called_once_with("NSE", "SBIN-EQ", "3045")
    assert engine.executor.open_positions["SBIN"].last_price == 104.25


# ---------- executor events ----------

def test_executor_listener_reports_entry_skip_and_exit(repos) -> None:
    events = []
    ex = PaperExecutor(Settings(_env_file=None, paper_slippage_pct=0.0), repos,
                       listener=lambda kind, data: events.append(kind))
    ex.submit_signal(Signal(symbol="SBIN", timestamp=ist(9, 15), strategy="t", side="LONG", price=1, reason="t"))
    ex.on_tick("SBIN", 100.0, ist(9, 20))  # before 09:30: refused
    ex.submit_signal(Signal(symbol="SBIN", timestamp=ist(10, 0), strategy="t", side="LONG", price=1, reason="t"))
    ex.on_tick("SBIN", 100.0, ist(10, 5))
    ex.on_tick("SBIN", 99.0, ist(10, 6))  # stop-loss
    assert events == ["skipped", "entry", "exit"]


# ---------- daily report ----------

def test_daily_report_lists_trades_and_net_after_charges(repos) -> None:
    ex = PaperExecutor(Settings(_env_file=None, paper_slippage_pct=0.0), repos)
    for symbol, exit_price in (("SBIN", 101.2), ("INFY", 99.4)):
        ex.submit_signal(Signal(symbol=symbol, timestamp=ist(10, 0), strategy="t", side="LONG",
                                price=1, reason="t"))
        ex.on_tick(symbol, 100.0, ist(10, 5))
        ex.on_tick(symbol, exit_price, ist(11, 0))
    report = build_daily_report(repos, DAY)
    assert len(report.trades) == 2 and report.entries == 2 and report.wins == 1
    assert report.net_pnl == pytest.approx(sum(t.net_pnl for t in report.trades))
    assert report.net_pnl == pytest.approx(report.gross_pnl - report.charges, abs=0.01)
    text = format_daily_report(report)
    assert "SBIN" in text and "TARGET" in text and "STOP_LOSS" in text
    assert "10:05" in text and "11:00" in text  # IST times
    assert f"NET P&L       : Rs {report.net_pnl:+,.2f}" in text
    assert build_daily_report(repos, date(2026, 12, 10)).trades == []


def test_daily_report_empty_day_and_open_positions(repos) -> None:
    ex = PaperExecutor(Settings(_env_file=None, paper_slippage_pct=0.0), repos)
    ex.submit_signal(Signal(symbol="SBIN", timestamp=ist(10, 0), strategy="t", side="LONG", price=1, reason="t"))
    ex.on_tick("SBIN", 100.0, ist(10, 5))
    text = format_daily_report(build_daily_report(repos, DAY))
    assert "No paper trades were closed" in text and "STILL OPEN    : SBIN" in text


def test_money_and_plural_helpers() -> None:
    assert rupees(1234.5) == "Rs 1,234.50" and rupees(-12, signed=True) == "Rs -12.00"
    assert rupees(0, signed=True) == "Rs +0.00"
    assert plural(1, "signal") == "1 signal" and plural(0, "signal") == "0 signals"
    assert plural(2, "entry", "entries") == "2 entries"
