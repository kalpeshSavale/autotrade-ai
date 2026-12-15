"""Trade journal building blocks: strategy version hash, runs, ATR, skip categories,
indexes, MFE/MAE maths, and old-format records still loading."""

from datetime import timedelta
from types import SimpleNamespace

import pandas as pd
import pytest

from autotrade.config import Settings
from autotrade.db.models import EQUITY_TRACK, OPTIONS_TRACK, PaperTrade, Signal
from autotrade.db.repositories import Repositories
from autotrade.execution.excursion import PriceRange, excursion, slippage_fields
from autotrade.indicators.technicals import atr
from autotrade.journal.runs import RunRecorder, risk_settings_snapshot
from autotrade.journal.skip_codes import skip_code
from autotrade.journal.versions import build_version, params_hash, version_id
from autotrade.options.track import STRATEGY_NAME, options_strategy
from autotrade.reports.daily_report import build_daily_report, format_daily_report
from autotrade.risk.risk_manager import AccountSnapshot, RiskManager
from autotrade.strategy.ema_vwap_rsi import EmaVwapRsiStrategy
from tests.conftest import FAKE_SECRETS
from tests.live_fakes import DAY, ist


@pytest.fixture
def repos(db) -> Repositories:
    return Repositories.from_db(db)


def equity_version(**overrides):
    settings = Settings(_env_file=None, **overrides)
    return build_version(EmaVwapRsiStrategy.from_settings(settings), EQUITY_TRACK, "abc123")


# ---------------------------------------------------------------- versions

def test_version_hash_is_stable() -> None:
    # Pinned value: the hash must not change between runs, machines or Python versions.
    assert params_hash("demo", {"b": 2.5, "a": 1}) == params_hash("demo", {"a": 1.0, "b": 2.5})
    first, again = equity_version(), equity_version()
    assert first.strategy_version_id == again.strategy_version_id
    assert first.strategy_version_id.startswith("SV-") and len(first.params_hash) == 16
    assert first.params["rsi_long_min"] == 55.0 and first.params["ema_fast"] == 9
    # The same parameters written as text in .env (strings) give the same version.
    assert equity_version(strategy_rsi_long_min="55").strategy_version_id == first.strategy_version_id


def test_pinned_hash_value() -> None:
    import hashlib

    expected = hashlib.sha256(b'{"params":{"a":1,"b":2.5},"strategy":"demo"}').hexdigest()[:16]
    assert params_hash("demo", {"a": 1, "b": 2.5}) == expected
    assert version_id("demo", {"a": 1, "b": 2.5}) == f"SV-{expected}"


@pytest.mark.parametrize("change", [
    {"strategy_rsi_long_min": 56}, {"strategy_ema_fast": 8}, {"strategy_volume_multiplier": 1.6},
    {"strategy_ema_slow": 22}, {"allow_short": True}, {"strategy_warmup_bars": 60},
])
def test_version_changes_when_any_parameter_changes(change) -> None:
    assert equity_version(**change).strategy_version_id != equity_version().strategy_version_id


def test_code_or_risk_changes_do_not_create_a_new_version() -> None:
    a = equity_version()
    b = build_version(EmaVwapRsiStrategy.from_settings(Settings(_env_file=None, capital=20000)),
                      EQUITY_TRACK, "another-commit")
    assert a.strategy_version_id == b.strategy_version_id


def test_options_track_has_its_own_version() -> None:
    settings = Settings(_env_file=None)
    options = build_version(options_strategy(settings), OPTIONS_TRACK, name=STRATEGY_NAME)
    assert options.strategy == STRATEGY_NAME and options.params["allow_short"] is True
    assert options.strategy_version_id != equity_version().strategy_version_id


# ---------------------------------------------------------------- runs

