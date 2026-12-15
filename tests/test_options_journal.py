"""Options journal (Track C): market snapshots at signal / entry / exit, estimated IV,
each exit reason with fake ticks, loss attribution cases, and the options report."""

import importlib.util
from datetime import date, timedelta
from pathlib import Path

import pytest

from autotrade.config import Settings
from autotrade.db.models import OPTIONS_TRACK, PaperTrade
from autotrade.db.repositories import Repositories
from autotrade.journal.options_report import (COSTS, DIRECTION, IV_DROP, MIN_TRADES, NO_DATA, OTHER,
                                               TIME_DECAY, attribute_loss, build_options_report,
                                               format_options_report)
from autotrade.options.iv import bs_price, implied_vol, implied_vol_pct, years_to_expiry
from tests.live_fakes import DAY, ist
from tests.options_fakes import OptRig, fut_msg, index_msg, opt_msg, options_settings
from tests.test_options_track import LONG, SHORT, enter

ROOT = Path(__file__).resolve().parent.parent
EXPIRY = date(2026, 12, 15)  # nearest weekly expiry after 9 Dec 2026 in the fake scrip master
RATE = 6.5
SPOT = FUT = 24010.0
STRIKE = 24000.0


@pytest.fixture
def repos(db) -> Repositories:
    return Repositories.from_db(db)


def trades(repos) -> list[PaperTrade]:
    return repos.paper_trades.find_between(ist(0, 0), ist(23, 59), track=OPTIONS_TRACK)


def premium(kind: str, spot: float, at, iv_pct: float) -> float:
    return round(bs_price(kind, spot, STRIKE, years_to_expiry(at, EXPIRY), RATE / 100, iv_pct / 100), 2)


def scenario(rig: OptRig, start, *, side=LONG, exit_after=timedelta(minutes=15), exit_spot=SPOT,
             exit_future=FUT, entry_iv=15.0, exit_iv=15.0, exit_premium=None) -> PaperTrade:
    """Enter at the fill after the `start` candle (premium = Black-Scholes at entry_iv), move the
    futures/spot, then send one option tick `exit_after` later priced at exit_iv."""
    kind = "CE" if side[0] == "LONG" else "PE"
    fill_at = start + timedelta(minutes=5, seconds=2)
    p0 = premium(kind, SPOT, fill_at, entry_iv)
    contract = enter(rig, start, side, spot=SPOT, ltp=p0, bid=round(p0 - 0.2, 2), ask=round(p0 + 0.2, 2))
    t1 = fill_at + exit_after
    rig.volume += 1000
    rig.send(fut_msg(exit_future, t1 - timedelta(seconds=2), rig.volume))
    rig.send(index_msg(exit_spot, t1 - timedelta(seconds=1)))
    p1 = exit_premium if exit_premium is not None else premium(kind, exit_spot, t1, exit_iv)
    rig.send(opt_msg(contract.token, p1, t1, round(p1 - 0.2, 2), round(p1 + 0.2, 2)))
    closed = [t for t in trades(rig.repos) if t.entry_time == fill_at]
    assert len(closed) == 1, "the scenario should have closed the trade"
    return closed[0]


# ---------------------------------------------------------------- IV maths

def test_implied_vol_recovers_the_model_volatility() -> None:
    years = years_to_expiry(ist(10, 5), EXPIRY)
    assert 6.2 / 365 < years < 6.3 / 365  # 10:05 on 9 Dec to 15:30 on 15 Dec
    for kind in ("CE", "PE"):
        for vol in (0.08, 0.15, 0.4):
            price = bs_price(kind, SPOT, STRIKE, years, 0.065, vol)
            assert implied_vol(kind, price, SPOT, STRIKE, years, 0.065) == pytest.approx(vol, abs=1e-5)
    assert implied_vol_pct("CE", premium("CE", SPOT, ist(10, 5), 15.0), SPOT, STRIKE, ist(10, 5), EXPIRY,
                           RATE) == pytest.approx(15.0, abs=0.02)


