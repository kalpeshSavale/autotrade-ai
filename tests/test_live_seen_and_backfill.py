"""signal_diagnostics: "live seen? yes/no" per candle, options_c4, and the hindsight backfill."""

from datetime import date, time, timedelta

import pandas as pd
import pytest

from autotrade.db.models import EQUITY_TRACK, OPTIONS_C4_TRACK, OPTIONS_TRACK, BatchStat, Signal
from autotrade.db.repositories import Repositories
from autotrade.journal import c4_backfill
from autotrade.journal.c4_backfill import HINDSIGHT_NOTE, NOMINAL_PREMIUM, simulate
from autotrade.journal.live_seen import (NO_NEAR_MISS_LOG, NO_RECORD, NOT_LOGGED, WARMING_UP, YES, LiveRecord)
from autotrade.journal.signal_diagnostics import build_diagnostics, format_diagnostics
from autotrade.strategy.near_miss import CROSS, FLAG_NAMES, RSI, VOLUME, VWAP, WINDOW, ConditionCheck
from autotrade.strategy.trend_continuation import TrendContinuationStrategy
from autotrade.timeutils import IST
from tests.live_fakes import DAY, ist
from tests.options_fakes import options_settings
from tests.test_futures_volume import DEC15, FUT, save_dec15, stored_candles
from tests.test_scripts import load_script

END = ist(10, 5)  # the candle 10:00-10:05
ALL = {"short_cross": 1, "below_vwap": 1, "short_rsi_ok": 1, "volume_ok": 1}


@pytest.fixture
def repos(db) -> Repositories:
    return Repositories.from_db(db)


def check(*failed: str, side: str = "SHORT") -> ConditionCheck:
    return ConditionCheck(side=side, failed=list(failed))


def record(repos, track: str = OPTIONS_TRACK) -> LiveRecord:
    return LiveRecord(repos, track, ist(0, 0), ist(23, 59), FLAG_NAMES)


def batch(repos, track: str = OPTIONS_TRACK, evaluated: int = 1, **conditions: int) -> None:
    repos.batch_stats.upsert(BatchStat(track=track, candle_end=END, trade_date=DAY.isoformat(), candles=1,
                                       evaluated=evaluated, conditions=conditions))


# ---------------------------------------------------------------- live seen: options tracks

def test_yes_when_live_failed_on_the_same_conditions(repos) -> None:
    batch(repos, **{**ALL, "volume_ok": 0})
    assert record(repos).seen(FUT, check(VOLUME), END) == YES
    assert record(repos).seen(FUT, check(VOLUME, WINDOW), END) == YES  # the window is not a candle condition


def test_no_with_the_reason_when_live_saw_something_else(repos) -> None:
    batch(repos, **{**ALL, "volume_ok": 0})
    assert record(repos).seen(FUT, check(), END) == "no (live failed: volume multiple)"  # the 15 Dec report
    batch(repos, **ALL)
    assert record(repos).seen(FUT, check(VOLUME), END) == "no (live: all conditions true)"


def test_no_without_a_record_or_while_warming_up(repos) -> None:
    assert record(repos).seen(FUT, check(), END) == NO_RECORD
    batch(repos, evaluated=0)
    assert record(repos).seen(FUT, check(), END) == WARMING_UP


# ---------------------------------------------------------------- live seen: equity

