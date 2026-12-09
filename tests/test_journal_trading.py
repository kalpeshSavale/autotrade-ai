"""Trade journal while trading: every signal's outcome, references between records,
MFE/MAE on fake tick paths, batch stats, and journal_report numbers."""

import importlib.util
from pathlib import Path

import pytest

from autotrade.config import Settings
from autotrade.db.models import EQUITY_TRACK, OPTIONS_TRACK, Candle, Signal
from autotrade.db.repositories import Repositories
from autotrade.engine.state_recovery import recover_state
from autotrade.execution.paper_executor import PaperExecutor
from autotrade.journal.recorder import TradeJournal
from autotrade.journal.report import build_journal_report, format_journal_report
from autotrade.journal.runs import RunRecorder
from autotrade.journal.versions import build_version
from autotrade.strategy.ema_vwap_rsi import EmaVwapRsiStrategy
from tests.live_fakes import DAY, ist
from tests.options_fakes import OptRig, opt_msg
from tests.test_live_session_integration import Trader
from tests.test_options_track import enter

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def repos(db) -> Repositories:
    return Repositories.from_db(db)


@pytest.fixture
def equity_day(repos):
    """The integration test's full day (09:10-15:30), with the journal switched on."""
    settings = Settings(_env_file=None, paper_slippage_pct=0.0)
    recorder = RunRecorder(repos, settings, code_version="test-commit")
    version = build_version(EmaVwapRsiStrategy.from_settings(settings), EQUITY_TRACK)
    journal = recorder.begin(ist(9, 10), {EQUITY_TRACK: version})
    trader = Trader(repos, settings, ist(9, 10))
    trader.engine.journal, trader.executor.run_id = journal, journal.run_id
    trader.run(ist(9, 10), ist(15, 30))
    recorder.end(ist(15, 30), "market closed (15:30 IST)", False)
    return repos, journal, version


# ---------------------------------------------------------------- outcomes and references

def test_every_signal_is_stored_with_its_outcome(equity_day) -> None:
    repos, journal, version = equity_day
    signals = {(s.symbol, s.timestamp): s for s in repos.signals.find_between(ist(0, 0), ist(23, 59))}
    assert len(signals) == 4
    early = signals[("SBIN", ist(9, 20))]
    assert early.outcome == "SKIPPED" and early.skip_code == "TIME_WINDOW"
    assert early.skip_reason == "outside entry window 09:30-14:45 IST (now 09:25 IST)"
    assert early.outcome_at == ist(9, 25) and early.entry_order_id is None
    for key in [("SBIN", ist(10, 0)), ("INFY", ist(11, 30)), ("TCS", ist(14, 0))]:
        s = signals[key]
        assert s.outcome == "ENTERED" and s.skip_reason is None and s.entered_symbol == key[0]
        assert s.entry_order_id and s.outcome_at == key[1] + (ist(10, 5) - ist(10, 0))
    for s in signals.values():
        assert s.run_id == journal.run_id and s.strategy_version_id == version.strategy_version_id
        assert s.track == EQUITY_TRACK and s.reason and s.indicators is not None


def test_references_link_signal_order_trade_version_and_run(equity_day) -> None:
    repos, journal, version = equity_day
    run = repos.runs.get(journal.run_id)
    assert run.strategy_version_ids[EQUITY_TRACK] == version.strategy_version_id
    assert repos.strategy_versions.get(version.strategy_version_id).params == version.params
    trades = repos.paper_trades.find_between(ist(0, 0), ist(23, 59))
    assert sorted(t.symbol for t in trades) == ["INFY", "SBIN", "TCS"]
    for trade in trades:
        signal = repos.signals.get(trade.signal_id)
        entry = repos.paper_orders.get(trade.entry_order_id)
        assert signal.entry_order_id == trade.entry_order_id == entry.paper_order_id
        assert entry.signal_id == signal.signal_id
        assert trade.strategy_version_id == signal.strategy_version_id == version.strategy_version_id
        assert trade.run_id == signal.run_id == run.run_id
        # no copy of the indicator snapshot on the trade: it lives on the signal only
        assert "indicators" not in repos.paper_trades.collection.find_one({"trade_id": trade.trade_id})
        assert trade.time_in_trade_sec == (trade.exit_time - trade.entry_time).total_seconds()
        assert trade.mfe_pct is not None and trade.mae_pct is not None
        assert trade.planned_entry_price is not None and trade.planned_exit_price is not None


