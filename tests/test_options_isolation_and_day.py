"""The options track can never hurt the equity track, and a full simulated day.

Full day (Wed 9 Dec 2026), ONE fake websocket carrying both tracks' prices:
  equity : SBIN LONG at 10:00 -> filled 10:05 -> TARGET (as before)
  options: futures LONG at 10:00 -> BUY ATM 24000 CE at the ask -> TARGET
           futures SHORT at 11:00 -> BUY ATM 24000 PE at the ask -> STOP_LOSS
Each track keeps its own records (track field), counts and report.
"""

from datetime import datetime, timedelta

import pytest

from autotrade.config import Settings
from autotrade.data.candle_aggregator import CandleAggregator
from autotrade.db.models import EQUITY_TRACK, OPTIONS_TRACK
from autotrade.db.repositories import Repositories
from autotrade.engine.live_session import LiveSession
from autotrade.engine.reporter import EventReporter
from autotrade.engine.state_recovery import recover_state
from autotrade.engine.trading_engine import TradingEngine
from autotrade.execution.paper_executor import PaperExecutor
from autotrade.options.contracts import build_universe
from autotrade.options.isolation import IsolatedTrack
from autotrade.options.track import OptionsTrack
from autotrade.reports.daily_report import build_daily_report, format_all_tracks
from tests.conftest import FAKE_SECRETS
from tests.live_fakes import DAY, TOKENS, FakeFeed, ScriptedStrategy, ist, quote
from tests.options_fakes import (FUT_DEC, GroupFeed, ScriptedOptions, fut_msg, index_msg, opt_msg,
                                 options_settings, scrip_rows)


def ramp(t: datetime, t0: datetime, t1: datetime, p0: float, p1: float) -> float:
    if t <= t0:
        return p0
    if t >= t1:
        return p1
    return round(p0 + (p1 - p0) * (t - t0) / (t1 - t0), 2)


def equity_price(symbol: str, t: datetime) -> float:
    if symbol == "SBIN":
        return ramp(t, ist(10, 5), ist(10, 35), 100.0, 102.0)
    return {"INFY": 200.0, "TCS": 300.0}[symbol]


def ce_price(t: datetime) -> float:
    return ramp(t, ist(10, 5), ist(10, 35), 100.0, 112.0)


def pe_price(t: datetime) -> float:
    return ramp(t, ist(11, 5), ist(11, 35), 100.0, 90.0)