def test_put_call_parity_and_impossible_prices() -> None:
    years = 5 / 365
    call = bs_price("CE", SPOT, STRIKE, years, 0.065, 0.15)
    put = bs_price("PE", SPOT, STRIKE, years, 0.065, 0.15)
    import math

    assert call - put == pytest.approx(SPOT - STRIKE * math.exp(-0.065 * years), abs=1e-6)
    assert implied_vol("CE", 5.0, 24500, 24000, years, 0.065) is None  # below intrinsic value
    assert implied_vol("CE", 100.0, SPOT, STRIKE, 0.0, 0.065) is None  # expired
    assert implied_vol("CE", None, SPOT, STRIKE, years, 0.065) is None


def test_risk_free_rate_is_configurable() -> None:
    assert Settings(_env_file=None).options_risk_free_rate_pct == 6.5
    assert Settings(_env_file=None, options_risk_free_rate_pct="7.1").options_risk_free_rate_pct == 7.1
    assert Settings(_env_file=None, options_risk_free_rate_pct="").options_risk_free_rate_pct == 6.5
    low = implied_vol_pct("CE", 150.0, SPOT, STRIKE, ist(10, 5), EXPIRY, 0.0)
    high = implied_vol_pct("CE", 150.0, SPOT, STRIKE, ist(10, 5), EXPIRY, 10.0)
    assert low != high


# ---------------------------------------------------------------- snapshots

def test_signal_snapshot_has_spot_and_futures(repos) -> None:
    rig = OptRig(repos)
    rig.send(index_msg(24033.0, ist(10, 4)))
    enter(rig, ist(10, 0))
    signal = repos.signals.find_between(ist(0, 0), ist(23, 59), track=OPTIONS_TRACK)[0]
    d = signal.details
    assert d["spot"] == 24033.0 and d["future_close"] == 24010.0 and d["future_last_tick"] == 24010.0
    assert d["atm_strike_at_signal"] == 24050 and d["option_type"] == "CE"
    assert 0 < d["spot_age_sec"] < 120


def test_entry_and_exit_snapshots_on_a_stop_loss(repos) -> None:
    rig = OptRig(repos)
    trade = scenario(rig, ist(10, 0), exit_spot=23860, exit_future=23860)
    assert trade.exit_reason == "STOP_LOSS"
    d = trade.details
    entry, exit_ = d["entry"], d["exit"]
    assert (d["strike"], d["option_type"], d["expiry"], d["lot_size"]) == (24000.0, "CE", "2026-12-15", 75)
    p0 = premium("CE", SPOT, ist(10, 5, 2), 15.0)
    assert entry["spot"] == SPOT and entry["future"] == FUT and entry["strike"] == 24000.0
    assert entry["premium_planned"] == p0 and entry["premium_fill"] == round(p0 + 0.2, 2)
    assert (entry["bid"], entry["ask"]) == (round(p0 - 0.2, 2), round(p0 + 0.2, 2))
    assert entry["spread"] == pytest.approx(0.4) and entry["mid"] == pytest.approx(p0)
    assert entry["spread_pct"] == pytest.approx(0.4 / p0 * 100, abs=0.001)
    assert entry["iv_estimated_pct"] == pytest.approx(15.0, abs=0.05) and entry["iv_price_used"] == "mid"
    assert entry["days_to_expiry"] == 6 and entry["time_to_expiry_hours"] == pytest.approx(149.42, abs=0.01)
    assert exit_["spot"] == 23860 and exit_["future"] == 23860
    assert exit_["premium_fill"] == exit_["bid"] and exit_["spread"] == pytest.approx(0.4)
    assert exit_["iv_estimated_pct"] == pytest.approx(15.0, abs=0.05)
    assert d["futures_move"] == -150.0 and d["futures_move_pct"] == pytest.approx(-150 / FUT * 100, abs=1e-4)
    assert d["spot_move"] == -150.0 and abs(d["iv_change_pct_points"]) < 0.1
    assert "ESTIMATED" in d["iv_model"]
    # premium MFE/MAE, slippage and time in trade are on the trade as before
    assert trade.worst_price == exit_["premium_planned"] and trade.mae_rupees > 0
    assert trade.slippage_cost == pytest.approx((0.2 + 0.2) * 75)
    assert trade.time_in_trade_sec == 15 * 60