def test_batch_stats_one_record_per_batch(equity_day) -> None:
    repos, journal, version = equity_day
    stats = repos.batch_stats.find_between(ist(0, 0), ist(23, 59), track=EQUITY_TRACK)
    ends = [s.candle_end for s in stats]
    assert len(ends) == len(set(ends)) and ist(9, 20) in ends and ist(15, 15) in ends
    by_end = {s.candle_end: s for s in stats}
    assert (by_end[ist(9, 25)].signals, by_end[ist(9, 25)].skipped, by_end[ist(9, 25)].entered) == (1, 1, 0)
    assert (by_end[ist(10, 5)].signals, by_end[ist(10, 5)].entered) == (1, 1)
    assert sum(s.signals for s in stats) == 4 and sum(s.entered for s in stats) == 3
    assert all(s.run_id == journal.run_id and s.strategy_version_id == version.strategy_version_id
               for s in stats)
    assert by_end[ist(10, 5)].candles == 3 and by_end[ist(10, 5)].trade_date == DAY.isoformat()


def test_real_strategy_diagnostic_counts_are_saved(db) -> None:
    from tests.test_batch_diagnostics import _candles
    from tests.test_strategy import SIGNAL_ROW, two_day_series
    from autotrade.engine.reporter import EventReporter
    from autotrade.engine.trading_engine import TradingEngine

    repos = Repositories.from_db(db)
    settings = Settings(_env_file=None, paper_slippage_pct=0.0)
    engine = TradingEngine(settings, repos, EmaVwapRsiStrategy(), PaperExecutor(settings, repos),
                           EventReporter(None, print_fn=lambda line: None))
    frame = two_day_series().iloc[:SIGNAL_ROW + 1]
    engine.load_history("SBIN", frame.iloc[:-1])
    engine.on_candle_batch(_candles(frame.iloc[-1:], "SBIN"))
    [stat] = repos.batch_stats._load_many(repos.batch_stats.collection.find())
    assert stat.conditions["all_four"] == 1 and stat.conditions["cross"] == 1
    assert stat.evaluated == 1 and stat.signals == 1
    [signal] = repos.signals._load_many(repos.signals.collection.find())
    assert {"ema_fast", "ema_slow", "vwap", "rsi", "volume_ratio", "atr"} <= set(signal.indicators)


# ---------------------------------------------------------------- MFE / MAE on fake ticks

def tick_path(repos, side, prices, slippage=0.0, start=ist(10, 5)):
    """One paper trade driven by fake ticks, one per minute from 10:05."""
    executor = PaperExecutor(Settings(_env_file=None, paper_slippage_pct=slippage), repos)
    executor.run_id = "RUN-test"
    executor.submit_signal(Signal(symbol="SBIN", timestamp=ist(10, 0), strategy="t", side=side, price=100,
                                  reason="t", strategy_version_id="SV-test"))
    closed = []
    for minute, price in enumerate(prices):
        closed += executor.on_tick("SBIN", price, start.replace(minute=start.minute + minute))
    assert len(closed) == 1
    return closed[0]


def test_mfe_mae_long_on_a_tick_path(repos) -> None:
    # stop-loss 99.40, target 101.20: up, down, up, down, then the target
    trade = tick_path(repos, "LONG", [100.0, 100.5, 99.6, 100.9, 99.8, 101.25])
    assert trade.exit_reason == "TARGET" and trade.exit_price == 101.25 and trade.quantity == 333
    assert (trade.best_price, trade.worst_price) == (101.25, 99.6)
    assert trade.mfe_pct == pytest.approx(1.25) and trade.mfe_rupees == pytest.approx(1.25 * 333)
    assert trade.mae_pct == pytest.approx(0.4) and trade.mae_rupees == pytest.approx(0.4 * 333)
    assert trade.time_in_trade_sec == 300 and trade.excursion_partial is False
    assert (trade.planned_entry_price, trade.planned_exit_price) == (100.0, 101.25)
    assert trade.slippage_cost == 0 and trade.run_id == "RUN-test" and trade.strategy_version_id == "SV-test"


def test_mfe_mae_short_on_a_tick_path(repos) -> None:
    # SHORT: stop-loss 100.60, target 98.80
    trade = tick_path(repos, "SHORT", [100.0, 100.3, 99.5, 100.1, 98.75])
    assert trade.exit_reason == "TARGET"
    assert (trade.best_price, trade.worst_price) == (98.75, 100.3)
    assert trade.mfe_pct == pytest.approx(1.25) and trade.mae_pct == pytest.approx(0.3)
    assert trade.mae_rupees == pytest.approx(0.3 * trade.quantity)


def test_stop_loss_trade_has_no_favourable_move(repos) -> None:
    trade = tick_path(repos, "LONG", [100.0, 99.9, 99.7, 99.35])
    assert trade.exit_reason == "STOP_LOSS"
    assert trade.mfe_pct == 0 and trade.mae_pct == pytest.approx(0.65)


