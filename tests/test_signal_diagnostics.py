"""Signal diagnostics: failed conditions, near misses, the script, and the live log line."""

from datetime import date, time

import pandas as pd
import pytest

from autotrade.db.repositories import Repositories
from autotrade.engine.reporter import EventReporter
from autotrade.engine.trading_engine import TradingEngine
from autotrade.execution.paper_executor import PaperExecutor
from autotrade.journal.signal_diagnostics import build_diagnostics, format_diagnostics, futures_by_day
from autotrade.strategy.ema_vwap_rsi import EmaVwapRsiStrategy
from autotrade.strategy.near_miss import CROSS, RSI, VOLUME, VWAP, WINDOW, check_conditions, in_window, near_miss_texts
from tests.live_fakes import ist
from tests.options_fakes import OptRig
from tests.test_batch_diagnostics import _candles
from tests.test_scripts import load_script
from tests.test_strategy import SIGNAL_ROW, two_day_series

DAY_2 = date(2024, 1, 3)  # the signal candle of two_day_series() is on this day
FUT = "NIFTY25JAN24FUT"
ALL_TRUE = {"ready": True, "cross": True, "above_vwap": True, "rsi_ok": True, "volume_ok": True}


@pytest.fixture
def repos(db) -> Repositories:
    return Repositories.from_db(db)


def store(repos: Repositories, symbol: str, frame: pd.DataFrame) -> None:
    repos.candles.upsert_dataframe(symbol, frame)


# ---------------------------------------------------------------- the rule

@pytest.mark.parametrize("flag, name", [("cross", CROSS), ("above_vwap", VWAP), ("rsi_ok", RSI),
                                        ("volume_ok", VOLUME)])
def test_exactly_one_false_condition_is_a_near_miss(flag, name) -> None:
    flags = {**ALL_TRUE, flag: False}
    assert near_miss_texts("SBIN", flags, True) == [f"LONG SBIN (failed: {name})"]
    assert near_miss_texts("SBIN", flags, False) == []  # two conditions false


def test_window_can_be_the_one_that_failed() -> None:
    assert near_miss_texts("SBIN", ALL_TRUE, False) == [f"LONG SBIN (failed: {WINDOW})"]
    assert near_miss_texts("SBIN", ALL_TRUE, True) == []  # a signal, not a near miss


def test_short_only_where_the_track_may_go_short() -> None:
    short = {"ready": True, "short_cross": True, "below_vwap": True, "short_rsi_ok": False, "volume_ok": True}
    assert near_miss_texts("FUT", short, True) == [f"SHORT FUT (failed: {RSI})"]
    assert [c.side for c in check_conditions(ALL_TRUE, True)] == ["LONG"]


def test_nothing_while_warming_up() -> None:
    assert check_conditions(None, True) == [] and check_conditions({"ready": False}, True) == []


def test_window_includes_both_ends_like_the_entry_check() -> None:
    window = (time(9, 30), time(14, 0))
    assert in_window(ist(9, 30), *window) and in_window(ist(14, 0), *window)
    assert not in_window(ist(9, 25), *window) and not in_window(ist(14, 5), *window)


# ---------------------------------------------------------------- from stored candles

def test_signal_candle_has_no_failed_condition(repos, settings) -> None:
    store(repos, "SBIN", two_day_series())
    r = build_diagnostics(repos, settings, DAY_2, DAY_2, "equity_a", ["SBIN", "INFY"])
    [cross] = r.crosses
    assert cross.check.failed == [] and cross.volume_ratio == pytest.approx(3.0)
    assert cross.start == two_day_series()["timestamp"].iloc[SIGNAL_ROW].to_pydatetime()
    assert r.no_data == ["INFY"] and r.candles + r.warming_up == 30  # day 2 only
    assert "ALL TRUE -> signal" in format_diagnostics(r)


def test_cross_without_volume_is_listed_and_counted(repos, settings) -> None:
    store(repos, "SBIN", two_day_series(signal_volume=1000))
    r = build_diagnostics(repos, settings, DAY_2, DAY_2, "equity_a", ["SBIN"])
    assert [c.check.failed for c in r.crosses] == [[VOLUME]]
    assert r.failed_on_crosses() == {VOLUME: 1} and r.near_miss_counts()[VOLUME] == 1
    text = format_diagnostics(r)
    assert "FRESH CROSSES: 1 (0 with all" in text and "failed: volume multiple" in text


def test_entry_window_counts_as_a_condition(repos, settings) -> None:
    store(repos, "SBIN", two_day_series())
    late = settings.model_copy(update={"entry_start_time": time(14, 0)})
    r = build_diagnostics(repos, late, DAY_2, DAY_2, "equity_a", ["SBIN"])
    assert [c.check.failed for c in r.crosses] == [[WINDOW]]


