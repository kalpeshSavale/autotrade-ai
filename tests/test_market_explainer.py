"""Market Explainer: every condition and every sentence in both languages, agreement with the
strategies' own signals on real candles (8-15 Dec 2026), and no look-ahead."""

from __future__ import annotations

import ast
import re
import string
from datetime import date, time, timedelta
from pathlib import Path

import pandas as pd
import pytest

from autotrade.config import Settings
from autotrade.data.futures_volume import fix_stored_lots
from autotrade.db.models import (EQUITY_TRACK, OPTIONS_C2_TRACK, OPTIONS_C3_TRACK, OPTIONS_C4_TRACK, OPTIONS_TRACK,
                                 Candle, PaperTrade, Position)
from autotrade.db.repositories import Repositories
from autotrade.engine.live_session import HEARTBEAT_KEY
from autotrade.panel import explainer_page, explainer_rules as rules
from autotrade.panel.explainer_data import CHECKLIST_TRACKS, VIEW_TRACKS, explain
from autotrade.panel.explainer_plan import option_symbol
from autotrade.panel.explainer_text import GLOSSARY, TEXTS, Msg, msg, say
from autotrade.strategy.ema_vwap_rsi import EmaVwapRsiConfig, EmaVwapRsiStrategy
from autotrade.strategy.trend_continuation import TrendContinuationConfig, TrendContinuationStrategy
from autotrade.timeutils import ensure_utc
from tests.conftest import FAKE_SECRETS
from tests.live_fakes import ist
from tests.test_charts import store_day
from tests.test_futures_volume import DEC15, FUT, stored_candles

ROOT = Path(__file__).resolve().parent.parent
CFG, C4 = EmaVwapRsiConfig(), TrendContinuationConfig()
WINDOW = (time(9, 30), time(14, 0))
CE = "NIFTY22DEC2625950CE"


def at(hour: int, minute: int, second: int = 0, day: date = DEC15):
    return ensure_utc(ist(hour, minute, second, day=day))


def row(**changes) -> pd.Series:
    base = dict(timestamp=pd.Timestamp(at(10, 0)), open=100.0, high=102.0, low=99.0, close=101.0, volume=1500.0,
                ema_fast=100.5, ema_slow=100.0, vwap=100.2, rsi=60.0, volume_avg=1000.0)
    return pd.Series({**base, **changes})


def keys(messages: list[Msg]) -> list[str]:
    return [m.key for m in messages]


# ---------------------------------------------------------------- the texts

def placeholders(text: str) -> set[str]:
    return {name for _, name, _, _ in string.Formatter().parse(text) if name}


@pytest.mark.parametrize("key", TEXTS)
def test_every_sentence_exists_in_both_languages_with_the_same_numbers(key) -> None:
    english, hinglish = TEXTS[key]
    assert english and hinglish and placeholders(english) == placeholders(hinglish)
    assert hinglish.isascii(), "Hinglish is in Roman script"
    values = {name: "7" for name in placeholders(english)}
    for language in ("en", "hi"):
        text = say(Msg(key, values), language)
        assert "{" not in text and "}" not in text


def test_every_sentence_used_by_the_code_exists() -> None:
    used = set()
    for name in ("explainer_rules", "explainer_plan", "explainer_data", "explainer_page"):
        source = (ROOT / "autotrade" / "panel" / f"{name}.py").read_text(encoding="utf-8")
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") in ("msg", "word") and node.args:
                used |= {n.value for n in ast.walk(node.args[0]) if isinstance(n, ast.Constant)
                         and isinstance(n.value, str) and len(n.value) > 2 and " " not in n.value}
    partial = {"bias_", "_why", "LONG"}
    assert used - partial <= set(TEXTS) and len(used) > 60


def test_glossary_has_every_word_in_both_languages() -> None:
    assert {"EMA", "VWAP", "RSI", "Volume", "ATR", "CE / PE", "Futures vs spot", "Expiry"} == set(GLOSSARY)
    assert all(en and hi and hi.isascii() and en != hi for en, hi in GLOSSARY.values())


