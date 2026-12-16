"""Chart clarity: names, price tags, fill vs market, hover texts, zoom and the trades table.
The example is HCLTECH on 15 Dec 2026: entry and exit in the same 10:55 candle."""

from __future__ import annotations

from datetime import date, timedelta

import pandas as pd
import pytest

from autotrade.config import Settings
from autotrade.db.models import EQUITY_TRACK, OPTIONS_C4_TRACK, OPTIONS_TRACK, Candle, PaperTrade, Position, Signal
from autotrade.db.repositories import Repositories
from autotrade.panel import charts_page
from autotrade.panel.chart_data import build_chart, day_activity, trade_rows
from autotrade.panel.chart_figure import build_figure, ist as wall, panel_titles
from autotrade.panel.chart_tags import TAG_HEIGHT, Tag, spread
from autotrade.panel.chart_trades import OUTSIDE, make_fill, stretched, visible_window
from autotrade.panel.instrument_names import contract_name, exchange_of, expiry_of, full_name
from autotrade.timeutils import ensure_utc
from tests.conftest import FAKE_SECRETS
from tests.live_fakes import ist
from tests.test_charts import c2_plan, store_day

DAY = date(2026, 12, 15)
STOCK = "HCLTECH"
FUT, CE = "NIFTY29DEC26FUT", "NIFTY22DEC2625950CE"


def at(hour: int, minute: int, second: int = 0):
    return ensure_utc(ist(hour, minute, second, day=DAY))


def hcl_trade(**changes) -> PaperTrade:
    base = dict(symbol=STOCK, direction="LONG", quantity=6, entry_order_id="E", exit_order_id="X", signal_id="SIG-1",
                entry_time=at(10, 55, 2), entry_price=1532.32, planned_entry_price=1524.70,
                exit_time=at(10, 57, 40), exit_price=1515.38, planned_exit_price=1523.00, exit_reason="STOP_LOSS",
                stop_loss=1523.13, target=1550.71, gross_pnl=-101.64, charges=9.0, net_pnl=-110.64,
                slippage_cost=91.44, track=EQUITY_TRACK)
    return PaperTrade(**{**base, **changes})


@pytest.fixture
def repos(db) -> Repositories:
    r = Repositories.from_db(db)
    for i, day in enumerate((date(2026, 12, 11), date(2026, 12, 14), DAY)):
        store_day(r, STOCK, day, seed=i, start_price=1525.0)
    r.candles.upsert_many([Candle(symbol=STOCK, timestamp=at(10, 55), open=1524.7, high=1526.0, low=1522.0,
                                  close=1523.5, volume=9000)])
    r.signals.insert(Signal(signal_id="SIG-1", symbol=STOCK, timestamp=at(10, 50), strategy="ema_vwap_rsi",
                            side="LONG", price=1524.5, reason="EMA cross up", outcome="ENTERED",
                            indicators={"rsi": 61.0}, track=EQUITY_TRACK))
    return r


@pytest.fixture
def settings() -> Settings:
    return Settings(_env_file=None, **FAKE_SECRETS)


# ---------------------------------------------------------------- names

def test_instrument_names() -> None:
    assert full_name(FUT) == "NIFTY 29 DEC FUT · NFO"
    assert full_name("NIFTY22DEC2625950PE") == "NIFTY 22 DEC 25950 PE · NFO"
    assert full_name(STOCK) == "HCLTECH · NSE"
    assert contract_name("M&M") == "M&M" and exchange_of("BAJAJ-AUTO") == "NSE"
    assert expiry_of(CE) == date(2026, 12, 22) and expiry_of(FUT) == date(2026, 12, 29) and expiry_of(STOCK) is None


def test_titles_name_symbol_exchange_timeframe_and_date(repos, settings) -> None:
    assert panel_titles(build_chart(repos, settings, EQUITY_TRACK, STOCK, DAY))[0] == "HCLTECH · NSE · 5 min · 15 Dec"
    data = build_chart(repos, settings, OPTIONS_TRACK, FUT, DAY, interval="ONE_MINUTE", option_symbol=CE)
    assert panel_titles(data) == ("NIFTY 29 DEC FUT · NFO · 5 min · 15 Dec (signal source)",
                                  "NIFTY 22 DEC 25950 CE · NFO · 1 min · 15 Dec")
    assert "NIFTY 22 DEC 25950 CE · NFO · 1 min · 15 Dec" in [a.text for a in build_figure(data).layout.annotations]


# ---------------------------------------------------------------- price tags and lines