def test_equity_uses_stored_signals_and_near_miss_lines(repos) -> None:
    batch(repos, EQUITY_TRACK, evaluated=50)
    assert record(repos, EQUITY_TRACK).seen("SBIN", check(VOLUME, side="LONG"), END) == NO_NEAR_MISS_LOG
    repos.signals.insert(Signal(symbol="TCS", timestamp=ist(10, 0), strategy="s", side="LONG", price=1.0, reason="r",
                                track=EQUITY_TRACK))
    repos.audit_log.log("engine.near_miss", candle_end=END, near_misses=["LONG SBIN (failed: volume multiple)"])
    live = LiveRecord(repos, EQUITY_TRACK, ist(0, 0), ist(23, 59) + timedelta(days=3650), FLAG_NAMES)
    assert live.seen("TCS", check(side="LONG"), END) == YES
    assert live.seen("TCS", check(VOLUME, side="LONG"), END) == "no (live: all conditions true)"
    assert live.seen("SBIN", check(VOLUME, side="LONG"), END) == YES
    assert live.seen("SBIN", check(side="LONG"), END) == "no (live failed: volume multiple)"
    assert live.seen("INFY", check(side="LONG"), END) == "no (no live signal)"
    assert live.seen("INFY", check(RSI, side="LONG"), END) == "no (no live near miss)"
    assert live.seen("INFY", check(RSI, VWAP, side="LONG"), END) == NOT_LOGGED


def test_every_listed_line_says_whether_live_saw_it(repos) -> None:
    save_dec15(repos)
    r = build_diagnostics(repos, options_settings(), DEC15, DEC15, OPTIONS_TRACK)
    text = format_diagnostics(r)
    lines = [x for x in text.splitlines() if x.startswith("  15 Dec")]
    assert lines and all("| live seen: yes" in x for x in lines)
    assert all(c.live_seen for c in r.crosses + r.near_misses)


def test_a_different_live_candle_is_reported(repos) -> None:
    save_dec15(repos)
    repos.batch_stats.upsert(BatchStat(track=OPTIONS_TRACK, candle_end=ist(11, 0, day=DEC15), trade_date="2026-12-15",
                                       candles=1, evaluated=1, conditions={**ALL}))
    r = build_diagnostics(repos, options_settings(), DEC15, DEC15, OPTIONS_TRACK)
    assert {c.start for c in r.live_differs} == {ist(10, 55, day=DEC15)}
    assert "differ from the stored candles on 1" in format_diagnostics(r)


# ---------------------------------------------------------------- options_c4 diagnostics

def c4_days(repos, **settings):
    repos.candles.upsert_dataframe(FUT, stored_candles())
    return build_diagnostics(repos, options_settings(**settings), date(2026, 12, 9), DEC15, OPTIONS_C4_TRACK)


def test_c4_diagnostics_list_the_same_signals_as_the_strategy(repos) -> None:
    r = c4_days(repos)
    frame = repos.candles.find_dataframe(FUT, ist(0, 0, day=date(2026, 12, 1)), ist(23, 0, day=DEC15))
    from_rules = [s.timestamp for s in TrendContinuationStrategy().generate_signals(FUT, frame)
                  if s.timestamp >= ist(0, 0, day=date(2026, 12, 9))]
    listed = [c.start for c in r.crosses if not set(c.check.failed) - {WINDOW}]
    assert listed == from_rules and len(listed) == r.hindsight.signals > 10
    assert all(CROSS not in c.check.failed for c in r.crosses)  # a fresh cross is not a c4 rule
    text = format_diagnostics(r)
    assert "TREND CONTINUATION SETUPS" in text and "LIVE RECORD: none" in text
    assert "volume >= 1.2x" in text and HINDSIGHT_NOTE in text and "HINDSIGHT, NOT REAL TRADES" in text


def test_backfill_respects_every_limit(repos) -> None:
    trades = c4_days(repos).hindsight.trades
    assert trades and all(time(9, 30) <= t.entry_time.astimezone(IST).time() <= time(14, 0) for t in trades)
    assert all(t.exit_time.astimezone(IST).time() <= time(15, 15) for t in trades)
    by_day: dict[date, int] = {}
    for before, after in zip(trades, trades[1:]):
        assert after.entry_time > before.exit_time  # one position at a time
    for t in trades:
        day = t.entry_time.astimezone(IST).date()
        by_day[day] = by_day.get(day, 0) + 1
        assert 25 <= t.stop_points <= 60
    assert max(by_day.values()) <= 3