def test_small_words_are_translated_too() -> None:
    message = msg("resume_missing", level="105.00", close="101.00", direction=msg("w_above"))
    assert say(message) == "Needs a close above 105.00 (previous candle), now 101.00"
    assert say(message, "hi") == "Signal ke liye 105.00 (pichhli candle) ke upar close chahiye, abhi 101.00 hai"


# ---------------------------------------------------------------- what is happening

NO_CROSS = pd.Series({"cross_up": False, "cross_down": False})


@pytest.mark.parametrize("changes, cross, expected", [
    ({}, None, ["trend_up"]), ({"ema_fast": 99.0}, None, ["trend_down"]), ({"ema_fast": 100.0}, None, ["trend_flat"]),
    ({}, "cross_up", ["trend_up", "cross_up"]), ({"ema_fast": 99.0}, "cross_down", ["trend_down", "cross_down"])])
def test_trend(changes, cross, expected) -> None:
    flags = NO_CROSS.copy()
    if cross:
        flags[cross] = True
    assert keys(rules.trend_messages(row(**changes), flags, CFG)) == expected


def test_price_against_vwap() -> None:
    assert rules.vwap_message(row(close=100.2)).key == "vwap_at"
    above, below = rules.vwap_message(row(close=101.2)), rules.vwap_message(row(close=99.2))
    assert (above.key, above.values) == ("vwap_above", {"pct": "1.00", "points": "1.0"}) and below.key == "vwap_below"


@pytest.mark.parametrize("value, key", [(70, "rsi_very_high"), (69.9, "rsi_high"), (55, "rsi_high"),
                                        (54.9, "rsi_middle"), (45.1, "rsi_middle"), (45, "rsi_low"),
                                        (30.1, "rsi_low"), (30, "rsi_very_low")])
def test_momentum(value, key) -> None:
    assert rules.rsi_message(value).key == key


@pytest.mark.parametrize("changes, key", [
    ({"volume": 2100.0}, "volume_high_buyers"), ({"volume": 2100.0, "close": 99.0}, "volume_high_sellers"),
    ({"volume": 2100.0, "close": 100.0}, "volume_high_even"), ({"volume": 1000.0}, "volume_normal"),
    ({"volume": 500.0}, "volume_low"), ({"volume_avg": float("nan")}, "volume_none")])
def test_volume(changes, key) -> None:
    assert rules.volume_messages(row(**changes), None)[0].key == key


def test_volume_sentence_as_asked_and_units() -> None:
    buyers = rules.volume_messages(row(volume=2100.0), None)
    assert say(buyers[0]) == ("Volume is 2.1x the average: many traders are active and buyers are stronger right "
                              "now.")
    assert say(buyers[0], "hi").startswith("Volume average se 2.1 guna hai: abhi")
    assert say(buyers[1]) == "This candle: 2,100 shares. Average of 20 candles: 1,000."
    futures = rules.volume_messages(row(volume=20150.0, volume_avg=13000.0), 65)
    assert "20,150 quantity (310 lots of 65)" in say(futures[1])


def test_day_range_time_and_expiry() -> None:
    assert say(rules.range_message(101.0, 105.0, 99.0)) == (
        "Price is 4.0 points below the day high (105.00) and 2.0 points above the day low (99.00).")
    close = time(15, 15)
    assert [rules.time_message(at(*t), WINDOW, close).key for t in ((9, 25), (9, 30), (14, 0), (14, 5))] == [
        "time_before", "time_open", "time_open", "time_after"]
    assert rules.expiry_message(DEC15, None, True).key == "expiry_today"
    assert rules.expiry_message(DEC15, DEC15, False).key == "expiry_today"
    assert rules.expiry_message(DEC15, date(2026, 12, 22), False).values == {"expiry": "22 Dec", "days": 7}
    assert rules.expiry_message(DEC15, None, False) is None


def test_snapshot_before_the_indicators_are_ready() -> None:
    assert keys(rules.snapshot(row(rsi=float("nan")), NO_CROSS, 1, 1, CFG, None)) == ["warming_up"]


# ---------------------------------------------------------------- bias