def test_snapshot_without_market_depth_uses_ltp(repos) -> None:
    rig = OptRig(repos)
    c = enter(rig, ist(10, 0), ltp=150.0, bid=None, ask=None)
    rig.send(opt_msg(c.token, 140.0, ist(10, 10)))  # no depth: sells at LTP - slippage
    t = trades(repos)[0]
    assert t.details["entry"]["bid"] is None and t.details["entry"]["spread"] is None
    assert t.details["entry"]["iv_price_used"] == "ltp" and t.details["entry"]["iv_estimated_pct"] is not None
    assert t.details["exit"]["premium_planned"] == 140.0


def test_snapshot_survives_a_restart(repos) -> None:
    rig = OptRig(repos)
    c = enter(rig, ist(10, 0), ltp=150.0, bid=149.8, ask=150.2)
    again = OptRig(repos)  # brand-new track reloads the open position from MongoDB
    assert again.track.executor.position.entry_snapshot["premium_fill"] == 150.2
    again.send(index_msg(SPOT, ist(10, 9)))
    again.send(opt_msg(c.token, 140.0, ist(10, 10), 139.9, 140.1))
    t = trades(repos)[0]
    assert t.details["entry"]["premium_fill"] == 150.2 and t.excursion_partial is True


# ---------------------------------------------------------------- each exit reason

def test_exit_target(repos) -> None:
    t = scenario(OptRig(repos), ist(10, 0), exit_spot=24160, exit_future=24160)
    assert t.exit_reason == "TARGET" and t.details["futures_move"] == 150 and t.net_pnl > 0


def test_exit_time_stop(repos) -> None:
    t = scenario(OptRig(repos), ist(10, 0), exit_after=timedelta(minutes=45, seconds=1))
    assert t.exit_reason == "TIME_STOP" and t.time_in_trade_sec == 45 * 60 + 1
    assert t.details["exit"]["time_to_expiry_hours"] < t.details["entry"]["time_to_expiry_hours"]


def test_exit_opposite_cross(repos) -> None:
    rig = OptRig(repos)
    c = enter(rig, ist(10, 0))
    rig.track.strategy.script[ist(10, 10)] = (None, {"short_cross": True})
    rig.futures_candle(ist(10, 5), close=24000)
    rig.futures_candle(ist(10, 10), close=23990)
    rig.send(index_msg(23990, ist(10, 15, 5)))
    rig.send(opt_msg(c.token, 99.0, ist(10, 15, 6), 98.9, 99.1))
    t = trades(repos)[0]
    assert t.exit_reason == "OPPOSITE_CROSS"
    assert t.details["exit"]["future"] == 23990 and t.details["futures_move"] == -20
    assert t.details["exit"]["spot"] == 23990


def test_exit_square_off_at_1515(repos) -> None:
    rig = OptRig(repos, settings=options_settings(options_time_stop_min=120))
    c = enter(rig, ist(13, 50))  # fills 13:55:02, time stop would be 15:55
    rig.send(opt_msg(c.token, 101.0, ist(15, 15, 1), 100.9, 101.1))
    t = trades(repos)[0]
    assert t.exit_reason == "SQUARE_OFF" and t.exit_time == ist(15, 15, 1)
    assert t.details["exit"]["days_to_expiry"] == 6 and t.details["exit"]["bid"] == 100.9


def test_put_records_pe_and_direction(repos) -> None:
    t = scenario(OptRig(repos), ist(10, 0), side=SHORT, exit_spot=24160, exit_future=24160)
    assert t.exit_reason == "STOP_LOSS" and t.details["option_type"] == "PE"
    assert attribute_loss(t) == DIRECTION


# ---------------------------------------------------------------- loss attribution (fake ticks)

