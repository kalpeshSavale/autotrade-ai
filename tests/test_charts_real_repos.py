"""Charts data builders against the REAL repository classes (Repositories.from_db on
mongomock), for every track and three kinds of day:

* 2026-12-11 shape: signals (entered and skipped), closed trades with SL / target
  (options_c2: its stop moves; options_c3: none), futures / stock candles;
* a day with signals but no trades;
* an empty day (today before the market opens): "No data for this date yet".

14 Dec 2026: the Charts page failed with "find_between() got an unexpected keyword
argument 'limit'" because the running panel still had the OLD repository code in
memory (panel/code_freshness.py now detects that). These tests make sure every
repository call of the chart code matches the real classes.
"""

from __future__ import annotations

import os
import types
from datetime import date, timedelta

import numpy as np
import pytest

from autotrade.config import Settings
from autotrade.db.models import (EQUITY_TRACK, OPTIONS_C2_TRACK, OPTIONS_C3_TRACK, OPTIONS_C4_TRACK, OPTIONS_TRACK,
                                 Candle, PaperTrade, Position, Signal)
from autotrade.db.repositories import Repositories
from autotrade.options.c2_rules import build_plan
from autotrade.panel import code_freshness
from autotrade.panel.chart_data import NO_DATA, TRACKS, charts_for_day
from autotrade.panel.chart_figure import build_figure
from autotrade.timeutils import ensure_utc
from tests.conftest import FAKE_SECRETS
from tests.live_fakes import ist

TRADE_DAY = date(2026, 12, 11)  # trades
SIGNAL_DAY = date(2026, 12, 10)  # signals, no trades
EMPTY_DAY = date(2026, 12, 14)  # today, before the open
FUT = "NIFTY30DEC26FUT"
CE, PE = "NIFTY16DEC2625900CE", "NIFTY16DEC2625850PE"
UNIVERSE = ["BEL", "LT", "POWERGRID", "RELIANCE"]


@pytest.fixture
def settings() -> Settings:
    return Settings(_env_file=None, **FAKE_SECRETS)


