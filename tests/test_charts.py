"""Charts page data (panel/chart_data.py, chart_figure.py) and the option-candle recorder
(options/option_candles.py). mongomock only; nothing talks to a broker."""

from __future__ import annotations

from datetime import date, datetime, timedelta

import numpy as np
import pandas as pd
import pytest

from autotrade.config import Settings
from autotrade.db.models import (EQUITY_TRACK, OPTIONS_C2_TRACK, OPTIONS_C3_TRACK, OPTIONS_TRACK, Candle,
                                 PaperTrade, Position, Signal)
from autotrade.db.repositories import Repositories
from autotrade.indicators.technicals import add_indicators
from autotrade.options.c2_rules import build_plan
from autotrade.options.option_candles import OptionCandleRecorder
from autotrade.panel.chart_data import (WARMUP_CANDLES, build_chart, c2_stop_lines, day_activity, load_candles,
                                        option_symbols, position_lines, signal_markers, strategy_config,
                                        trade_lines, trade_markers, trade_rows, unrealised_pnl, with_indicators)
from autotrade.panel.chart_figure import build_figure
from autotrade.timeutils import ensure_utc
from tests.conftest import FAKE_SECRETS
from tests.live_fakes import ist, quote

DAY = date(2026, 12, 10)
PREV = date(2026, 12, 9)
STOCK = "RELIANCE"
FUT = "NIFTY30DEC26FUT"
OPT = "NIFTY15DEC2626000CE"


@pytest.fixture
def repos(db) -> Repositories:
    return Repositories.from_db(db)


@pytest.fixture
def settings() -> Settings:
    return Settings(_env_file=None, **FAKE_SECRETS)