@pytest.mark.parametrize("changes, kind", [
    ({}, "up"), ({"ema_fast": 99, "close": 99, "rsi": 40}, "down"), ({"rsi": 50}, "none"), ({"close": 99}, "none"),
    ({"ema_fast": 99}, "none"), ({"vwap": float("nan")}, "none")])
def test_bias_needs_all_three_signs(changes, kind) -> None:
    assert rules.bias(row(**changes)) == kind
    for language in ("en", "hi"):
        assert say(rules.bias_reason(row(**changes)), language)


# ---------------------------------------------------------------- checklist: every condition, both ways

CROSS_OK = {"LONG": dict(cross_up=True, above_vwap=True, rsi_long_ok=True, volume_ok=True),
            "SHORT": dict(cross_down=True, below_vwap=True, rsi_short_ok=True, volume_ok=True)}
C4_OK = {"LONG": dict(trend_up=True, pullback=True, resume_up=True, above_vwap=True, rsi_ok=True, volume_ok=True),
         "SHORT": dict(trend_down=True, pullback=True, resume_down=True, below_vwap=True, short_rsi_ok=True,
                       volume_ok=True)}
NAMES = ("cross", "vwap", "rsi", "volume")
C4_NAMES = ("trend", "pullback", "resume", "vwap", "rsi", "volume")


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_cross_checklist_every_condition(side) -> None:
    blank = {k: False for group in CROSS_OK.values() for k in group}
    good = rules.cross_checks(row(), pd.Series({**blank, **CROSS_OK[side]}), side, CFG, WINDOW)
    assert [c.name for c in good] == [*NAMES, "window"] and rules.complete(good)
    for flag, name in zip(CROSS_OK[side], NAMES):
        checks = rules.cross_checks(row(), pd.Series({**blank, **CROSS_OK[side], flag: False}), side, CFG, WINDOW)
        assert [c.name for c in checks if not c.ok] == [name]
        missing = next(c for c in checks if not c.ok).text
        assert missing.key == f"{name}_missing" and say(missing) != say(missing, "hi")


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_c4_checklist_every_condition(side) -> None:
    blank = {k: False for group in C4_OK.values() for k in group}
    previous = row(high=105.0, low=95.0)
    good = rules.continuation_checks(row(), previous, pd.Series({**blank, **C4_OK[side]}), side, C4, WINDOW)
    assert [c.name for c in good] == [*C4_NAMES, "window"] and rules.complete(good)
    for flag, name in zip(C4_OK[side], C4_NAMES):
        flags = pd.Series({**blank, **C4_OK[side], flag: False})
        checks = rules.continuation_checks(row(), previous, flags, side, C4, WINDOW)
        assert [c.name for c in checks if not c.ok] == [name]
        missing = next(c for c in checks if not c.ok).text
        assert missing.key == f"{name}_missing" and say(missing) != say(missing, "hi")
        if name == "resume":
            assert missing.values["level"] == ("105.00" if side == "LONG" else "95.00")


def test_missing_volume_sentence_as_asked() -> None:
    flags = pd.Series({k: False for group in CROSS_OK.values() for k in group})
    volume = next(c for c in rules.cross_checks(row(volume=1200.0), flags, "LONG", CFG, WINDOW) if c.name == "volume")
    assert say(volume.text, "hi") == "Signal ke liye volume 1.5x chahiye, abhi 1.2x hai"
    assert say(volume.text) == "The signal needs volume 1.5x, now it is 1.2x"
    assert rules.ratio_texts(1.498, 1.5) == ("1.498", "1.500")  # never "needs 1.5x, now 1.5x"


def test_window_cooldown_and_leg() -> None:
    assert [rules.window_check(at(*t), WINDOW).ok for t in ((9, 25), (9, 30), (14, 0), (14, 5))] == [
        False, True, True, False]
    until = at(10, 30)
    assert not rules.cooldown_check(until, at(10, 25), 3).ok and rules.cooldown_check(until, until, 3).ok
    assert rules.cooldown_check(None, until, 3).ok
    assert rules.leg_check(False).ok and rules.leg_check(True).text.key == "leg_missing"