def test_attribution_direction_wrong(repos) -> None:
    t = scenario(OptRig(repos), ist(10, 0), exit_spot=23860, exit_future=23860)  # CE, futures -0.62%
    assert t.net_pnl < 0 and attribute_loss(t) == DIRECTION


def test_attribution_iv_drop(repos) -> None:
    t = scenario(OptRig(repos), ist(10, 0), exit_iv=12.0)  # futures flat, IV 15% -> 12%
    assert t.exit_reason == "STOP_LOSS"
    assert t.details["iv_change_pct_points"] == pytest.approx(-3.0, abs=0.1)
    assert attribute_loss(t) == IV_DROP


def test_attribution_time_decay(repos) -> None:
    t = scenario(OptRig(repos), ist(10, 0), exit_after=timedelta(minutes=45, seconds=1))  # flat, same IV
    assert t.exit_reason == "TIME_STOP" and t.gross_pnl < 0
    assert abs(t.details["futures_move_pct"]) <= 0.1 and abs(t.details["iv_change_pct_points"]) < 1
    assert attribute_loss(t) == TIME_DECAY


def test_attribution_costs(repos) -> None:
    p0 = premium("CE", SPOT, ist(10, 5, 2), 15.0)
    t = scenario(OptRig(repos), ist(10, 0), exit_after=timedelta(minutes=45, seconds=1),
                 exit_premium=round(p0 + 0.6, 2))  # premium up a little, sold at bid above our ask
    assert t.gross_pnl > 0 and t.net_pnl < 0 and attribute_loss(t) == COSTS


def test_attribution_other(repos) -> None:
    # futures up 0.3% (in favour of the CALL), spot flat, IV unchanged, premium decayed
    t = scenario(OptRig(repos), ist(10, 0), exit_after=timedelta(minutes=45, seconds=1), exit_future=24082)
    assert t.net_pnl < 0 and t.details["futures_move_pct"] > 0.1 and attribute_loss(t) == OTHER


def test_attribution_without_data_and_boundaries() -> None:
    base = dict(symbol="X", direction="LONG", quantity=75, entry_order_id="a", exit_order_id="b",
                entry_time=ist(10, 5), entry_price=100, exit_time=ist(10, 20), exit_price=96, exit_reason="STOP_LOSS",
                stop_loss=96.6, target=108, gross_pnl=-300, charges=40, net_pnl=-340, track=OPTIONS_TRACK)
    assert attribute_loss(PaperTrade(**base, details={"option_type": "CE"})) == NO_DATA  # older trade
    flat = {"option_type": "CE", "futures_move_pct": -0.1, "iv_change_pct_points": -0.99}
    assert attribute_loss(PaperTrade(**base, details=flat)) == TIME_DECAY  # exactly on the flat band
    assert attribute_loss(PaperTrade(**base, details={**flat, "iv_change_pct_points": -1.0})) == IV_DROP
    assert attribute_loss(PaperTrade(**base, details={**flat, "futures_move_pct": -0.11})) == DIRECTION
    assert attribute_loss(PaperTrade(**base, details={**flat, "iv_change_pct_points": None})) == TIME_DECAY


# ---------------------------------------------------------------- report