def test_run_created_once_per_day_and_restarts_are_added(repos) -> None:
    settings = Settings(_env_file=None, **FAKE_SECRETS, capital=20000, telegram_bot_token="123:abc",
                        telegram_chat_id="42")
    first = RunRecorder(repos, settings, code_version="c1", pid=11)
    journal = first.begin(ist(9, 10), {EQUITY_TRACK: equity_version()})
    first.loaded(["SBIN", "INFY"], ["TCS"])
    first.end(ist(12, 2), "Ctrl+C pressed", False)

    second = RunRecorder(repos, settings, code_version="c2", pid=12)
    second.begin(ist(12, 5), {EQUITY_TRACK: equity_version()})
    options = build_version(options_strategy(settings), OPTIONS_TRACK, name=STRATEGY_NAME)
    second.add_track(OPTIONS_TRACK, options, {"future": "NIFTY29DEC26FUT"})
    second.loaded(["SBIN", "INFY", "TCS"], [])
    second.end(ist(15, 30), "market closed (15:30 IST)", False, warmup_still_failing=[])

    assert repos.runs.count() == 1
    run = repos.runs.get(journal.run_id)
    assert run.run_id == f"RUN-{DAY.isoformat()}" and run.trade_date == DAY.isoformat()
    assert run.restarts == 1 and len(run.starts) == 2
    assert run.started_at == ist(9, 10) and run.stopped_at == ist(15, 30)
    assert run.starts[0].end_reason == "Ctrl+C pressed" and run.starts[0].pid == 11
    assert run.starts[1].code_version == "c2" and run.end_reason == "market closed (15:30 IST)"
    assert run.strategy_version_ids == {EQUITY_TRACK: equity_version().strategy_version_id,
                                        OPTIONS_TRACK: options.strategy_version_id}
    assert run.tracks[OPTIONS_TRACK]["future"] == "NIFTY29DEC26FUT"
    assert run.symbols == ["INFY", "SBIN", "TCS"] and run.warmup_failed == ["TCS"]
    assert run.risk_settings["paper_capital"] == 20000 and run.risk_settings["execution_mode"] == "paper"
    # one version per configuration, with every code version that ran it
    assert repos.strategy_versions.count() == 2
    eq = repos.strategy_versions.get(equity_version().strategy_version_id)
    assert eq.code_version == "c1" and sorted(eq.code_versions) == ["c1", "c2"]


def test_a_start_without_a_clean_stop_is_visible(repos) -> None:
    RunRecorder(repos, Settings(_env_file=None)).begin(ist(9, 10), {EQUITY_TRACK: equity_version()})
    run = repos.runs.latest()
    assert run.starts[0].end_reason is None and run.end_reason is None  # e.g. the PC was switched off


def test_risk_snapshot_never_contains_secrets() -> None:
    settings = Settings(_env_file=None, **FAKE_SECRETS, telegram_bot_token="123456789:SECRETSECRET",
                        telegram_chat_id="555")
    snap = risk_settings_snapshot(settings)
    text = repr(snap).lower()
    for secret in [*FAKE_SECRETS.values(), "secretsecret", "555"]:
        assert str(secret).lower() not in text
    assert not any(k.startswith(("angel", "mongodb", "telegram")) for k in snap)
    assert snap["entry_start_time"] == "09:30:00" and "options_sl_rupees" in snap


def test_journal_problems_never_stop_the_trader(repos) -> None:
    class Broken:
        def __getattr__(self, name):
            raise RuntimeError("database exploded")

    broken = SimpleNamespace(strategy_versions=Broken(), runs=Broken(), signals=Broken(), batch_stats=Broken())
    recorder = RunRecorder(broken, Settings(_env_file=None))
    journal = recorder.begin(ist(9, 10), {EQUITY_TRACK: equity_version()})  # no exception
    recorder.loaded(["SBIN"], [])
    recorder.end(ist(15, 30), "x", False)
    signal = journal.stamp(Signal(symbol="SBIN", timestamp=ist(10, 0), strategy="s", side="LONG",
                                  price=1, reason="r"), EQUITY_TRACK)
    journal.entered(signal, ist(10, 5), "PAPER-1")
    journal.skipped(signal, "why", ist(10, 5))
    journal.batch(EQUITY_TRACK, ist(10, 5), 3, None, 1)


# ---------------------------------------------------------------- ATR and snapshot

def test_atr_with_wilder_smoothing() -> None:
    frame = pd.DataFrame({
        "timestamp": pd.date_range("2026-12-09 03:45", periods=6, freq="5min", tz="UTC"),
        "open": [10, 10, 10, 10, 10, 10], "high": [11, 11, 11, 11, 11, 14],
        "low": [9, 9, 9, 9, 9, 10], "close": [10, 10, 10, 10, 10, 13], "volume": [1] * 6})
    values = atr(frame, period=3)
    assert values.iloc[:3].isna().all()
    assert values.iloc[3] == pytest.approx(2.0)  # first ATR = average of 3 true ranges of 2
    assert values.iloc[4] == pytest.approx(2.0)
    assert values.iloc[5] == pytest.approx((2.0 * 2 + 4.0) / 3)  # TR = max(4, |14-10|, |10-10|) = 4