def test_which_side_is_shown() -> None:
    def checks(*oks):
        return [rules.Check("x", ok, msg("leg_ok")) for ok in oks]

    assert rules.pick_side(checks(True, False), checks(True, True), "up") == "SHORT"  # a complete setup wins
    assert rules.pick_side(checks(True, False), checks(False, False), "down") == "SHORT"  # then the bias
    assert rules.pick_side(checks(False, False), checks(True, False), "none") == "SHORT"  # then most conditions
    assert rules.pick_side(checks(True, False), checks(True, False), "none") == "LONG"


# ---------------------------------------------------------------- honesty

def test_honesty_box_messages() -> None:
    few = rules.record_messages(5, 40.0, -812.5, -162.5, 1, False, 30)
    assert keys(few) == ["record", "record_excluded", "not_proven"]
    assert say(few[0]) == ("5 paper trades, 40% won, net P&L Rs -812.50, average per trade (expectancy) Rs -162.50.")
    assert say(few[2]) == "Fewer than 30 trades = not proven. Not advice."
    assert keys(rules.record_messages(0, None, 0, None, 0, True, 30)) == ["record_none", "experiment", "not_proven"]
    assert keys(rules.record_messages(30, 50.0, 1.0, 1.0, 0, False, 30)) == ["record", "enough_trades"]


# ---------------------------------------------------------------- with real candles

@pytest.fixture
def settings() -> Settings:
    return Settings(_env_file=None, **FAKE_SECRETS, options_c2_enabled=True)


@pytest.fixture
def repos(db) -> Repositories:
    r = Repositories.from_db(db)
    r.candles.upsert_dataframe(FUT, stored_candles())
    beat(r, at(12, 30))
    return r


def beat(repos: Repositories, when, atm: float = 25950.0, **extra) -> None:
    status = {"future": FUT, "expiry": "2026-12-22", "atm": atm, "stopped": None, **extra}
    repos.system_state.set(HEARTBEAT_KEY, {"at": when, **{f"track_{t}": status for t in VIEW_TRACKS}})


def add_premium(repos: Repositories, symbol: str, when, price: float) -> None:
    repos.candles.upsert_many([Candle(symbol=symbol, timestamp=when, open=price, high=price, low=price, close=price,
                                      volume=65, interval="ONE_MINUTE")])


def trade(track: str, entry, minutes: int = 10, net: float = -300.0, **extra) -> PaperTrade:
    return PaperTrade(**{**dict(
        symbol=CE, direction="LONG", quantity=65, entry_order_id="E", exit_order_id="X", entry_time=entry,
        entry_price=200.0, exit_time=entry + timedelta(minutes=minutes), exit_price=196.0, exit_reason="STOP_LOSS",
        stop_loss=0.0, target=0.0, gross_pnl=net + 70, charges=70.0, net_pnl=net, track=track), **extra})


def view(data, track: str):
    return next(v for v in data.tracks if v.track == track)


@pytest.mark.parametrize("day", [date(2026, 12, d) for d in (9, 10, 11, 14, 15)])
def test_checklists_agree_with_the_strategies_on_every_candle(repos, settings, day) -> None:
    """A complete candle checklist (without the waiting / leg limits) = the strategy's own signal."""
    data = explain(repos, settings, at(15, 45, day=day), day)
    assert len(data.timeline) >= 70
    candles = fix_stored_lots(FUT, stored_candles())
    both_sides = EmaVwapRsiConfig.from_settings(settings).model_copy(update={"allow_short": True})
    strategies = {OPTIONS_TRACK: EmaVwapRsiStrategy(both_sides),
                  OPTIONS_C4_TRACK: TrendContinuationStrategy(TrendContinuationConfig.from_settings(settings))}
    for track, strategy in strategies.items():
        wanted = {ensure_utc(s.timestamp) + timedelta(minutes=5): s.side for s in strategy.generate_signals(FUT, candles)
                  if at(9, 15, day=day) <= s.timestamp and at(9, 30, day=day) <= ensure_utc(s.timestamp)
                  + timedelta(minutes=5) <= at(14, 0, day=day)}
        found = {r.end: "LONG" if m.values["side"] == "CALL" else "SHORT" for r in data.timeline for m in r.messages
                 if m.key == "line_setup" and m.values["track"] == track}
        assert found == wanted


