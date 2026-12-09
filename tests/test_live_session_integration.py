"""INTEGRATION TEST: a full simulated trading day through the real pipeline.

fake websocket ticks -> parse_quote -> CandleAggregator -> GapFiller -> TradingEngine
-> RiskManager -> PaperExecutor -> MongoDB (mongomock) -> daily report

The script of the day (no slippage, Rs 1,00,000 capital, 3 slots):
  09:10  trader starts before the open; pre-open ticks are ignored
  09:20  SBIN signal -> entry refused: before the 09:30 entry window
  10:00  SBIN signal -> PAPER BUY 333 @ 100.00 at 10:05 -> TARGET 101.20 at 10:25
  11:30  INFY signal -> PAPER BUY 166 @ 200.00 at 11:35
  12:02:30  *** the program crashes and is restarted ***
            INFY is reloaded; trade count 2 and SBIN's booked P&L are reloaded;
            the partial 12:00 candle is replaced from the (fake) history API
  12:50  INFY -> STOP_LOSS 198.80
  14:00  TCS signal -> PAPER BUY 110 @ 300.50 at 14:05
  15:15  TCS squared off @ 300.50
  15:30  session stops
"""

from datetime import datetime, timedelta

import pytest

from autotrade.config import Settings
from autotrade.data.candle_aggregator import CandleAggregator
from autotrade.db.repositories import Repositories
from autotrade.engine.catch_up import GapFiller, warm_up
from autotrade.engine.live_session import HEARTBEAT_KEY, LiveSession
from autotrade.engine.reporter import EventReporter
from autotrade.engine.trading_engine import TradingEngine
from autotrade.execution.costs import ChargeRates, round_trip_charges
from autotrade.execution.paper_executor import PaperExecutor
from autotrade.reports.daily_report import build_daily_report, format_daily_report
from autotrade.timeutils import IST
from tests.live_fakes import DAY, INSTRUMENTS, TOKENS, FakeFeed, FakeFetcher, ScriptedStrategy, ist, quote

SCRIPT = {
    ("SBIN", ist(9, 20)): "LONG",
    ("SBIN", ist(10, 0)): "LONG",
    ("INFY", ist(11, 30)): "LONG",
    ("TCS", ist(14, 0)): "LONG",
}


def ramp(t: datetime, t0: datetime, t1: datetime, p0: float, p1: float) -> float:
    if t <= t0:
        return p0
    if t >= t1:
        return p1
    return round(p0 + (p1 - p0) * (t - t0) / (t1 - t0), 2)


def price(symbol: str, t: datetime) -> float:
    if t.astimezone(IST).date() != DAY:
        return {"SBIN": 100.0, "INFY": 200.0, "TCS": 300.0}[symbol]  # earlier days: flat
    if symbol == "SBIN":
        return ramp(t, ist(10, 5), ist(10, 35), 100.0, 102.0)
    if symbol == "INFY":
        return ramp(t, ist(12, 30), ist(13, 0), 200.0, 198.0)
    return 300.0 if t < ist(14, 0) else 300.5