def test_signals_carry_atr_and_all_indicators() -> None:
    from tests.test_strategy import SIGNAL_ROW, two_day_series  # data that produces a signal

    strategy = EmaVwapRsiStrategy()
    candles = two_day_series().iloc[:SIGNAL_ROW + 1]
    signals = strategy.generate_signals("X", candles)
    latest, _ = strategy.evaluate_latest("X", candles)
    assert signals and latest is not None
    for key in ("ema_fast", "ema_slow", "vwap", "rsi", "volume_ratio", "atr"):
        assert key in signals[-1].indicators
    assert signals[-1].indicators["atr"] > 0
    assert latest.indicators == signals[-1].indicators  # both paths store the same snapshot


# ---------------------------------------------------------------- skip categories

def risk(settings, db_ok=True, kill=False):
    class State:
        def get(self, key, default=None):
            return kill if key == "kill_switch" else default

        def set(self, key, value):
            pass

    return RiskManager(settings, State(), None, db_status=SimpleNamespace(available=db_ok))


@pytest.mark.parametrize("when, account, kwargs, price, code", [
    (ist(9, 20), {}, {}, 100.0, "TIME_WINDOW"),
    (ist(10, 0), {"trades_today": 99}, {}, 100.0, "MAX_TRADES"),
    (ist(10, 0), {"open_symbols": {"A", "B", "C"}}, {}, 100.0, "MAX_POSITIONS"),
    (ist(10, 0), {"open_symbols": {"SBIN"}}, {}, 100.0, "ALREADY_IN_POSITION"),
    (ist(10, 0), {}, {"kill": True}, 100.0, "KILL_SWITCH"),
    (ist(10, 0), {"realised_pnl_today": -5000.0}, {}, 100.0, "DAILY_LOSS"),
    (ist(10, 0), {}, {"db_ok": False}, 100.0, "DB_DOWN"),
    (ist(10, 0), {}, {}, 10_000_000.0, "QTY_ZERO"),
])
def test_real_risk_manager_reasons_get_the_right_category(when, account, kwargs, price, code) -> None:
    settings = Settings(_env_file=None, max_trades_per_day=5)
    decision = risk(settings, **kwargs).check_entry("SBIN", "LONG", price, when, AccountSnapshot(**account))
    assert not decision.approved
    assert skip_code(decision.reason) == code, decision.reason


@pytest.mark.parametrize("reason, code", [
    ("square-off time reached before it could fill", "SQUARE_OFF"),
    ("kill switch before it could fill", "KILL_SWITCH"),
    ("signal expired overnight", "EXPIRED"),
    ("already have an open position or a pending entry in this symbol", "ALREADY_IN_POSITION"),
    ("outside options entry window 09:30-14:00 IST (now 14:05)", "TIME_WINDOW"),
    ("max 1 open options position (holding NIFTY...CE)", "MAX_POSITIONS"),
    ("options track stopped for today: loss", "DAILY_LOSS"),
    ("options daily max loss Rs 500 reached", "DAILY_LOSS"),
    ("1 lot of X costs Rs 30,000.00, more than options capital Rs 20,000", "CAPITAL"),
    ("no NIFTY spot price to choose the ATM strike within 3 minutes of the signal", "NO_PRICE"),
    ("an entry is already waiting to fill", "ALREADY_IN_POSITION"),
    ("an exit is still pending", "EXIT_PENDING"),
    ("something new", "OTHER"),
])
def test_other_skip_reasons(reason, code) -> None:
    assert skip_code(reason) == code


# ---------------------------------------------------------------- MFE / MAE maths

def test_excursion_long_and_short() -> None:
    long = excursion("LONG", 200.0, PriceRange(high=203.0, low=198.5), 100)
    assert long == {"best_price": 203.0, "worst_price": 198.5, "mfe_pct": 1.5, "mfe_rupees": 300.0,
                    "mae_pct": 0.75, "mae_rupees": 150.0}
    short = excursion("SHORT", 200.0, PriceRange(high=203.0, low=198.5), 100)
    assert short["best_price"] == 198.5 and short["mfe_rupees"] == 150.0 and short["mae_rupees"] == 300.0
    never_up = excursion("LONG", 100.0, PriceRange(high=100.0, low=99.0), 10)
    assert never_up["mfe_pct"] == 0.0 and never_up["mae_rupees"] == 10.0