def test_entry_stop_target_exit_have_tags_on_the_right_axis(repos, settings) -> None:
    repos.paper_trades.insert(hcl_trade())
    fig = build_figure(build_chart(repos, settings, EQUITY_TRACK, STOCK, DAY), zoom="1h")
    tags = {a.text: a for a in fig.layout.annotations if a.xanchor == "right"}
    assert set(tags) == {"Entry 1532.32", "SL 1523.13", "Target 1550.71", "Exit 1515.38 STOP_LOSS"}
    assert all(a.x == 1 and a.xref == "paper" for a in tags.values()) and fig.layout.yaxis.side == "right"
    low, high = fig.layout.yaxis.range
    assert low < 1515.38 and high > 1550.71  # every line is inside the picture


def test_lines_are_at_least_six_candles_long_even_in_one_candle(repos, settings) -> None:
    trade = hcl_trade()
    repos.paper_trades.insert(trade)
    fig = build_figure(build_chart(repos, settings, EQUITY_TRACK, STOCK, DAY))
    for name in ("Entry price", "Exit price", "Stop-loss", "Target"):
        line = next(t for t in fig.data if t.name == name)
        assert line.x[-1] - line.x[0] >= timedelta(minutes=30)
    entry = next(t for t in fig.data if t.name == "Entry price")
    assert entry.x[0] == wall(trade.entry_time)


def test_stepped_stop_keeps_its_steps_and_is_only_made_longer() -> None:
    start = at(10, 0)
    steps = [(start, 180.0), (start + timedelta(minutes=2), 200.0), (start + timedelta(minutes=4), 205.0)]
    assert stretched(steps) == [*steps, (start + timedelta(minutes=30), 205.0)]
    long = [(start, 1.0), (start + timedelta(minutes=45), 1.0)]
    assert stretched(long) == long and stretched([]) == []


def test_tags_never_cover_each_other() -> None:
    tags = spread([Tag(100.0, "a", ""), Tag(100.1, "b", ""), Tag(90.0, "c", ""), Tag(90.0, "d", "")], 89.9, 110, 300)
    y = [(110 - t.price) / 20.1 * 300 - t.shift for t in tags]
    assert [t.text for t in tags][:2] == ["b", "a"] and y[-1] <= 300
    assert all(b - a >= TAG_HEIGHT - 0.2 for a, b in zip(y, y[1:]))


# ---------------------------------------------------------------- fill vs market

def test_fill_outside_the_candle_is_flagged_red(repos, settings) -> None:
    repos.paper_trades.insert(hcl_trade())
    data = build_chart(repos, settings, EQUITY_TRACK, STOCK, DAY)
    entry, exit_ = next(iter(data.fills.values()))
    assert (entry.low, entry.high, entry.outside, exit_.outside) == (1522.0, 1526.0, True, True)
    assert entry.slippage == pytest.approx(45.72) and entry.slippage_pct == pytest.approx(0.5, abs=0.001)
    assert exit_.slippage == pytest.approx(45.72)  # selling below the market costs money too
    assert "slippage Rs 45.72 (0.50%)" in entry.text() and "low 1,522.00, high 1,526.00" in entry.text()
    fig = build_figure(data)
    notes = [a for a in fig.layout.annotations if OUTSIDE in a.text]
    assert len(notes) == 2 and all(a.font.color == "#dc2626" for a in notes)


def test_fill_inside_the_candle_is_not_flagged(repos, settings) -> None:
    repos.paper_trades.insert(hcl_trade(entry_price=1525.46, exit_price=1522.24))
    data = build_chart(repos, settings, EQUITY_TRACK, STOCK, DAY)
    assert not any(f.outside for f in next(iter(data.fills.values())))
    assert not any(OUTSIDE in a.text for a in build_figure(data).layout.annotations)


def test_fill_without_candle_or_market_price_says_so() -> None:
    fill = make_fill("ENTRY", at(10, 55), 100.0, None, 5, True, pd.DataFrame(), "FIVE_MINUTE")
    assert not fill.outside and "no candle stored" in fill.text() and "slippage not recorded" in fill.text()
    short = make_fill("ENTRY", at(10, 55), 99.0, 100.0, 5, False, None, "FIVE_MINUTE")
    assert short.slippage == 5.0 and short.slippage_pct == 1.0  # a short sells first


def test_page_shows_the_warning_in_red(monkeypatch, repos, settings) -> None:
    repos.paper_trades.insert(hcl_trade())
    data = build_chart(repos, settings, EQUITY_TRACK, STOCK, DAY)
    shown: list[str] = []
    monkeypatch.setattr(charts_page.st, "markdown", shown.append)
    monkeypatch.setattr(charts_page.st, "caption", shown.append)
    charts_page.show_fills(data, data.focus(None))
    assert sum(t.startswith(":red[") and OUTSIDE in t for t in shown) == 2


# ---------------------------------------------------------------- hover