def test_no_look_ahead(db, repos, settings) -> None:
    """The explanation of 12:30 is the same with or without the candles that came later."""
    now = at(12, 31)
    full = explain(repos, settings, now, DEC15)
    db["candles"].delete_many({"timestamp": {"$gte": at(12, 30)}})
    assert explain(repos, settings, now, DEC15) == full
    evening = explain(repos, settings, at(20, 0), DEC15)
    assert evening.timeline == full.timeline  # and an earlier line never changes afterwards
    assert full.timeline[0].end == at(12, 30)


def test_a_forming_candle_is_never_used(repos, settings) -> None:
    assert explain(repos, settings, at(12, 29, 59), DEC15).timeline[0].end == at(12, 25)
    assert explain(repos, settings, at(12, 30), DEC15).timeline[0].end == at(12, 30)


def test_timeline_of_a_past_day_is_complete_and_has_both_languages(repos, settings) -> None:
    data = explain(repos, settings, at(20, 0), DEC15)
    ends = [r.end for r in data.timeline]
    assert ends == sorted(ends, reverse=True) and ends[-1] == at(9, 20)
    for line in data.timeline:
        assert all(say(m, "en") and say(m, "hi") for m in line.messages)
    assert {"options_c", "options_c4"} == {m.values["track"] for m in data.timeline[0].messages if "track" in m.values}


def test_complete_c4_setup_names_option_stop_target_and_maximum_loss(repos, settings) -> None:
    add_premium(repos, CE, at(12, 28), 200.0)
    data = explain(repos, settings, at(12, 30, 10), DEC15)  # real c4 CALL signal of the 12:25 candle
    c4 = view(data, OPTIONS_C4_TRACK)
    assert data.bias == "up" and c4.setup and c4.side == "LONG"
    assert c4.option == "NIFTY 22 DEC 25950 CE · NFO"
    assert keys(c4.plan) == ["option_pick", "strike_note", "atr_stop", "candle_stop", "hard_cap", "risk_r",
                             "no_target", "breakeven", "time_exit_r", "max_loss"]
    plan = {m.key: m.values for m in c4.plan}
    assert plan["option_pick"]["premium"] == "200.00" and plan["option_pick"]["time"] == "12:29"
    assert plan["hard_cap"] == {"level": "176.92", "rupees": "1,500"}
    total = float(plan["max_loss"]["total"].replace(",", ""))
    assert total > 1500 + 50  # stop + charges + slippage
    c = view(data, OPTIONS_TRACK)
    assert not c.setup and keys(c.plan) == ["would_look_at"]
    for language in ("en", "hi"):
        assert all(say(m, language) for m in c4.plan)


def test_complete_put_setup(repos, settings) -> None:
    day = date(2026, 12, 14)
    beat(repos, at(12, 5, day=day), atm=26100.0)
    add_premium(repos, "NIFTY22DEC2626100PE", at(12, 3, day=day), 180.0)
    data = explain(repos, settings, at(12, 5, 5, day=day), day)
    c4 = view(data, OPTIONS_C4_TRACK)
    assert c4.setup and c4.side == "SHORT" and c4.option == "NIFTY 22 DEC 26100 PE · NFO"
    stop = next(m for m in c4.plan if m.key == "candle_stop")
    assert say(stop).startswith("Or a 5-min close above the signal candle's high")


def test_complete_cross_setup_for_c_c2_and_c3(repos, settings) -> None:
    """9 Dec, 14:35 candle: the only full cross signal (entry window made longer for this test)."""
    day = date(2026, 12, 9)
    late = settings.model_copy(update={"options_entry_end_time": time(14, 55)})
    beat(repos, at(14, 40, day=day))
    add_premium(repos, CE, at(14, 38, day=day), 200.0)
    data = explain(repos, late, at(14, 40, 5, day=day), day)
    assert keys(view(data, OPTIONS_TRACK).plan) == ["option_pick", "strike_note", "c_stop", "c_target", "time_exit",
                                                    "max_loss"]
    plan = {m.key: m.values for m in view(data, OPTIONS_TRACK).plan}
    assert (plan["c_stop"]["stop"], plan["c_target"]["target"]) == ("196.15", "209.62")  # as the paper executor
    assert "atr_stop" in keys(view(data, OPTIONS_C2_TRACK).plan)
    assert keys(view(data, OPTIONS_C3_TRACK).plan)[2:] == ["c3_no_stop", "time_exit"]