def test_slippage_fields() -> None:
    long = slippage_fields("LONG", 10, 100.0, 100.05, 101.0, 100.95)
    assert long["entry_slippage"] == pytest.approx(0.05) and long["exit_slippage"] == pytest.approx(-0.05)
    assert long["slippage_cost"] == 1.0  # 0.05 x 10 on entry + 0.05 x 10 on exit
    short = slippage_fields("SHORT", 10, 100.0, 99.95, 99.0, 99.05)
    assert short["slippage_cost"] == 1.0
    assert slippage_fields("LONG", 10, None, 100.0, None, 101.0) == {
        "planned_entry_price": None, "planned_exit_price": None}


# ---------------------------------------------------------------- indexes

EXPECTED_INDEXES = {
    "signals": {
        "uniq_signal_id": [("signal_id", 1)],
        "symbol_time": [("symbol", 1), ("timestamp", -1)],
        "time": [("timestamp", -1)],
        "track_time": [("track", 1), ("timestamp", -1)],
        "version_time": [("strategy_version_id", 1), ("timestamp", -1)],
        "outcome_time": [("outcome", 1), ("timestamp", -1)],
        "run": [("run_id", 1)],
    },
    "batch_stats": {
        "uniq_track_batch": [("track", 1), ("candle_end", 1)],
        "date_track": [("trade_date", 1), ("track", 1)],
        "time_track": [("candle_end", -1), ("track", 1)],
        "version_time": [("strategy_version_id", 1), ("candle_end", -1)],
        "run": [("run_id", 1)],
    },
    "runs": {
        "uniq_run_id": [("run_id", 1)],
        "trade_date": [("trade_date", -1)],
        "equity_version_date": [("strategy_version_ids.equity_a", 1), ("trade_date", -1)],
        "options_version_date": [("strategy_version_ids.options_c", 1), ("trade_date", -1)],
        "options_c3_version_date": [("strategy_version_ids.options_c3", 1), ("trade_date", -1)],
        "options_c2_version_date": [("strategy_version_ids.options_c2", 1), ("trade_date", -1)],
        "options_c4_version_date": [("strategy_version_ids.options_c4", 1), ("trade_date", -1)],
    },
    "strategy_versions": {
        "uniq_version_id": [("strategy_version_id", 1)],
        "strategy_time": [("strategy", 1), ("first_seen_at", -1)],
        "track_time": [("track", 1), ("first_seen_at", -1)],
    },
    "paper_trades": {
        "uniq_trade_id": [("trade_id", 1)],
        "symbol_exit_time": [("symbol", 1), ("exit_time", -1)],
        "exit_time": [("exit_time", -1)],
        "track_exit_time": [("track", 1), ("exit_time", -1)],
        "version_exit_time": [("strategy_version_id", 1), ("exit_time", -1)],
        "signal": [("signal_id", 1)],
        "run": [("run_id", 1)],
    },
}
UNIQUE = {("signals", "uniq_signal_id"), ("batch_stats", "uniq_track_batch"), ("runs", "uniq_run_id"),
          ("strategy_versions", "uniq_version_id"), ("paper_trades", "uniq_trade_id")}


@pytest.mark.parametrize("collection", sorted(EXPECTED_INDEXES))
def test_indexes_exact_fields_and_order(db, collection) -> None:
    """Every index (fields AND their order/direction) that ensure_indexes() creates."""
    info = {name: spec for name, spec in db[collection].index_information().items() if name != "_id_"}
    assert {name: list(spec["key"]) for name, spec in info.items()} == EXPECTED_INDEXES[collection]
    for name, spec in info.items():
        assert bool(spec.get("unique")) == ((collection, name) in UNIQUE), name


def test_journal_queries_have_an_index() -> None:
    """(time, track), strategy_version_id, outcome, run_id, signal_id: covered where the field exists."""
    def leading(collection: str, field: str) -> bool:
        return any(keys[0][0] == field for keys in EXPECTED_INDEXES[collection].values())

    def pair(collection: str, a: str, b: str) -> bool:
        return any({k for k, _ in keys[:2]} == {a, b} for keys in EXPECTED_INDEXES[collection].values())

    assert pair("signals", "timestamp", "track") and pair("paper_trades", "exit_time", "track")
    assert pair("batch_stats", "candle_end", "track") and leading("batch_stats", "candle_end")
    for collection in ("signals", "paper_trades", "batch_stats", "strategy_versions"):
        assert leading(collection, "strategy_version_id"), collection
    assert leading("runs", "strategy_version_ids.equity_a") and leading("runs", "strategy_version_ids.options_c")
    assert leading("signals", "outcome")
    for collection in ("signals", "paper_trades", "batch_stats", "runs"):
        assert leading(collection, "run_id"), collection
    assert leading("signals", "signal_id") and leading("paper_trades", "signal_id")