def store_day(repos: Repositories, symbol: str, day: date, seed: int, interval: str = "FIVE_MINUTE",
              minutes: int = 5, start_price: float = 1500.0) -> None:
    rng = np.random.default_rng(seed)
    price = start_price
    candles = []
    for i in range(375 // minutes):
        at = ist(9, 15, day=day) + timedelta(minutes=minutes * i)
        move = rng.normal(0, 2)
        o, c = price, price + move
        candles.append(Candle(symbol=symbol, timestamp=at, open=o, high=max(o, c) + 1, low=min(o, c) - 1, close=c,
                              volume=int(rng.integers(1_000, 10_000)), interval=interval))
        price = c
    repos.candles.upsert_many(candles)


@pytest.fixture
def stored(repos):
    for i, day in enumerate((date(2026, 12, 7), date(2026, 12, 8), PREV, DAY)):
        store_day(repos, STOCK, day, seed=i)
    return repos


# ---------------------------------------------------------------- candles + indicators

def test_load_candles_is_one_day_plus_warmup(stored):
    frame = load_candles(stored, STOCK, DAY)
    start = ensure_utc(ist(0, 0, day=DAY))
    assert (frame["timestamp"] >= start).sum() == 75
    assert (frame["timestamp"] < start).sum() == WARMUP_CANDLES
    assert frame["timestamp"].is_monotonic_increasing
    assert load_candles(stored, STOCK, date(2026, 12, 11)).empty  # nothing stored: no warm-up either


def test_indicators_only_show_the_chosen_day(stored, settings):
    ind = with_indicators(load_candles(stored, STOCK, DAY), strategy_config(settings), DAY)
    assert len(ind) == 75
    assert ind["ema_slow"].notna().all() and ind["rsi"].notna().all() and ind["vwap"].notna().all()
    assert (ind["volume_threshold"] == 1.5 * ind["volume_avg"]).all()


def test_no_look_ahead(stored, settings):
    """The value on every candle is what it was when that candle closed: computing on a
    history that ENDS at that candle gives exactly the same numbers."""
    cfg = strategy_config(settings)
    candles = load_candles(stored, STOCK, DAY)
    full = with_indicators(candles, cfg)
    for end in (WARMUP_CANDLES + 1, WARMUP_CANDLES + 20, WARMUP_CANDLES + 50, len(candles) - 1):
        cut = with_indicators(candles.iloc[: end + 1].copy(), cfg)
        for col in ("ema_fast", "ema_slow", "vwap", "rsi", "volume_avg", "cross_up", "volume_ok"):
            assert cut[col].iloc[-1] == full[col].iloc[end] or (
                pd.isna(cut[col].iloc[-1]) and pd.isna(full[col].iloc[end])), (col, end)


def test_matches_the_strategy_on_its_full_history(stored, settings):
    """With the 2-day warm-up the chart's EMA / RSI equal the strategy's (whole history) values."""
    cfg = strategy_config(settings)
    everything = stored.candles.find_dataframe(STOCK, ist(0, 0, day=date(2026, 12, 7)), ist(23, 0, day=DAY))
    reference = add_indicators(everything, cfg.ema_fast, cfg.ema_slow, cfg.rsi_period, cfg.volume_avg_period)
    reference = reference[reference["timestamp"] >= ensure_utc(ist(0, 0, day=DAY))].reset_index(drop=True)
    chart = with_indicators(load_candles(stored, STOCK, DAY), cfg, DAY)
    for col in ("ema_fast", "ema_slow", "vwap", "rsi"):
        assert np.allclose(chart[col], reference[col], atol=1e-3), col


# ---------------------------------------------------------------- markers

def make_signal(outcome: str, minute: int, **extra) -> Signal:
    return Signal(symbol=STOCK, timestamp=ist(10, minute, day=DAY), strategy="ema_vwap_rsi", side="LONG",
                  price=1510.5, reason="EMA cross up, close 0.4% above VWAP, RSI 61, volume 2.1x",
                  indicators={"ema_fast": 1509.1, "ema_slow": 1508.7, "rsi": 61.2, "volume_ratio": 2.1},
                  outcome=outcome, track=EQUITY_TRACK, **extra)


def test_signal_and_skipped_markers():
    markers = signal_markers([make_signal("ENTERED", 0, entered_symbol=STOCK),
                              make_signal("SKIPPED", 5, skip_code="MAX_POSITIONS",
                                          skip_reason="3 positions already open")])
    entered, skipped = markers
    assert entered.kind == "SIGNAL" and skipped.kind == "SKIPPED"
    assert entered.at == ensure_utc(ist(10, 0, day=DAY)) and entered.price == 1510.5
    assert "EMA cross up" in entered.text and "RSI: 61.20" in entered.text and "EMA fast: 1,509.10" in entered.text
    assert "Skip reason: 3 positions already open" in skipped.text


def equity_trade(**kw) -> PaperTrade:
    base = dict(symbol=STOCK, direction="LONG", quantity=4, entry_order_id="E1", exit_order_id="X1",
                entry_time=ist(10, 5, 2, day=DAY), entry_price=1511.0, exit_time=ist(10, 47, day=DAY),
                exit_price=1520.0, exit_reason="TARGET", stop_loss=1502.0, target=1529.0, gross_pnl=36.0,
                charges=4.2, net_pnl=31.8, track=EQUITY_TRACK)
    return PaperTrade(**{**base, **kw})


def test_entry_exit_markers_and_stop_target_lines():
    t = equity_trade()
    entry, exit_ = trade_markers(t)
    assert (entry.kind, entry.price, entry.at) == ("ENTRY", 1511.0, t.entry_time)
    assert exit_.kind == "EXIT" and "TARGET" in exit_.text and "Net P&L Rs 31.80" in exit_.text
    stop, target = trade_lines(t)
    assert stop.kind == "STOP" and stop.points == [(t.entry_time, 1502.0), (t.exit_time, 1502.0)]
    assert target.kind == "TARGET" and target.points == [(t.entry_time, 1529.0), (t.exit_time, 1529.0)]
    assert not stop.stepped and stop.panel == "price"


def test_options_markers_go_on_both_panels_and_c3_has_no_lines():
    t = equity_trade(symbol=OPT, quantity=65, entry_price=200.0, exit_price=190.0, track=OPTIONS_C3_TRACK,
                     stop_loss=0.0, target=0.0, exit_reason="OPPOSITE_CROSS",
                     details={"entry": {"future": 26010.5}, "exit": {"future": 25990.0}})
    markers = trade_markers(t, options=True)
    premium = [m for m in markers if m.panel == "premium"]
    futures = [m for m in markers if m.panel == "price"]
    assert [m.price for m in premium] == [200.0, 190.0]
    assert [m.price for m in futures] == [26010.5, 25990.0]
    assert trade_lines(t, options=True) == []  # options_c3: no stop-loss, no target by design


def test_options_c_lines_on_premium_panel():
    t = equity_trade(symbol=OPT, quantity=65, entry_price=200.0, track=OPTIONS_TRACK, stop_loss=196.15,
                     target=209.62)
    assert {line.panel for line in trade_lines(t, options=True)} == {"premium"}


# ---------------------------------------------------------------- options_c2 stepped stop

def c2_plan() -> tuple[dict, datetime, datetime, datetime]:
    entry = ensure_utc(ist(10, 5, 3, day=DAY))
    plan = build_plan(option_type="CE", quantity=65, entry_price=200.0, entry_time=entry, atr_value=40.0,
                      atr_candles=14, atr_mult=1.0, min_points=25, max_points=60, futures_entry=26000.0,
                      futures_source="tick", candle=(ensure_utc(ist(10, 0, day=DAY)), 25950.0, 26010.0),
                      risk=(1000.0, "atr", None), hard_cap=1500.0, breakeven_at_r=1.0, breakeven_charges=80.0,
                      trail_lock_pct=50.0, time_stop_min=45, time_stop_min_r=0.5)
    t1, t2 = entry + timedelta(minutes=6), entry + timedelta(minutes=14)
    assert plan.see_premium(216.0, t1) == ["BREAKEVEN", "TRAIL"]
    assert plan.see_premium(230.0, t2) == ["TRAIL"]
    return plan.model_dump(mode="json"), entry, t1, t2


def test_c2_stop_is_a_stepped_line_through_every_move():
    plan, entry, t1, t2 = c2_plan()
    exit_at = t2 + timedelta(minutes=5)
    lines = {line.kind: line for line in c2_stop_lines(plan, exit_at)}
    steps = lines["STOP_STEPS"]
    assert steps.stepped and steps.panel == "premium"
    assert [at for at, _ in steps.points] == [entry, t1, t1, t2, exit_at]
    levels = [v for _, v in steps.points]
    assert levels[0] == pytest.approx(200 - 1500 / 65, abs=0.01)  # hard cap
    assert levels[1] == pytest.approx(201.24, abs=0.01)  # breakeven + charges
    assert levels[2:] == [208.0, 215.0, 215.0]  # trail: 50% of peak gain, held to the exit
    fut = lines["FUTURES_STOP"]
    assert fut.panel == "price" and fut.points == [(entry, 25960.0), (t1, 25960.0)]  # ends at breakeven
    assert lines["CANDLE_STOP"].points[0] == (entry, 25950.0)


def test_c2_trade_uses_the_plan_not_the_zero_stop():
    plan, entry, _t1, t2 = c2_plan()
    t = equity_trade(symbol=OPT, quantity=65, entry_price=200.0, entry_time=entry, exit_time=t2 + timedelta(minutes=1),
                     track=OPTIONS_C2_TRACK, stop_loss=0.0, target=0.0, details={"plan": plan})
    kinds = [line.kind for line in trade_lines(t, options=True)]
    assert kinds == ["STOP_STEPS", "FUTURES_STOP", "CANDLE_STOP"]


def test_c2_stop_before_any_move_is_only_the_hard_cap():
    plan, entry, t1, _ = c2_plan()
    steps = [line for line in c2_stop_lines(plan, t1 - timedelta(seconds=1), live=True) if line.kind == "STOP_STEPS"][0]
    assert len(steps.points) == 2 and steps.live and steps.points[0][1] == steps.points[1][1]


# ---------------------------------------------------------------- open positions (live mode)

def test_open_position_lines_end_now_and_unrealised_pnl():
    pos = Position(symbol=STOCK, quantity=4, avg_price=1511.0, stop_loss=1502.0, target=1529.0, last_price=1515.5,
                   opened_at=ist(10, 5, day=DAY), track=EQUITY_TRACK)
    now = ensure_utc(ist(10, 30, day=DAY))
    stop, target = position_lines(pos, now)
    assert stop.live and stop.points[-1] == (now, 1502.0) and target.points[-1] == (now, 1529.0)
    assert unrealised_pnl(pos) == 18.0
    short = pos.model_copy(update={"quantity": -4})
    assert unrealised_pnl(short) == -18.0
    assert unrealised_pnl(pos.model_copy(update={"last_price": None})) is None


# ---------------------------------------------------------------- one day of a track

def test_day_activity_is_one_track_one_day(repos):
    repos.paper_trades.insert(equity_trade())
    repos.paper_trades.insert(equity_trade(exit_time=ist(10, 47, day=PREV), entry_time=ist(10, 5, day=PREV)))
    repos.paper_trades.insert(equity_trade(symbol=OPT, track=OPTIONS_TRACK))
    repos.signals.insert(make_signal("ENTERED", 0))
    repos.positions.upsert(Position(symbol="TCS", quantity=2, avg_price=3000.0, opened_at=ist(11, 0, day=DAY)))
    activity = day_activity(repos, EQUITY_TRACK, DAY)
    assert [t.symbol for t in activity.trades] == [STOCK]
    assert [s.symbol for s in activity.signals] == [STOCK]
    rows = trade_rows(activity)
    assert [(r.status, r.symbol) for r in rows] == [("CLOSED", STOCK), ("OPEN", "TCS")]
    assert rows[0].as_dict()["Entry"] == "10:05" and rows[0].pnl == 31.8
    assert [t.symbol for t in day_activity(repos, OPTIONS_TRACK, DAY).trades] == [OPT]


def test_build_equity_chart(stored, settings):
    stored.paper_trades.insert(equity_trade())
    stored.signals.insert(make_signal("ENTERED", 0))
    stored.signals.insert(make_signal("SKIPPED", 30, skip_reason="outside the entry window"))
    data = build_chart(stored, settings, EQUITY_TRACK, STOCK, DAY)
    assert len(data.candles) == 75 and data.premium is None
    assert sorted(m.kind for m in data.markers) == ["ENTRY", "EXIT", "SIGNAL", "SKIPPED"]
    assert [line.kind for line in data.lines] == ["ENTRY", "EXIT", "STOP", "TARGET"]
    assert data.rsi_band == (55.0, 70.0) and data.rsi_band_short is None
    fig = build_figure(data)
    names = [t.name for t in fig.data]
    assert {"EMA 9", "EMA 21", "VWAP", "Signal", "Skipped signal", "Entry", "Exit", "Stop-loss", "Target"} <= set(names)
    assert len(fig.layout.shapes) == 1  # the RSI band


def test_options_chart_without_premium_candles_shows_points_and_a_note(repos, settings):
    store_day(repos, FUT, DAY, seed=5, start_price=26000.0)
    plan, entry, _t1, t2 = c2_plan()
    repos.paper_trades.insert(equity_trade(symbol=OPT, quantity=65, entry_price=200.0, entry_time=entry,
                                           exit_time=t2 + timedelta(minutes=1), exit_price=214.0,
                                           track=OPTIONS_C2_TRACK, stop_loss=0.0, target=0.0,
                                           details={"plan": plan, "entry": {"future": 26000.0}}))
    activity = day_activity(repos, OPTIONS_C2_TRACK, DAY)
    assert option_symbols(activity) == [OPT]
    data = build_chart(repos, settings, OPTIONS_C2_TRACK, FUT, DAY, option_symbol=OPT, activity=activity)
    assert data.premium is not None and data.premium.empty
    assert any("No premium candles" in n and "entry and exit points" in n for n in data.notes)
    assert {m.panel for m in data.markers if m.kind == "ENTRY"} == {"premium", "price"}
    assert data.rsi_band_short == (30.0, 45.0)
    fig = build_figure(data)
    assert any(t.line.shape == "hv" for t in fig.data if t.type == "scatter" and t.mode == "lines")


def test_options_chart_with_premium_candles(repos, settings):
    store_day(repos, FUT, DAY, seed=5, start_price=26000.0)
    store_day(repos, OPT, DAY, seed=6, interval="ONE_MINUTE", minutes=1, start_price=200.0)
    data = build_chart(repos, settings, OPTIONS_TRACK, FUT, DAY, interval="ONE_MINUTE", option_symbol=OPT)
    assert len(data.premium) == 375 and not data.notes
    assert len(data.candles) == 75  # the futures (signal) panel stays on 5-min candles
    assert sum(t.type == "candlestick" for t in build_figure(data).data) == 2


def test_futures_symbol_without_signals_that_day(repos):
    from autotrade.engine.live_session import HEARTBEAT_KEY
    from autotrade.panel.chart_data import futures_symbol

    assert futures_symbol(repos, day_activity(repos, OPTIONS_TRACK, DAY)) is None
    repos.system_state.set(HEARTBEAT_KEY, {"track_options_c": {"future": FUT}})
    assert futures_symbol(repos, day_activity(repos, OPTIONS_TRACK, DAY)) == FUT
    old = Signal(symbol="NIFTY25NOV26FUT", timestamp=ist(10, 0, day=PREV), strategy="ema_vwap_rsi", side="LONG",
                 price=26000.0, reason="x", track=OPTIONS_TRACK)
    repos.signals.insert(old)
    store_day(repos, FUT, DAY, seed=5, start_price=26000.0)
    # the older signal's contract has no candles that day: the heartbeat's (with candles) wins
    assert futures_symbol(repos, day_activity(repos, OPTIONS_TRACK, DAY)) == FUT


# ---------------------------------------------------------------- option candle recorder

def fo(token: str, price: float, cum: int, at: datetime) -> dict:
    return {**quote(token, price, cum, at, mode=3), "exchange_type": 2}


def make_recorder(written: list, up: list | None = None, **kw) -> OptionCandleRecorder:
    state = up if up is not None else [True]
    return OptionCandleRecorder({"111": OPT}, lambda batch: written.extend(batch), db_available=lambda: state[0], **kw)


def test_recorder_builds_1_and_5_minute_candles_from_option_ticks():
    written: list[Candle] = []
    rec = make_recorder(written)
    rec.on_messages([fo("111", 200.0, 50_000, ist(10, 0, 5, day=DAY)),
                     fo("111", 204.0, 50_650, ist(10, 0, 40, day=DAY)),
                     fo("111", 199.0, 51_300, ist(10, 1, 10, day=DAY)),
                     {**fo("111", 999.0, 1, ist(10, 1, 20, day=DAY)), "exchange_type": 1},  # an NSE stock token
                     fo("222", 999.0, 1, ist(10, 1, 20, day=DAY)),  # not an option of the universe
                     fo("111", 201.0, 52_000, ist(10, 4, 50, day=DAY))])
    rec.step(ist(10, 2, 5, day=DAY))
    assert rec.flush() == 2 and rec.ticks == 4
    first, second = sorted(written, key=lambda c: c.timestamp)
    assert first.interval == "ONE_MINUTE" and (first.open, first.high, first.low, first.close) == (200, 204, 200, 204)
    assert first.volume == 650  # counted from the first tick, never the whole day's volume
    assert second.close == 199.0
    rec.step(ist(10, 5, 5, day=DAY))
    rec.flush()
    five = [c for c in written if c.interval == "FIVE_MINUTE"]
    assert len(five) == 1 and (five[0].open, five[0].high, five[0].low, five[0].close) == (200, 204, 199, 201)
    assert five[0].volume == 2000


def test_recorder_drops_candles_while_mongodb_is_down(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    written: list[Candle] = []
    up = [False]
    rec = make_recorder(written, up)
    rec.on_messages([fo("111", 200.0, 100, ist(10, 0, 5, day=DAY))])
    rec.step(ist(10, 6, 0, day=DAY))
    assert rec.flush() == 0 and written == [] and rec.dropped == 2
    assert not list(tmp_path.rglob("unsaved_db_writes*"))  # never added to the unsaved-writes file
    up[0] = True
    rec.on_messages([fo("111", 201.0, 200, ist(10, 7, 5, day=DAY))])
    rec.step(ist(10, 8, 5, day=DAY))
    assert rec.flush() == 1 and rec.dropped == 2


def test_recorder_write_errors_are_dropped_not_raised():
    def broken(_batch):
        raise RuntimeError("SSL handshake failed")
    rec = OptionCandleRecorder({"111": OPT}, broken)
    rec.on_messages([fo("111", 200.0, 100, ist(10, 0, 5, day=DAY))])
    rec.step(ist(10, 6, 0, day=DAY))
    assert rec.flush() == 0 and rec.dropped == 2


def test_recorder_queue_is_bounded_and_batched():
    written: list[list[Candle]] = []
    rec = OptionCandleRecorder({str(i): f"OPT{i}" for i in range(10)}, lambda b: written.append(list(b)),
                               max_queue=5, batch_size=2)
    rec.on_messages([fo(str(i), 100.0 + i, 10, ist(10, 0, 5, day=DAY)) for i in range(10)])
    rec.step(ist(10, 1, 5, day=DAY))  # 10 one-minute candles, only 5 fit
    assert rec.queue.qsize() == 5 and rec.dropped == 5
    assert rec.flush() == 5 and [len(b) for b in written] == [2, 2, 1]


def test_recorder_never_raises_on_bad_messages():
    rec = make_recorder([])
    rec.on_messages([None, "junk", {"exchange_type": 2, "token": "111"}])  # type: ignore[list-item]
    rec.step(ist(10, 0, day=DAY))
    assert rec.ticks == 0


def test_recorder_background_thread_writes_and_stops():
    written: list[Candle] = []
    rec = make_recorder(written, flush_every=0.05)
    rec.start()
    rec.on_messages([fo("111", 200.0, 100, ist(10, 0, 5, day=DAY))])
    rec.step(ist(10, 6, 0, day=DAY))
    rec.stop()
    assert len(written) == 2


def test_live_session_feeds_tick_listeners(db):
    from tests.test_live_session import make_session

    class Listener:
        def __init__(self):
            self.messages, self.steps = 0, 0

        def on_messages(self, messages, now):
            self.messages += len(messages)

        def step(self, now):
            self.steps += 1

    listener = Listener()
    session, _feed, _ = make_session(Repositories.from_db(db), ist(10, 0), tick_listeners=[listener])
    session.handle_messages([fo("111", 200.0, 1, ist(10, 0, 1))], ist(10, 0, 1))
    session.handle_messages([], ist(10, 0, 2))
    session.step(ist(10, 0, 3))
    assert listener.messages == 1 and listener.steps == 1


# ---------------------------------------------------------------- the page (Streamlit AppTest)

def test_charts_page_renders_and_opens_a_clicked_trade(monkeypatch, tmp_path, db, settings):
    import autotrade.config
    from autotrade.panel import context as panel_context
    from tests.panel_fakes import fill, make_context
    from tests.test_control_panel_app import all_text, run_app

    monkeypatch.setattr(autotrade.config, "SETTINGS_FILE", tmp_path / "settings.json")
    repos = fill(Repositories.from_db(db))  # 10 Dec 2026: two options_c trades, an equity signal
    store_day(repos, FUT, DAY, seed=5, start_price=26000.0)
    ctx = make_context(settings, repos, tmp_path / "logs")
    monkeypatch.setattr(panel_context, "get_context", lambda: ctx)

    at = run_app("Charts", authed=True)
    assert "Trades today" in all_text(at) and not at.exception
    at.selectbox(key="chart_track").set_value(OPTIONS_TRACK).run()
    assert not at.exception, at.exception
    text = all_text(at)
    assert "NIFTY 15 DEC 26000 CE" in text and "NIFTY 15 DEC 25950 PE" in text
    assert "No premium candles stored for NIFTY 15 DEC 26000 CE" in text
    assert at.selectbox(key="chart_symbol").value == "NIFTY15DEC2626000CE"
    at.selectbox(key="chart_symbol").set_value("NIFTY15DEC2625950PE").run()
    assert not at.exception and "No premium candles stored for NIFTY 15 DEC 25950 PE" in all_text(at)
    at.radio(key="chart_zoom").set_value("Day").run()
    at.toggle(key="chart_legend").set_value(True).run()
    assert not at.exception and not at.error
    assert ctx.bot.calls == []  # read-only: no control action of any kind