def test_backfill_has_no_look_ahead(repos) -> None:
    """Cutting off the future never changes an earlier entry, exit or blocked signal."""
    c4_days(repos)
    frame = repos.candles.find_dataframe(FUT, ist(0, 0, day=date(2026, 12, 1)), ist(23, 0, day=DEC15))
    s, days = options_settings(), {date(2026, 12, d) for d in (9, 10, 11, 14, 15)}
    whole = simulate(FUT, frame, s, days)
    for cut in range(120, len(frame), 17):
        known_at = frame["timestamp"].iloc[cut - 1].to_pydatetime() + timedelta(minutes=5)
        part = simulate(FUT, frame.iloc[:cut], s, days)
        done = [t for t in whole.trades if t.exit_time < known_at]
        assert part.trades[:len(done)] == done
        assert part.blocked == [b for b in whole.blocked if b.at <= known_at][:len(part.blocked)]


def test_backfill_skip_mode_has_no_trade_on_the_expiry_day(repos) -> None:
    from autotrade.db.models import TradingRun
    repos.runs.upsert(TradingRun(run_id="R", trade_date="2026-12-14", started_at=ist(9, 0, day=date(2026, 12, 14)),
                                 tracks={"options_c": {"options_expiry": "2026-12-15"}}))
    r = c4_days(repos, c4_expiry_day_mode="skip")
    assert r.expiry_days == {DEC15}
    assert all(t.entry_time.astimezone(IST).date() != DEC15 for t in r.hindsight.trades)
    assert any("expiry day" in b.reason for b in r.hindsight.blocked)
    assert "Options EXPIRY DAY in this range: Tue 15 Dec 2026" in format_diagnostics(r)


def test_backfill_prices_the_bad_side_first(monkeypatch) -> None:
    """Entry at the next open; a candle that reaches both the stop and a big gain counts as a loss."""
    frame = pd.DataFrame([{"timestamp": ist(9, 15) + timedelta(minutes=5 * i), "open": 24000.0, "high": 24015.0,
                           "low": 23985.0, "close": 24000.0, "volume": 1000} for i in range(60)])
    frame["timestamp"] = pd.to_datetime(frame["timestamp"], utc=True)
    real = c4_backfill.continuation_flags

    def one_signal(ind, cfg):
        flags = real(ind, cfg)
        flags[["all_long", "all_short", "cross", "short_cross"]] = False
        flags.loc[30, "all_long"] = True
        return flags

    monkeypatch.setattr(c4_backfill, "continuation_flags", one_signal)
    frame.loc[31, ["low", "high"]] = [23960.0, 24200.0]  # ATR 30 -> stop 23970
    [trade] = simulate(FUT, frame, options_settings(), {DAY}).trades
    assert trade.entry_time == ist(9, 15) + timedelta(minutes=5 * 31) and trade.futures_entry == 24000.0
    assert trade.exit_reason == "AUTO_STOP" and trade.futures_exit == 23970.0
    estimated = (trade.futures_exit - trade.futures_entry) * 0.5 * 65
    assert trade.net_pnl < estimated < 0  # slippage and charges on top
    assert NOMINAL_PREMIUM == 150


def test_script_runs_for_c4_and_writes_nothing(monkeypatch, capsys, settings, mongo_client) -> None:
    database = mongo_client[settings.mongodb_db]
    Repositories.from_db(database).candles.upsert_dataframe(FUT, stored_candles())
    before = {name: database[name].count_documents({}) for name in database.list_collection_names()}
    script = load_script("signal_diagnostics")
    monkeypatch.setattr(script, "get_settings", lambda: settings)
    monkeypatch.setattr(script.mongo, "create_client", lambda s: mongo_client)
    assert script.main(["--from", "2026-12-09", "--to", "2026-12-15", "--track", "options_c4"]) == 0
    assert "options_c4 BACKFILL" in capsys.readouterr().out
    assert {name: database[name].count_documents({}) for name in database.list_collection_names()} == before