def candles(repos: Repositories, symbol: str, day: date, price: float, seed: int, interval: str = "FIVE_MINUTE",
            minutes: int = 5) -> None:
    rng = np.random.default_rng(seed)
    rows = []
    for i in range(375 // minutes):
        o = price
        price += rng.normal(0, price * 0.001)
        rows.append(Candle(symbol=symbol, timestamp=ist(9, 15, day=day) + timedelta(minutes=minutes * i), open=o,
                           high=max(o, price) * 1.0005, low=min(o, price) * 0.9995, close=price,
                           volume=int(rng.integers(1000, 9000)), interval=interval))
    repos.candles.upsert_many(rows)


def signal(symbol: str, day: date, hour: int, minute: int, track: str, outcome: str, side: str = "LONG",
           **extra) -> Signal:
    return Signal(symbol=symbol, timestamp=ist(hour, minute, day=day), strategy="ema_vwap_rsi", side=side,
                  price=100.0, reason="EMA cross up, close 0.3% above VWAP, RSI 60, volume 1.9x",
                  indicators={"ema_fast": 100.1, "ema_slow": 99.9, "rsi": 60.0}, outcome=outcome, track=track,
                  **extra)


def trade(symbol: str, track: str, day: date, hour: int, minute: int, buy: float, sell: float, reason: str,
          stop: float, target: float, qty: int = 65, **details) -> PaperTrade:
    at = ist(hour, minute, 5, day=day)
    gross = round((sell - buy) * qty, 2)
    return PaperTrade(symbol=symbol, direction="LONG", quantity=qty, entry_order_id=f"E-{track}-{symbol}",
                      exit_order_id=f"X-{track}-{symbol}", entry_time=at, entry_price=buy,
                      exit_time=at + timedelta(minutes=17), exit_price=sell, exit_reason=reason, stop_loss=stop,
                      target=target, gross_pnl=gross, charges=70.0, net_pnl=round(gross - 70.0, 2), track=track,
                      details=details)


def c2_plan(day: date) -> dict:
    entry = ensure_utc(ist(11, 5, 5, day=day))
    plan = build_plan(option_type="CE", quantity=65, entry_price=180.0, entry_time=entry, atr_value=35.0,
                      atr_candles=14, atr_mult=1.0, min_points=25, max_points=60, futures_entry=25930.0,
                      futures_source="tick", candle=(ensure_utc(ist(11, 0, day=day)), 25890.0, 25935.0),
                      risk=(900.0, "atr", None), hard_cap=1500.0, breakeven_at_r=1.0, breakeven_charges=75.0,
                      trail_lock_pct=50.0, time_stop_min=45, time_stop_min_r=0.5)
    plan.see_premium(195.0, entry + timedelta(minutes=5))
    plan.see_premium(201.0, entry + timedelta(minutes=9))
    return plan.model_dump(mode="json")


@pytest.fixture
def repos(db) -> Repositories:
    """A database shaped like 11 Dec 2026 (+ a signals-only 10 Dec), written with the REAL repositories."""
    r = Repositories.from_db(db)
    for day in (date(2026, 12, 9), SIGNAL_DAY, TRADE_DAY):
        candles(r, FUT, day, 25900.0, seed=day.day)
        for i, stock in enumerate(("BEL", "LT", "POWERGRID")):
            candles(r, stock, day, (410.0, 4000.0, 300.0)[i], seed=day.day * 10 + i)
    # --- 11 Dec: equity_a (BEL stop-loss, LT target, POWERGRID skipped)
    r.signals.insert(signal("BEL", TRADE_DAY, 10, 0, EQUITY_TRACK, "ENTERED", entered_symbol="BEL"))
    r.signals.insert(signal("LT", TRADE_DAY, 10, 30, EQUITY_TRACK, "ENTERED", entered_symbol="LT"))
    r.signals.insert(signal("POWERGRID", TRADE_DAY, 11, 0, EQUITY_TRACK, "SKIPPED", skip_code="MAX_POSITIONS",
                            skip_reason="3 positions already open"))
    r.paper_trades.insert(trade("BEL", EQUITY_TRACK, TRADE_DAY, 10, 5, 410.0, 407.5, "STOP_LOSS", 407.54, 414.92,
                                qty=16))
    r.paper_trades.insert(trade("LT", EQUITY_TRACK, TRADE_DAY, 10, 35, 4000.0, 4048.0, "TARGET", 3976.0, 4048.0,
                                qty=1))
    # --- 11 Dec: options tracks, all from the same futures signals
    for track in (OPTIONS_TRACK, OPTIONS_C2_TRACK, OPTIONS_C3_TRACK, OPTIONS_C4_TRACK):
        r.signals.insert(signal(FUT, TRADE_DAY, 11, 0, track, "ENTERED", entered_symbol=CE))
        r.signals.insert(signal(FUT, TRADE_DAY, 13, 15, track, "SKIPPED", side="SHORT", skip_code="DAILY_LIMIT",
                                skip_reason="daily max loss reached"))
    snaps = {"entry": {"future": 25930.0}, "exit": {"future": 25890.0}}
    r.paper_trades.insert(trade(CE, OPTIONS_TRACK, TRADE_DAY, 11, 5, 180.0, 176.15, "STOP_LOSS", 176.15, 189.62,
                                **snaps))
    for track in (OPTIONS_C2_TRACK, OPTIONS_C4_TRACK):
        r.paper_trades.insert(trade(CE, track, TRADE_DAY, 11, 5, 180.0, 186.9, "TRAIL_STOP", 0.0, 0.0,
                                    plan=c2_plan(TRADE_DAY), **snaps))
    r.paper_trades.insert(trade(CE, OPTIONS_C3_TRACK, TRADE_DAY, 11, 5, 180.0, 171.0, "OPPOSITE_CROSS", 0.0, 0.0,
                                **snaps))
    r.paper_trades.insert(trade(PE, OPTIONS_C3_TRACK, TRADE_DAY, 13, 20, 150.0, 158.0, "TIME_STOP", 0.0, 0.0))
    candles(r, CE, TRADE_DAY, 180.0, seed=99, interval="ONE_MINUTE", minutes=1)
    # --- 10 Dec: signals only
    r.signals.insert(signal("BEL", SIGNAL_DAY, 14, 50, EQUITY_TRACK, "SKIPPED", skip_code="TIME_WINDOW",
                            skip_reason="outside the entry window"))
    for track in (OPTIONS_TRACK, OPTIONS_C2_TRACK, OPTIONS_C3_TRACK, OPTIONS_C4_TRACK):
        r.signals.insert(signal(FUT, SIGNAL_DAY, 14, 10, track, "SKIPPED", skip_code="TIME_WINDOW",
                                skip_reason="after 14:00"))
    return r


EXPECTED_TRADES = {  # (charts, entries, exits, SL lines, target lines) on 11 Dec
    EQUITY_TRACK: (3, 2, 2, 2, 2),  # BEL, LT (trades) + POWERGRID (skipped signal)
    OPTIONS_TRACK: (1, 2, 2, 1, 1),  # entry/exit on the premium AND the futures panel
    OPTIONS_C2_TRACK: (1, 2, 2, 3, 0),  # stepped stop + futures ATR stop + candle stop, no target
    OPTIONS_C4_TRACK: (1, 2, 2, 3, 0),  # the same stop lines as options_c2
    OPTIONS_C3_TRACK: (2, 3, 3, 0, 0),  # no stop-loss, no target by design (PE trade has no futures snapshot)
}


@pytest.mark.parametrize("track", TRACKS)
def test_day_with_trades(repos, settings, track):
    charts = charts_for_day(repos, settings, track, TRADE_DAY, universe=UNIVERSE)
    count, entries, exits, sl, target = EXPECTED_TRADES[track]
    assert len(charts) == count
    totals = {k: sum(c.counts()[k] for c in charts) for k in charts[0].counts()}
    assert (totals["entries"], totals["exits"], totals["sl_lines"], totals["target_lines"]) == (entries, exits, sl,
                                                                                                 target)
    assert all(not c.no_data and len(c.candles) == 75 for c in charts)
    assert totals["signals"] >= 1
    if track == EQUITY_TRACK:
        assert [c.symbol for c in charts] == ["BEL", "LT", "POWERGRID"]
        assert totals["skipped"] == 1
    else:
        assert totals["skipped"] == len(charts)  # the 13:15 skipped SHORT signal on every chart
        assert all(c.symbol == FUT for c in charts)
    for chart in charts:
        build_figure(chart)  # the figure builds too


def test_equity_skipped_signal_is_on_its_own_chart(repos, settings):
    from autotrade.panel.chart_data import build_chart
    chart = build_chart(repos, settings, EQUITY_TRACK, "POWERGRID", TRADE_DAY)
    assert chart.counts()["skipped"] == 1 and chart.counts()["entries"] == 0
    assert any("3 positions already open" in m.text for m in chart.markers)


def test_options_premium_candles_used_when_stored(repos, settings):
    from autotrade.panel.chart_data import build_chart
    chart = build_chart(repos, settings, OPTIONS_TRACK, FUT, TRADE_DAY, interval="ONE_MINUTE", option_symbol=CE)
    assert chart.counts()["premium_candles"] == 375 and not chart.notes


@pytest.mark.parametrize("track", TRACKS)
def test_day_with_signals_but_no_trades(repos, settings, track):
    charts = charts_for_day(repos, settings, track, SIGNAL_DAY, universe=UNIVERSE)
    assert len(charts) == 1
    c = charts[0].counts()
    assert not charts[0].no_data
    assert c["skipped"] == 1 and c["entries"] == 0 and c["exits"] == 0 and c["sl_lines"] == 0
    assert c["candles"] == 75
    build_figure(charts[0])


@pytest.mark.parametrize("track", TRACKS)
def test_empty_day_says_no_data_yet(repos, settings, track):
    charts = charts_for_day(repos, settings, track, EMPTY_DAY, universe=UNIVERSE)
    assert len(charts) == 1
    assert charts[0].no_data and charts[0].notes == [NO_DATA]


@pytest.mark.parametrize("track", TRACKS)
def test_empty_database(db, settings, track):
    charts = charts_for_day(Repositories.from_db(db), settings, track, EMPTY_DAY)
    assert charts[0].no_data


def test_open_position_on_the_chart(repos, settings):
    repos.positions.upsert(Position(symbol="BEL", quantity=16, avg_price=411.0, stop_loss=408.5, target=416.0,
                                    last_price=412.0, opened_at=ist(14, 0, day=TRADE_DAY)))
    chart = [c for c in charts_for_day(repos, settings, EQUITY_TRACK, TRADE_DAY, now=ist(14, 30, day=TRADE_DAY))
             if c.symbol == "BEL"][0]
    assert chart.open_pnl == {"BEL": 16.0}
    assert [line.kind for line in chart.lines if line.live] == ["ENTRY", "STOP", "TARGET"]


# ---------------------------------------------------------------- the page on an empty day

@pytest.mark.parametrize("track", TRACKS)
def test_page_empty_day_is_friendly(monkeypatch, tmp_path, db, settings, track):
    import autotrade.config
    from autotrade.panel import context as panel_context
    from tests.panel_fakes import make_context
    from tests.test_control_panel_app import all_text, run_app

    monkeypatch.setattr(autotrade.config, "SETTINGS_FILE", tmp_path / "settings.json")
    ctx = make_context(settings, Repositories.from_db(db), tmp_path / "logs", now=ist(8, 30, day=EMPTY_DAY))
    monkeypatch.setattr(panel_context, "get_context", lambda: ctx)
    at = run_app("Charts", authed=True)
    at.selectbox(key="chart_track").set_value(track).run()
    assert not at.exception, at.exception
    text = all_text(at)
    assert "No data for this date yet" in text
    assert "could not be built" not in text and not at.error


# ---------------------------------------------------------------- the smoke script

def test_check_charts_script_prints_counts(repos, settings):
    from scripts.check_charts import check

    lines: list[str] = []
    assert check(repos, settings, list(TRACKS), TRADE_DAY, say=lines.append) == 0
    text = "\n".join(lines)
    assert "[options_c2] 2026-12-11" in text
    assert f"{FUT} / {CE}: candles 75, premium candles 0, signals 1 (+1 skipped), entries 2, exits 2, SL lines 3, " \
           "target lines 0" in text
    assert "BEL: candles 75, signals 1 (+0 skipped), entries 1, exits 1, SL lines 1, target lines 1" in text
    lines.clear()
    assert check(repos, settings, [OPTIONS_TRACK], EMPTY_DAY, say=lines.append) == 0
    assert "No data for this date yet." in "\n".join(lines)


def test_check_charts_script_reports_an_error_without_secrets(repos, settings, monkeypatch):
    import scripts.check_charts as script

    def broken(*_a, **_k):
        raise TypeError(f"find_between() got an unexpected keyword argument 'limit' {FAKE_SECRETS['mongodb_uri']}")
    monkeypatch.setattr(script, "charts_for_day", broken)
    lines: list[str] = []
    assert script.check(repos, settings, [OPTIONS_TRACK, EQUITY_TRACK], TRADE_DAY, say=lines.append) == 2
    text = "\n".join(lines)
    assert "ERROR: TypeError: find_between() got an unexpected keyword argument 'limit'" in text
    assert "fake-db-password" not in text


# ---------------------------------------------------------------- old code still in memory

def test_stale_module_is_detected(tmp_path, monkeypatch):
    source = tmp_path / "repo_market.py"
    source.write_text("x = 1\n", encoding="utf-8")
    module = types.ModuleType("autotrade.fake_repo")
    module.__file__ = str(source)
    modules = {"autotrade.fake_repo": module, "streamlit": types.ModuleType("streamlit")}
    monkeypatch.setattr(code_freshness, "_SEEN", {})
    assert code_freshness.stale_modules(modules) == []  # loaded now: fresh
    assert code_freshness.stale_modules(modules) == []
    later = os.stat(source).st_mtime + 60
    os.utime(source, (later, later))  # the file was updated while the panel kept running
    assert code_freshness.stale_modules(modules) == ["autotrade.fake_repo"]  # (outside the project: name)
    assert "Restart the control panel" in code_freshness.restart_hint(["autotrade/db/repo_market.py"])
    fresh = types.ModuleType("autotrade.fake_repo")
    fresh.__file__ = str(source)
    assert code_freshness.stale_modules({"autotrade.fake_repo": fresh}) == []  # re-imported: fresh again