def test_daily_loss_check_and_old_premium(repos, settings) -> None:
    add_premium(repos, CE, at(12, 28), 200.0)
    repos.paper_trades.insert(trade(OPTIONS_C4_TRACK, at(9, 40), net=-1_900.0))
    c4 = view(explain(repos, settings, at(12, 30, 10), DEC15), OPTIONS_C4_TRACK)
    assert keys(c4.plan)[-1] == "block_daily_loss"
    later = view(explain(repos, settings, at(12, 34, 59), DEC15), OPTIONS_C4_TRACK)
    assert "option_no_premium" in keys(later.plan)  # 5 minutes old: no numbers from an old price


def test_c4_waiting_time_and_trend_leg(repos, settings) -> None:
    repos.paper_trades.insert(trade(OPTIONS_C4_TRACK, at(12, 10), minutes=8))
    checks = {c.name: c for c in view(explain(repos, settings, at(12, 30, 10), DEC15), OPTIONS_C4_TRACK).checks}
    assert not checks["cooldown"].ok and checks["cooldown"].text.values["until"] == "12:35"
    assert not checks["leg"].ok


def test_blocks(repos, settings) -> None:
    repos.positions.upsert(Position(symbol=CE, quantity=65, avg_price=200.0, opened_at=at(11, 0),
                                    track=OPTIONS_C4_TRACK))
    for minute in (0, 20):
        repos.paper_trades.insert(trade(OPTIONS_C4_TRACK, at(10, minute)))
    beat(repos, at(12, 30), stopped="daily max loss")
    repos.system_state.set("kill_switch", True)
    data = explain(repos, settings, at(12, 30, 10), DEC15)
    assert keys(view(data, OPTIONS_C4_TRACK).blocks) == ["block_kill", "block_stopped", "block_position",
                                                         "block_max_trades"]
    off = settings.model_copy(update={"options_c4_enabled": False})
    assert "block_disabled" in keys(view(explain(repos, off, at(12, 30, 10), DEC15), OPTIONS_C4_TRACK).blocks)


def test_expiry_day_skip_mode(repos, settings) -> None:
    beat(repos, at(12, 30), expiry="2026-12-15")
    skip = settings.model_copy(update={"c4_expiry_day_mode": "skip"})
    data = explain(repos, skip, at(12, 30, 10), DEC15)
    assert "expiry_today" in keys(data.snapshot)
    assert "block_expiry" in keys(view(data, OPTIONS_C4_TRACK).blocks)


def test_old_heartbeat_or_no_strike_is_said_openly(repos, settings) -> None:
    beat(repos, at(15, 0, day=date(2026, 12, 14)))  # yesterday's strike must not be used
    data = explain(repos, settings, at(12, 30, 10), DEC15)
    assert all(keys(v.plan) == ["option_unknown"] and v.option is None for v in data.tracks)


def test_old_candles_give_a_warning(repos, settings) -> None:
    assert explain(repos, settings, at(12, 30, 10), DEC15).notes == []
    data = explain(repos, settings, at(15, 29, 50), DEC15)  # the last stored candle is older
    fresh = data.timeline[0].end >= at(15, 18)
    assert (keys(data.notes) == ["data_old"]) != fresh


def test_nothing_stored(db, settings) -> None:
    empty = Repositories.from_db(db)
    data = explain(empty, settings, at(12, 0), DEC15)
    assert keys(data.notes) == ["no_future"] and set(data.records) == set(VIEW_TRACKS)
    data = explain(empty, settings, at(12, 0), DEC15, "TCS")
    assert keys(data.notes) == ["no_candles"] and data.records[EQUITY_TRACK][0].key == "record_none"