class TwoTracks:
    def __init__(self, repos: Repositories, settings: Settings, options_script=None,
                 options_track=None) -> None:
        self.lines: list[str] = []
        self.reporter = EventReporter(repos.audit_log, print_fn=self.lines.append)
        self.executor = PaperExecutor(settings, repos)
        self.engine = TradingEngine(settings, repos, ScriptedStrategy({("SBIN", ist(10, 0)): "LONG"}),
                                    self.executor, self.reporter)
        self.engine.start(ist(9, 10))
        self.universe = build_universe(scrip_rows(), DAY)
        if options_track is None:
            options_reporter = EventReporter(repos.audit_log, print_fn=self.lines.append,
                                             event_prefix="options")
            options_track = OptionsTrack(settings, repos, self.universe, options_reporter,
                                         feed=GroupFeed(), started_at=ist(9, 10))
            options_track.strategy = ScriptedOptions(options_script or {})
            options_track.start(ist(9, 10))
            options_track.subscribe()
        self.options = options_track
        self.isolated = IsolatedTrack(options_track, self.reporter)
        self.session = LiveSession(self.engine, CandleAggregator(started_at=ist(9, 10)), FakeFeed(),
                                   TOKENS, self.reporter, side_tracks=[self.isolated])
        self.session.start_feed(ist(9, 10))
        self.ce = self.universe.contract(24000, "CE")
        self.pe = self.universe.contract(24000, "PE")

    def messages(self, t: datetime) -> list[dict]:
        volume = 10_000 + 500 * max(0, int((t - ist(9, 15)).total_seconds()) // 10)
        msgs = [quote(token, equity_price(sym, t), volume, t) for token, sym in TOKENS.items()]
        msgs += [fut_msg(24010.0, t, 5_000_000 + volume), index_msg(24010.0, t)]
        for contract, price in ((self.ce, ce_price(t)), (self.pe, pe_price(t))):
            msgs.append(opt_msg(contract.token, price, t, round(price - 0.1, 2), round(price + 0.1, 2)))
        return msgs

    def run(self, start: datetime, end: datetime, every: int = 10) -> None:
        t = start
        while t <= end:
            self.session.handle_messages(self.messages(t), t)
            self.session.step(t)
            t += timedelta(seconds=every)


@pytest.fixture
def repos(db) -> Repositories:
    return Repositories.from_db(db)


@pytest.fixture
def settings() -> Settings:
    return options_settings(paper_slippage_pct=0)


# ---------------------------------------------------------------- full day

def test_full_simulated_day_both_tracks(repos, settings) -> None:
    day = TwoTracks(repos, settings, {ist(10, 0): ("LONG", {"cross": True}),
                                     ist(11, 0): ("SHORT", {"short_cross": True})})
    day.run(ist(9, 14), ist(15, 31))
    text = "\n".join(day.lines)

    # Equity: exactly as before.
    equity = repos.paper_trades.find_between(ist(0, 0), ist(23, 59))
    assert [(t.symbol, t.exit_reason, t.track) for t in equity] == [("SBIN", "TARGET", EQUITY_TRACK)]
    assert day.executor.trades_today == 1

    # Options: CALL to target, PUT to stop-loss, 1 lot each, bought at the ask, sold at the bid.
    options = repos.paper_trades.find_between(ist(0, 0), ist(23, 59), track=OPTIONS_TRACK)
    assert [(t.symbol[-7:], t.exit_reason, t.quantity) for t in options] == \
        [("24000CE", "TARGET", 75), ("24000PE", "STOP_LOSS", 75)]
    ce, pe = options
    # Bought at the ask of the first option tick after the 10:05 candle close.
    assert ce.entry_time == ist(10, 5, 10)
    assert ce.entry_price == round(ce_price(ist(10, 5, 10)) + 0.1, 2)
    assert ist(10, 20) < ce.exit_time < ist(10, 35)
    assert pe.entry_time == ist(11, 5, 10)
    assert day.options.executor.trades_today == 2 and day.options.executor.position is None
    for order in repos.paper_orders.collection.find({"track": OPTIONS_TRACK}):
        assert order["slippage"] is not None and order["quantity"] == 75

    # Console shows both tracks; options diagnostics line per futures candle.
    assert "OPTIONS 10:05 — NIFTY29DEC26FUT close 24010.00, signal LONG" in text
    assert "EXIT     PAPER SELL" in text and "EXIT     PAPER SBIN TARGET" in text
    assert day.isolated.errors_total == 0

    # Reports: separate totals.
    eq_report = build_daily_report(repos, DAY)
    op_report = build_daily_report(repos, DAY, OPTIONS_TRACK)
    assert len(eq_report.trades) == 1 and eq_report.entries == 1
    assert len(op_report.trades) == 2 and op_report.entries == 2
    assert op_report.net_pnl == round(ce.net_pnl + pe.net_pnl, 2)
    both = format_all_tracks(repos, DAY)
    assert "NIFTY OPTIONS (Track C)" in both and both.count("NET P&L") == 2

    beat = day.session.write_heartbeat(ist(15, 31))
    assert beat["track_options_c"]["enabled"] is True and beat["track_options_c"]["entries_today"] == 2


# ---------------------------------------------------------------- isolation

class Exploding:
    name = OPTIONS_TRACK

    def __init__(self) -> None:
        self.calls = 0

    def on_messages(self, messages, now) -> None:
        self.calls += 1
        raise RuntimeError("options bug!")

    def step(self, now) -> None:
        raise ValueError("another options bug")

    def status(self) -> dict:
        return {}


def test_exceptions_in_options_never_affect_equity(repos, settings) -> None:
    broken = Exploding()
    day = TwoTracks(repos, settings, options_track=broken)
    day.run(ist(9, 14), ist(10, 40))  # must not raise
    equity = repos.paper_trades.find_between(ist(0, 0), ist(23, 59))
    assert [(t.symbol, t.exit_reason) for t in equity] == [("SBIN", "TARGET")]
    text = "\n".join(day.lines)
    assert "OPTIONS track error (RuntimeError: options bug!); equity track continues normally." in text
    assert "OPTIONS track switched OFF for today: 20 errors in a row" in text
    assert day.isolated.disabled_reason is not None
    calls = broken.calls
    day.run(ist(10, 41), ist(10, 42))
    assert broken.calls == calls  # switched off: no more calls


def test_bug_inside_real_options_strategy_does_not_affect_equity(repos, settings) -> None:
    day = TwoTracks(repos, settings)

    def boom(*_a, **_k):
        raise KeyError("bad indicator")

    day.options.strategy.evaluate_latest = boom  # type: ignore[method-assign]
    day.run(ist(9, 14), ist(10, 40))
    assert [t.exit_reason for t in repos.paper_trades.find_between(ist(0, 0), ist(23, 59))] == ["TARGET"]
    assert day.isolated.errors_total > 0


def test_order_lock_violation_switches_options_off_at_once(repos, settings) -> None:
    day = TwoTracks(repos, settings)
    ce = day.ce

    def illegal_sell(messages, now) -> None:
        day.options.executor.sell_to_close(ce.trading_symbol, 100, 100, now, "TEST", "ltp")

    day.options.on_messages = illegal_sell  # type: ignore[method-assign]
    day.run(ist(9, 14), ist(10, 40))
    assert day.isolated.disabled_reason.startswith("safety error: OptionsOrderLockError")
    assert repos.paper_orders.count({"track": OPTIONS_TRACK}) == 0
    assert [t.exit_reason for t in repos.paper_trades.find_between(ist(0, 0), ist(23, 59))] == ["TARGET"]


def test_nfo_message_with_an_equity_token_number_is_ignored_by_equity(repos, settings) -> None:
    """Tokens are only unique per exchange segment: an NFO token may equal an NSE one."""
    day = TwoTracks(repos, settings)
    sbin_token = next(t for t, s in TOKENS.items() if s == "SBIN")
    nfo = quote(sbin_token, 9999.0, 1, ist(10, 0))
    nfo["exchange_type"] = 2
    day.session.handle_messages([nfo], ist(10, 0))
    assert day.session.ticks == 0


# ---------------------------------------------------------------- MongoDB separation

def test_equity_counts_and_recovery_ignore_options_records(repos, settings) -> None:
    day = TwoTracks(repos, settings, {ist(10, 0): ("LONG", {"cross": True})})
    day.run(ist(9, 14), ist(10, 6))  # options CE now open; equity SBIN open too
    assert day.options.executor.position is not None and "SBIN" in day.executor.open_positions

    fresh = PaperExecutor(settings, repos)
    report = recover_state(fresh, repos, ist(10, 7))
    assert report.restored == ["SBIN"]  # the options position is NOT taken over by equity
    assert fresh.trades_today == 1  # options entry not counted against equity's daily limit
    assert all(p.track == EQUITY_TRACK for p in repos.positions.find_open())
    assert [p.track for p in repos.positions.find_open(track=OPTIONS_TRACK)] == [OPTIONS_TRACK]


def test_old_records_without_track_count_as_equity(repos) -> None:
    repos.paper_orders.collection.insert_one({"paper_order_id": "old", "symbol": "SBIN", "side": "BUY",
                                              "quantity": 1, "status": "FILLED", "purpose": "ENTRY",
                                              "filled_at": ist(10, 0), "mode": "paper"})
    assert repos.paper_orders.count_entries_between(ist(0, 0), ist(23, 59)) == 1
    assert repos.paper_orders.count_entries_between(ist(0, 0), ist(23, 59), track=OPTIONS_TRACK) == 0


def test_equity_settings_unchanged_by_options_track() -> None:
    plain = Settings(_env_file=None, **FAKE_SECRETS)
    with_options = options_settings()
    for field in ("paper_capital", "risk_per_trade_pct", "stop_loss_pct", "target_pct",
                  "max_open_positions", "max_trades_per_day", "allow_short", "entry_end_time"):
        assert getattr(plain, field) == getattr(with_options, field)
    assert plain.options_track_enabled is False  # off by default
    assert with_options.options_capital == 20_000


def test_futures_token_is_routed_only_to_options(repos, settings) -> None:
    day = TwoTracks(repos, settings)
    day.session.handle_messages([fut_msg(24010, ist(9, 20), 1, token=FUT_DEC)], ist(9, 20))
    assert day.session.ticks == 0  # equity saw nothing
    assert day.options.aggregator.ticks_used == 1