def test_ensure_indexes_is_safe_to_run_again(db) -> None:
    from autotrade.db import mongo

    mongo.ensure_indexes(db)  # second time (the db fixture already ran it): no error, no duplicates
    assert len(db["batch_stats"].index_information()) == len(EXPECTED_INDEXES["batch_stats"]) + 1


# ---------------------------------------------------------------- old records

OLD_SIGNAL = {"signal_id": "SIG-old1", "symbol": "SBIN", "timestamp": ist(10, 0), "strategy": "ema_vwap_rsi",
              "side": "LONG", "price": 100.0, "reason": "EMA cross up", "indicators": {"rsi": 60.0},
              "created_at": ist(10, 5)}
OLD_TRADE = {"trade_id": "TRADE-old1", "symbol": "SBIN", "direction": "LONG", "quantity": 10,
             "entry_order_id": "PAPER-a", "exit_order_id": "PAPER-b", "signal_id": "SIG-old1",
             "entry_time": ist(10, 5), "entry_price": 100.0, "exit_time": ist(10, 40), "exit_price": 101.2,
             "exit_reason": "TARGET", "stop_loss": 99.4, "target": 101.2, "gross_pnl": 12.0, "charges": 2.5,
             "net_pnl": 9.5, "mode": "paper"}


def test_old_format_records_still_load_and_report(repos) -> None:
    repos.signals.collection.insert_one(dict(OLD_SIGNAL))
    repos.paper_trades.collection.insert_one(dict(OLD_TRADE))
    signal = repos.signals.get("SIG-old1")
    trade = repos.paper_trades.find_between(ist(0, 0), ist(23, 59))[0]
    assert signal.track == EQUITY_TRACK and signal.outcome is None and signal.strategy_version_id is None
    assert trade.mfe_pct is None and trade.run_id is None and trade.track == EQUITY_TRACK
    # the existing daily report still shows it
    text = format_daily_report(build_daily_report(repos, DAY))
    assert "SBIN" in text and "TARGET" in text
    # the journal report counts it, and says what is missing
    from autotrade.journal.report import build_journal_report, format_journal_report

    report = build_journal_report(repos, DAY, DAY, EQUITY_TRACK)
    assert len(report.signals) == 1 and report.totals.trades == 1 and report.totals.net == 9.5
    out = format_journal_report(report)
    assert "Older records  : 1 signal(s)" in out
    assert "MFE/MAE        : not recorded" in out and "none (older records)" in out
    # the outcome can still be written later without breaking anything
    repos.signals.set_outcome("SIG-old1", "SKIPPED", ist(10, 5), skip_reason="x", skip_code="OTHER")
    assert repos.signals.get("SIG-old1").outcome == "SKIPPED"


def test_outcome_is_written_only_once(repos) -> None:
    repos.signals.insert(Signal(signal_id="SIG-1", symbol="SBIN", timestamp=ist(10, 0), strategy="s",
                                side="LONG", price=1, reason="r", outcome="PENDING"))
    repos.signals.set_outcome("SIG-1", "ENTERED", ist(10, 5), entry_order_id="PAPER-1")
    repos.signals.set_outcome("SIG-1", "SKIPPED", ist(15, 15), skip_reason="late")
    saved = repos.signals.get("SIG-1")
    assert saved.outcome == "ENTERED" and saved.skip_reason is None and saved.outcome_at == ist(10, 5)


def test_new_trade_fields_round_trip(repos) -> None:
    trade = PaperTrade(**{**OLD_TRADE, "trade_id": "TRADE-new"}, run_id="RUN-x", strategy_version_id="SV-y",
                       mfe_pct=1.2, mae_rupees=4.0, time_in_trade_sec=2100.0)
    repos.paper_trades.insert(trade)
    loaded = [t for t in repos.paper_trades.find_between(ist(0, 0), ist(23, 59)) if t.trade_id == "TRADE-new"][0]
    assert loaded == trade
    _ = timedelta  # (imported for readability of other tests)