def test_equity_view_buys_only_and_uses_shares(repos, settings) -> None:
    for i, day in enumerate((date(2026, 12, 11), date(2026, 12, 14), DEC15)):
        store_day(repos, "HCLTECH", day, seed=i, start_price=1525.0)
    data = explain(repos, settings, at(12, 30, 10), DEC15, "HCLTECH")
    assert [v.track for v in data.tracks] == [EQUITY_TRACK] and data.tracks[0].side == "LONG"
    assert "volume_units_shares" in keys(data.snapshot) and "expiry_today" not in keys(data.snapshot)
    from autotrade.panel.explainer_data import _equity_plan
    plan = _equity_plan(settings, "HCLTECH", 1000.0)
    assert "stop Rs 994.00 (-0.6%), target Rs 1,012.00 (+1.2%)" in say(plan[0])


def test_records_are_per_track(repos, settings) -> None:
    repos.paper_trades.insert(trade(OPTIONS_TRACK, at(10, 0), net=500.0))
    data = explain(repos, settings, at(12, 30), DEC15)
    assert data.records[OPTIONS_TRACK][0].values["trades"] == 1
    assert data.records[OPTIONS_C4_TRACK][0].key == "record_none"


def test_option_names() -> None:
    assert option_symbol(date(2026, 12, 22), 25950.0, "SHORT") == "NIFTY22DEC2625950PE"
    assert option_symbol(date(2026, 12, 22), 100000.0, "LONG") == "NIFTY22DEC26100000CE"


# ---------------------------------------------------------------- the page

@pytest.fixture
def open_page(monkeypatch, tmp_path, repos, settings):
    from autotrade.panel import context as panel_context
    from tests.panel_fakes import make_context
    from tests.test_control_panel_app import run_app

    add_premium(repos, CE, at(12, 28), 200.0)
    ctx = make_context(settings, repos, tmp_path / "logs", now=at(12, 30, 10))
    monkeypatch.setattr(panel_context, "get_context", lambda: ctx)
    return lambda: (run_app("Market Explainer", authed=True), ctx)


def page_text(at_) -> str:
    return "\n".join([m.value for m in [*at_.markdown, *at_.subheader]] + [c.value for c in at_.caption]
                     + [b.value for group in (at_.success, at_.error, at_.info, at_.warning) for b in group])


def test_page_in_both_languages_has_no_order_buttons_or_links(open_page, monkeypatch) -> None:
    page, ctx = open_page()
    text = page_text(page)
    assert not page.error
    for part in ("Signal chart: NIFTY 29 DEC FUT · NFO", "Option: NIFTY 22 DEC 25950 CE · NFO", "BULLISH",
                 "SETUP COMPLETE", "Fewer than 30 trades = not proven. Not advice.", "✓", "✗", "Planned maximum loss"):
        assert part in text, part
    assert [b.label for b in page.main.button] == [] and "http" not in text and "](" not in text
    page.radio(key="explainer_language").set_value("hi").run()
    assert not page.exception and not page.error
    text = page_text(page)
    assert "Yeh advice nahi hai" in text and "SETUP POORA" in text and "Abhi kya ho raha hai" in text
    assert "/device/language" in "".join(str(h.proto) for h in page.get("html"))
    assert ctx.bot.calls == []
    monkeypatch.setattr(explainer_page, "cookie", lambda name: "hi")
    again, _ = open_page()
    assert again.radio(key="explainer_language").value == "hi"  # remembered on this device


def test_explainer_never_writes_calls_ai_or_the_broker() -> None:
    for name in ("explainer_text", "explainer_rules", "explainer_plan", "explainer_data", "explainer_page"):
        source = (ROOT / "autotrade" / "panel" / f"{name}.py").read_text(encoding="utf-8")
        assert not re.search(r"\.(insert|upsert|update_\w+|delete_\w+|set)\(", source), name
        imports = " ".join(re.findall(r"^(?:from|import) .*", source, re.M)).lower()
        for bad in ("broker", "requests", "urllib", "openai", "anthropic", "http"):
            assert bad not in imports, (name, bad)


def test_checklists_shown_side_by_side_are_c_and_c4() -> None:
    assert CHECKLIST_TRACKS == (OPTIONS_TRACK, OPTIONS_C4_TRACK)