def test_options_report_breakdowns_and_attribution(repos, monkeypatch, capsys) -> None:
    rig = OptRig(repos, settings=options_settings(options_daily_max_loss=1_000_000))
    made = [
        scenario(rig, ist(9, 30), side=SHORT, exit_spot=24160, exit_future=24160),      # PE direction wrong
        scenario(rig, ist(10, 0), exit_spot=23860, exit_future=23860),                   # CE direction wrong
        scenario(rig, ist(10, 30), exit_iv=12.0),                                        # IV drop
        scenario(rig, ist(11, 0), exit_after=timedelta(minutes=45, seconds=1)),          # time decay
        scenario(rig, ist(12, 0), exit_spot=24160, exit_future=24160),                   # target (winner)
        scenario(rig, ist(13, 0), exit_after=timedelta(minutes=45, seconds=1), exit_future=24082),  # other
    ]
    report = build_options_report(repos, DAY, DAY)
    t = report.totals
    assert t.trades == 6 and t.wins == 1
    assert t.net == pytest.approx(sum(x.net_pnl for x in made))
    assert t.charges == pytest.approx(sum(x.charges for x in made))
    assert t.expectancy == pytest.approx(t.net / 6)
    assert {k: g.trades for k, g in report.by_exit.items()} == {"STOP_LOSS": 3, "TIME_STOP": 2, "TARGET": 1}
    assert {k: g.trades for k, g in report.by_type.items()} == {"PE": 1, "CE": 5}
    assert sorted(report.by_hour) == [9, 10, 11, 12, 13] and report.by_hour[10].trades == 2
    assert {k: g.trades for k, g in report.by_dte.items()} == {"5+ days": 6}
    assert report.attribution == {DIRECTION: 2, IV_DROP: 1, TIME_DECAY: 1, OTHER: 1}
    spread, n = report.average("entry", "spread")
    assert spread == pytest.approx(0.4) and n == 6
    iv_change, n_iv = report.average("iv_change_pct_points")
    assert n_iv == 6 and iv_change == pytest.approx(sum(x.details["iv_change_pct_points"] for x in made) / 6)

    text = format_options_report(report)
    for expected in [f"WARNING: only 6 closed trade(s) — fewer than {MIN_TRADES}", "Trades         : 6 (1 won, 5 lost)",
                     "SL (stop-loss)", "time stop", "target", "CE (calls)", "n=5", "PE (puts)", "n=1",
                     "BY DAYS TO EXPIRY", "5+ days", "Avg spread at entry : 0.40", "Avg IV change",
                     "LOSS ATTRIBUTION (ESTIMATE) — 5 losing trade(s)", "direction wrong", "IV drop",
                     "time decay", "-> direction wrong", "ESTIMATED"]:
        assert expected in text, expected

    spec = importlib.util.spec_from_file_location("script_options_report", ROOT / "scripts" / "options_report.py")
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    db = repos.signals.collection.database
    monkeypatch.setattr(script, "get_settings", lambda: Settings(_env_file=None))
    monkeypatch.setattr(script.mongo, "create_client", lambda s: db.client)
    monkeypatch.setattr(script.mongo, "get_database", lambda c, s: db)
    assert script.main(["--from", DAY.isoformat()]) == 0
    assert "OPTIONS JOURNAL — NIFTY OPTIONS (Track C) — 09 Dec 2026" in capsys.readouterr().out


def test_no_warning_with_30_or_more_trades_and_old_trades_still_count(repos) -> None:
    for i in range(MIN_TRADES):
        repos.paper_trades.insert(PaperTrade(
            symbol=f"NIFTY15DEC2624000CE", direction="LONG", quantity=75, entry_order_id=f"e{i}",
            exit_order_id=f"x{i}", entry_time=ist(10, 5) + timedelta(minutes=i), entry_price=100,
            exit_time=ist(10, 20) + timedelta(minutes=i), exit_price=104 if i % 3 else 97, exit_reason="TARGET",
            stop_loss=96.67, target=108.33, gross_pnl=300 if i % 3 else -225, charges=40,
            net_pnl=260 if i % 3 else -265, track=OPTIONS_TRACK, details={"option_type": "CE"}))
    report = build_options_report(repos, DAY, DAY)
    text = format_options_report(report)
    assert "WARNING" not in text and report.totals.trades == 30
    assert report.attribution == {NO_DATA: 10}  # old-style trades without snapshots
    assert "Avg IV at entry     : -%  n=0" in text and "unknown" in text


def test_empty_period() -> None:
    from types import SimpleNamespace

    nothing = SimpleNamespace(find_between=lambda *a, **k: [])
    empty = SimpleNamespace(paper_trades=nothing, runs=nothing)
    text = format_options_report(build_options_report(empty, DAY, DAY))
    assert "No closed options trades in this period." in text and "WARNING: only 0" in text