def test_every_marker_explains_itself(repos, settings) -> None:
    repos.paper_trades.insert(hcl_trade())
    data = build_chart(repos, settings, EQUITY_TRACK, STOCK, DAY)
    markers = {m.kind: m.text for m in data.markers}
    assert set(markers) == {"SIGNAL", "ENTRY", "EXIT"}
    for kind, parts in {"SIGNAL": ("10:50", "1,524.50", "EMA cross up", "RSI: 61", "-110.64"),
                        "ENTRY": ("10:55:02", "1,532.32", "Reason: EMA cross up", "RSI", "VWAP", "-110.64"),
                        "EXIT": ("10:57:40", "1,515.38", "STOP_LOSS", "RSI", "VWAP", "-110.64")}.items():
        for part in parts:
            assert part in markers[kind], (kind, part)
    assert "10:50 candle" in markers["ENTRY"]  # only the candle that had closed: no look-ahead


# ---------------------------------------------------------------- zoom, selected trade

def test_default_zoom_is_one_hour_around_the_trade(repos, settings) -> None:
    trade = hcl_trade()
    repos.paper_trades.insert(trade)
    later = hcl_trade(entry_time=at(13, 0), exit_time=at(13, 20))
    repos.paper_trades.insert(later)
    data = build_chart(repos, settings, EQUITY_TRACK, STOCK, DAY)
    first_key, later_key = f"trade:{trade.trade_id}", f"trade:{later.trade_id}"
    assert data.focus(None) == later_key and data.focus(first_key) == first_key and data.focus("gone") == later_key
    for zoom, minutes in (("30m", 30), ("1h", 60)):
        begin, end = build_figure(data, zoom=zoom, focus=first_key).layout.xaxis.range
        assert end - begin == timedelta(minutes=minutes)
        assert begin < wall(trade.entry_time) and wall(trade.exit_time) < end
    begin, end = build_figure(data, zoom="Day", focus=first_key).layout.xaxis.range
    assert begin <= wall(at(9, 15)) and end >= wall(at(15, 30))
    one, two = (build_figure(data, focus=k) for k in (first_key, later_key))
    assert one.layout.uirevision != two.layout.uirevision  # tapping another row really moves the chart


def test_long_trades_are_shown_completely_and_no_trade_uses_signal_or_last_hour() -> None:
    candles = pd.DataFrame({"timestamp": pd.date_range(at(9, 15), at(12, 0), freq="5min")})
    begin, end = visible_window("30m", at(10, 0), at(10, 45), candles)
    assert begin <= at(9, 50) and end >= at(10, 55)
    begin, end = visible_window("1h", None, None, candles, anchor=at(11, 0))
    assert (begin, end) == (at(10, 30), at(11, 30))
    assert visible_window("1h", None, None, candles) == (at(11, 5), at(12, 10))
    assert visible_window("Day", None, None, pd.DataFrame(), day=DAY) == (at(9, 10), at(15, 35))


def test_legend_can_be_hidden(repos, settings) -> None:
    data = build_chart(repos, settings, EQUITY_TRACK, STOCK, DAY)
    assert not build_figure(data, legend=False).layout.showlegend and build_figure(data).layout.showlegend


# ---------------------------------------------------------------- trades table

def test_trades_table_has_the_new_columns(repos) -> None:
    repos.paper_trades.insert(hcl_trade())
    row = trade_rows(day_activity(repos, EQUITY_TRACK, DAY))[0].as_dict()
    assert (row["SL"], row["Target"], row["Exchange"], row["Slippage (Rs)"], row["Held (min)"]) == (
        1523.13, 1550.71, "NSE", 91.44, 2.6)


def test_trades_table_for_options_c4_and_an_open_position(repos) -> None:
    plan, entry, _t1, t2 = c2_plan()
    repos.paper_trades.insert(hcl_trade(symbol=CE, quantity=65, entry_price=200.0, entry_time=at(11, 0),
                                        exit_time=at(11, 14), stop_loss=0.0, target=0.0, track=OPTIONS_C4_TRACK,
                                        details={"plan": plan}))
    row = trade_rows(day_activity(repos, OPTIONS_C4_TRACK, DAY))[0].as_dict()
    assert row["Symbol"] == "NIFTY 22 DEC 25950 CE" and row["Exchange"] == "NFO"
    assert row["SL"] == 215.0 and row["Target"] is None  # last trailing stop; no fixed target
    repos.positions.upsert(Position(symbol="TCS", quantity=2, avg_price=3001.5, stop_loss=2983.0, target=3038.0,
                                    opened_at=at(12, 0), details={"planned_entry_price": 3000.0}))
    row = trade_rows(day_activity(repos, EQUITY_TRACK, DAY), now=at(12, 30))[0].as_dict()
    assert (row["Held (min)"], row["Slippage (Rs)"], row["SL"]) == (30.0, 3.0, 2983.0)