def cumulative_volume(t: datetime) -> int:
    if t < ist(9, 15):
        return 10_000  # pre-open auction volume
    return 10_000 + 500 * (int((t - ist(9, 15)).total_seconds()) // 10 + 1)


class Trader:
    """Everything the run_paper_trader script builds, with fakes for broker and clock."""

    def __init__(self, repos: Repositories, settings: Settings, now: datetime) -> None:
        self.lines: list[str] = []
        self.reporter = EventReporter(repos.audit_log, print_fn=self.lines.append)
        self.executor = PaperExecutor(settings, repos)
        self.engine = TradingEngine(settings, repos, ScriptedStrategy(SCRIPT), self.executor, self.reporter)
        self.recovery = self.engine.start(now)
        self.fetcher = FakeFetcher(price)
        self.warmup = warm_up(self.engine, self.fetcher, list(INSTRUMENTS.values()), now, self.reporter)
        self.feed = FakeFeed()
        self.session = LiveSession(
            self.engine, CandleAggregator(started_at=now), self.feed, TOKENS, self.reporter,
            gap_filler=GapFiller(self.fetcher, INSTRUMENTS, self.reporter))
        self.session.start_feed(now)

    def run(self, start: datetime, end: datetime) -> None:
        """Ticks every 10 seconds for every symbol; the loop steps every second."""
        t = start
        while t < end:
            if int((t - ist(9, 0)).total_seconds()) % 10 == 0:
                messages = [quote(tok, price(sym, t), cumulative_volume(t), t) for tok, sym in TOKENS.items()]
                self.session.handle_messages(messages, t)
            self.session.step(t)
            t += timedelta(seconds=1)


@pytest.fixture
def repos(db) -> Repositories:
    return Repositories.from_db(db)


@pytest.fixture
def settings() -> Settings:
    return Settings(_env_file=None, paper_slippage_pct=0.0)


def test_full_day_with_mid_day_restart_and_square_off(repos, settings, monkeypatch) -> None:
    # Audit events (e.g. "signal skipped") are stamped with the real clock. Pin it to the
    # simulated DAY, otherwise the report's skipped count only matches when run on DAY.
    monkeypatch.setattr("autotrade.db.models.utc_now", lambda: ist(12, 0))
    rates = ChargeRates.from_settings(settings)

    # ---------------- morning session: start 09:10, crash at 12:02:30 ----------------
    first = Trader(repos, settings, ist(9, 10))
    assert first.recovery.restored == [] and len(first.warmup.loaded) == 3
    assert first.warmup.loaded["SBIN"] == 3 * 75  # 3 previous trading days, nothing today yet
    first.run(ist(9, 10), ist(12, 2, 30))

    morning = "\n".join(first.lines)
    assert "09:20 — 3 candles, 0 signals" in morning
    assert "SKIPPED  LONG SBIN — outside entry window 09:30-14:45 IST (now 09:25 IST)" in morning
    assert "ENTRY    PAPER LONG SBIN x333 @ 100.00" in morning
    assert "EXIT     PAPER SBIN TARGET @ 101.20" in morning
    assert "ENTRY    PAPER LONG INFY x166 @ 200.00" in morning
    assert list(first.executor.open_positions) == ["INFY"]
    # Volume: 09:15 candle includes the pre-open volume; later candles are 30 ticks x 500.
    first_candle = repos.candles.find_range("SBIN", ist(9, 15), ist(9, 20))
    assert [c.volume for c in first_candle] == [25_000, 15_000]
    sbin_net = repos.paper_trades.collection.find_one({"symbol": "SBIN"})["net_pnl"]
    expected_sbin = round(333 * 1.2 - round_trip_charges(333, 100.0, 101.2, rates).total, 2)
    assert sbin_net == pytest.approx(expected_sbin, abs=0.01)

    # ---------------- restart at 12:02:30: brand-new objects, same database ----------------
    second = Trader(repos, settings, ist(12, 2, 30))
    assert second.recovery.restored == ["INFY"]
    assert second.recovery.trades_today == 2
    assert second.recovery.realised_pnl_today == pytest.approx(sbin_net, abs=0.01)
    assert second.warmup.loaded["SBIN"] == 3 * 75 + 33  # plus today's 09:15..11:55 candles
    assert "Restart: reloaded 1 open paper position from MongoDB: INFY" in second.lines[0]
    second.run(ist(12, 2, 30), ist(15, 30))

    afternoon = "\n".join(second.lines)
    assert "Catching up 3 partial/missing candle(s)" in afternoon
    assert "EXIT     PAPER INFY STOP_LOSS @ 198.80" in afternoon
    assert "ENTRY    PAPER LONG TCS x110 @ 300.50" in afternoon
    assert "EXIT     PAPER TCS SQUARE_OFF @ 300.50" in afternoon
    assert "Square-off 15:15 IST: all paper positions closed" in afternoon
    assert "(3 closed trades, 3 entries)" in afternoon

    # The partial 12:00 candle was replaced by the history-API candle (volume 15,000).
    noon = repos.candles.find_range("SBIN", ist(12, 0), ist(12, 0))[0]
    assert noon.volume == 15_000 and noon.open == 100.0 + 2.0
    # The 12:05 candle is built from live ticks again, with the right volume.
    assert repos.candles.find_range("SBIN", ist(12, 5), ist(12, 5))[0].volume == 15_000

    # ---------------- end of day: everything closed and consistent ----------------
    trades = {t["symbol"]: t for t in repos.paper_trades.collection.find({})}
    assert {s: (t["exit_reason"], t["exit_price"]) for s, t in trades.items()} == {
        "SBIN": ("TARGET", 101.2), "INFY": ("STOP_LOSS", 198.8), "TCS": ("SQUARE_OFF", 300.5)}
    assert trades["TCS"]["exit_time"] == ist(15, 15)
    assert repos.paper_orders.count({"purpose": "ENTRY"}) == 3  # no duplicate INFY entry
    assert repos.positions.find_open() == []
    assert second.executor.open_positions == {} and second.executor.pending_entries == {}

    report = build_daily_report(repos, DAY)
    total = round(sum(t["net_pnl"] for t in trades.values()), 2)
    assert report.net_pnl == pytest.approx(total, abs=0.01) and report.entries == 3
    assert report.skipped_signals == 1
    assert repos.daily_summary.get(DAY.isoformat()).net_pnl == pytest.approx(total, abs=0.01)
    text = format_daily_report(report)
    assert "SBIN" in text and "SQUARE_OFF" in text and f"{total:+,.2f}" in text

    beat = repos.system_state.get(HEARTBEAT_KEY)
    assert beat["mode"] == "paper" and beat["open_positions"] == [] and beat["trades_today"] == 3
    assert beat["at"] >= ist(15, 29) and beat["feed_connected"] is True
    batches = repos.audit_log.count({"event": "engine.candle_batch"})
    # One line per 5-minute batch, 09:20 .. 15:25 (the 12:00 batch came after the restart;
    # the 15:25-15:30 candle would only close after the 15:30 stop).
    assert batches == 74


def test_restart_after_square_off_does_not_reopen_anything(repos, settings) -> None:
    first = Trader(repos, settings, ist(9, 10))
    first.run(ist(9, 10), ist(15, 20))
    trades_before = repos.paper_trades.count()

    late = Trader(repos, settings, ist(15, 22))
    assert late.recovery.restored == [] and late.executor.open_positions == {}
    late.run(ist(15, 22), ist(15, 30))
    assert repos.paper_trades.count() == trades_before
    assert repos.paper_orders.count({"purpose": "ENTRY"}) == 3