def test_planned_vs_actual_prices_with_slippage(repos) -> None:
    trade = tick_path(repos, "LONG", [100.0, 100.5, 101.25], slippage=0.05)
    assert trade.planned_entry_price == 100.0 and trade.entry_price > 100.0
    assert trade.planned_exit_price == 101.25 and trade.exit_price < 101.25
    assert trade.entry_slippage == pytest.approx(trade.entry_price - 100.0)
    assert trade.exit_slippage == pytest.approx(trade.exit_price - 101.25)
    expected_cost = ((trade.entry_price - 100.0) + (101.25 - trade.exit_price)) * trade.quantity
    assert trade.slippage_cost == pytest.approx(expected_cost, abs=0.01) and trade.slippage_cost > 0
    # MFE is measured from the ACTUAL entry price
    assert trade.mfe_pct == pytest.approx((101.25 - trade.entry_price) / trade.entry_price * 100, abs=1e-4)


def test_candle_mode_uses_held_candles_and_stops_at_the_exit(repos) -> None:
    executor = PaperExecutor(Settings(_env_file=None, paper_slippage_pct=0.0), repos)
    executor.submit_signal(Signal(symbol="SBIN", timestamp=ist(10, 0), strategy="t", side="LONG", price=100,
                                  reason="t"))
    executor.on_candle(Candle(symbol="SBIN", timestamp=ist(10, 5), open=100, high=100.8, low=99.7,
                              close=100.5, volume=1))
    trades = executor.on_candle(Candle(symbol="SBIN", timestamp=ist(10, 10), open=100.5, high=101.5,
                                       low=100.2, close=101.4, volume=1))
    trade = trades[0]
    assert trade.exit_reason == "TARGET" and trade.exit_price == 101.2
    # best = the target (the exit candle's 101.5 came after the exit), worst = held candle's low
    assert (trade.best_price, trade.worst_price) == (101.2, 99.7)


def test_trade_reloaded_after_a_restart_is_marked_partial(repos) -> None:
    settings = Settings(_env_file=None, paper_slippage_pct=0.0)
    before = PaperExecutor(settings, repos)
    repos.signals.insert(Signal(signal_id="SIG-r", symbol="SBIN", timestamp=ist(10, 0), strategy="t",
                                side="LONG", price=100, reason="t", strategy_version_id="SV-before"))
    before.submit_signal(repos.signals.get("SIG-r"))
    before.on_tick("SBIN", 100.0, ist(10, 5))
    before.on_tick("SBIN", 99.5, ist(10, 6))  # seen only by the old process
    after = PaperExecutor(settings, repos)
    recover_state(after, repos, ist(11, 0))
    trade = after.on_tick("SBIN", 101.3, ist(11, 1))[0]
    assert trade.excursion_partial is True
    assert trade.strategy_version_id == "SV-before"  # found again through the signal
    assert trade.planned_entry_price == 100.0 and trade.worst_price == 100.0


# ---------------------------------------------------------------- options track

def test_options_signals_outcomes_references_and_mfe(repos) -> None:
    rig = OptRig(repos)
    journal = TradeJournal(repos, "RUN-opt", {OPTIONS_TRACK: "SV-opt"})
    rig.track.journal, rig.track.executor.run_id = journal, "RUN-opt"
    c = enter(rig, ist(10, 0))  # fills at the ask 100.20 (planned LTP 100.00)
    rig.send(opt_msg(c.token, 104.0, ist(10, 7), 103.9, 104.1))
    rig.send(opt_msg(c.token, 97.5, ist(10, 9), 97.4, 97.6))
    rig.send(opt_msg(c.token, 96.0, ist(10, 10), 95.9, 96.1))  # below the stop 96.87 -> sell at bid 95.90
    trade = repos.paper_trades.find_between(ist(0, 0), ist(23, 59), track=OPTIONS_TRACK)[0]
    signal = repos.signals.get(trade.signal_id)
    assert signal.track == OPTIONS_TRACK and signal.symbol == rig.track.future_symbol
    assert signal.outcome == "ENTERED" and signal.entered_symbol == c.trading_symbol == trade.symbol
    assert signal.entry_order_id == trade.entry_order_id
    assert signal.run_id == trade.run_id == "RUN-opt"
    assert signal.strategy_version_id == trade.strategy_version_id == "SV-opt"
    assert trade.exit_reason == "STOP_LOSS" and trade.exit_price == 95.9
    assert (trade.best_price, trade.worst_price) == (104.0, 96.0)
    assert trade.mfe_rupees == pytest.approx((104.0 - 100.2) * 75)
    assert trade.mae_rupees == pytest.approx((100.2 - 96.0) * 75)
    assert (trade.planned_entry_price, trade.planned_exit_price) == (100.0, 96.0)
    assert trade.slippage_cost == pytest.approx((0.2 + 0.1) * 75)
    stat = repos.batch_stats.find_between(ist(10, 5), ist(10, 5), track=OPTIONS_TRACK)[0]
    assert (stat.signals, stat.entered, stat.candles) == (1, 1, 1)