def test_options_track_uses_the_futures_and_short_signals(repos, settings) -> None:
    store(repos, FUT, two_day_series(mirror=True))
    store(repos, "SBIN", two_day_series())
    r = build_diagnostics(repos, settings, DAY_2, DAY_2, "options_c")
    assert r.symbols == [FUT]
    assert [(c.check.side, c.check.failed) for c in r.crosses] == [("SHORT", [])]


def test_same_result_as_the_live_strategy_on_every_candle(repos, settings) -> None:
    """Judging all candles at once = what the live trader saw candle by candle (no look-ahead)."""
    frame = two_day_series(signal_volume=1000)
    store(repos, "SBIN", frame)
    r = build_diagnostics(repos, settings, DAY_2, DAY_2, "equity_a", ["SBIN"])
    live = []
    for end in range(46, len(frame) + 1):
        _, flags = EmaVwapRsiStrategy().evaluate_latest("SBIN", frame.iloc[:end])
        closes = frame["timestamp"].iloc[end - 1].to_pydatetime() + pd.Timedelta(minutes=5)
        live += near_miss_texts("SBIN", flags, in_window(closes, settings.entry_start_time, settings.entry_end_time))
    assert live and live == [f"LONG SBIN (failed: {c.check.failed[0]})" for c in r.near_misses]


def test_futures_contract_rolls_like_the_live_track() -> None:
    stored = ["SBIN", "NIFTY29DEC26FUT", "NIFTY26JAN27FUT", "BANKNIFTY29DEC26FUT", "NIFTY15DEC2626000CE"]
    days = [date(2026, 12, 15), date(2026, 12, 28)]  # 28 Dec: 1 trading day before expiry -> rolled
    assert futures_by_day(stored, "NIFTY", days, roll_days=2) == {
        "NIFTY29DEC26FUT": {days[0]}, "NIFTY26JAN27FUT": {days[1]}}


def test_no_candles_gives_a_clear_message(repos, settings) -> None:
    text = format_diagnostics(build_diagnostics(repos, settings, DAY_2, DAY_2, "options_c"))
    assert "no candles with enough history" in text


def test_script_prints_the_report_and_writes_nothing(monkeypatch, capsys, settings, mongo_client) -> None:
    database = mongo_client[settings.mongodb_db]
    repos = Repositories.from_db(database)
    store(repos, FUT, two_day_series())
    before = {name: database[name].count_documents({}) for name in database.list_collection_names()}
    script = load_script("signal_diagnostics")
    monkeypatch.setattr(script, "get_settings", lambda: settings)
    monkeypatch.setattr(script.mongo, "create_client", lambda s: mongo_client)
    assert script.main(["--from", "2024-01-03", "--to", "2024-01-03", "--track", "options_c"]) == 0
    out = capsys.readouterr().out
    assert "SIGNAL DIAGNOSTICS options_c" in out and "NEAR MISSES" in out
    assert {name: database[name].count_documents({}) for name in database.list_collection_names()} == before


# ---------------------------------------------------------------- live log

def test_equity_near_miss_is_logged_live_without_any_trade(repos, settings) -> None:
    lines: list[str] = []
    engine = TradingEngine(settings, repos, EmaVwapRsiStrategy(), PaperExecutor(settings, repos),
                           EventReporter(repos.audit_log, print_fn=lines.append))
    frame = two_day_series(signal_volume=1000)
    engine.load_history("SBIN", frame.iloc[:SIGNAL_ROW])
    engine.on_candle_batch(_candles(frame.iloc[[SIGNAL_ROW]], "SBIN"))
    assert [line for line in lines if "NEAR MISS" in line] == [
        "10:10   NEAR MISS LONG SBIN (failed: volume multiple)"]
    assert repos.audit_log.recent(event="engine.near_miss")
    assert engine.executor.pending_entries == {} and repos.signals.count() == 0


def test_options_near_miss_is_logged_live_without_any_trade(repos) -> None:
    flags = {"short_cross": True, "below_vwap": True, "short_rsi_ok": True}  # volume_ok is False
    rig = OptRig(repos, script={ist(10, 0): (None, flags)})
    rig.futures_candle(ist(10, 0))
    [line] = [line for line in rig.lines if "NEAR MISS" in line]
    assert line.startswith("OPTIONS") and "SHORT NIFTY29DEC26FUT (failed: volume multiple)" in line
    assert rig.track.pending_entry is None and repos.signals.count() == 0