def test_options_skipped_signal_has_reason_and_category(repos) -> None:
    rig = OptRig(repos)
    rig.track.journal = TradeJournal(repos, "RUN-opt", {OPTIONS_TRACK: "SV-opt"})
    enter(rig, ist(14, 0))  # the fill would be at 14:05: after the 14:00 options cut-off
    signal = repos.signals.find_between(ist(0, 0), ist(23, 59), track=OPTIONS_TRACK)[0]
    assert signal.outcome == "SKIPPED" and signal.skip_code == "TIME_WINDOW"
    assert "outside options entry window 09:30-14:00" in signal.skip_reason
    assert repos.signals.find_between(ist(0, 0), ist(23, 59), track=EQUITY_TRACK) == []


# ---------------------------------------------------------------- journal report

def test_journal_report_numbers_match_the_trades(equity_day) -> None:
    repos, _, version = equity_day
    trades = repos.paper_trades.find_between(ist(0, 0), ist(23, 59))
    report = build_journal_report(repos, DAY, DAY, EQUITY_TRACK)
    t = report.totals
    wins = [x for x in trades if x.net_pnl > 0]
    losses = [x for x in trades if x.net_pnl <= 0]
    assert t.trades == 3 and t.wins == len(wins) and t.losses == len(losses)
    assert t.net == pytest.approx(sum(x.net_pnl for x in trades))
    assert t.gross == pytest.approx(sum(x.gross_pnl for x in trades))
    assert t.charges == pytest.approx(sum(x.charges for x in trades))
    assert t.win_rate == pytest.approx(len(wins) / 3 * 100)
    assert t.avg_win == pytest.approx(sum(x.net_pnl for x in wins) / len(wins))
    assert t.avg_loss == pytest.approx(sum(x.net_pnl for x in losses) / len(losses))
    assert t.expectancy == pytest.approx(t.net / 3)
    assert t.expectancy == pytest.approx(t.win_rate / 100 * t.avg_win + (1 - t.win_rate / 100) * t.avg_loss)
    assert report.outcomes == {"ENTERED": 3, "SKIPPED": 1} and report.entries == 3
    assert report.skip_reasons == [("TIME_WINDOW", 1, "outside entry window 09:30-14:45 IST (now 09:25 IST)")]
    assert sorted(report.by_hour) == [10, 11, 14]
    for trade in trades:
        assert report.by_symbol[trade.symbol].net == pytest.approx(trade.net_pnl)
    mfe, n = report.average("mfe_pct")
    assert n == 3 and mfe == pytest.approx(sum(x.mfe_pct for x in trades) / 3)
    assert report.versions == {version.strategy_version_id: 3}

    text = format_journal_report(report)
    for expected in ["TRADE JOURNAL — EQUITY (Track A) — 09 Dec 2026", "Signals        : 4",
                     "Entered        : 3", "Skipped        : 1", "TIME_WINDOW", f"Win rate       : {t.win_rate:.1f}%",
                     f"NET P&L        : Rs {t.net:+,.2f}", "BY HOUR OF ENTRY (IST)",
                     "10:00-10:59", "BY SYMBOL", "SBIN", "Avg MFE (best)", version.strategy_version_id]:
        assert expected in text, expected


def test_journal_report_script(equity_day, monkeypatch, capsys) -> None:
    repos, _, _ = equity_day
    spec = importlib.util.spec_from_file_location("script_journal_report", ROOT / "scripts" / "journal_report.py")
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    db = repos.signals.collection.database
    monkeypatch.setattr(script, "get_settings", lambda: Settings(_env_file=None))
    monkeypatch.setattr(script.mongo, "create_client", lambda s: db.client)
    monkeypatch.setattr(script.mongo, "get_database", lambda c, s: db)
    assert script.main(["--from", DAY.isoformat(), "--to", DAY.isoformat()]) == 0
    out = capsys.readouterr().out
    assert "EQUITY (Track A)" in out and "NIFTY OPTIONS (Track C)" in out
    assert "Closed trades  : 3" in out and "No closed trades in this period." in out
    assert script.main(["--from", DAY.isoformat(), "--track", "equity_a"]) == 0
    assert "NIFTY OPTIONS" not in capsys.readouterr().out
    with pytest.raises(SystemExit):
        script.main(["--from", "2026-12-09", "--to", "2026-12-01"])
