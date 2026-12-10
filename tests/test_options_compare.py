"""options_report.py --track / --compare: options_c vs the options_c3 experiment, side by side.

Hand-made trades with known numbers:
  options_c  : 9 Dec  +400 TARGET (20 min, MAE 50), -280 STOP_LOSS (10 min, MAE 260)
               10 Dec -290 STOP_LOSS (15 min, MAE 270)
  options_c3 : 9 Dec  +400 TIME_STOP (45 min, MAE 50), -900 TIME_STOP (45 min, MAE 1200)
               10 Dec +600 OPPOSITE_CROSS (30 min, MAE 300)
Every trade has Rs 70 charges.
"""

import importlib.util
from datetime import date, timedelta
from pathlib import Path

import pytest

from autotrade.config import Settings
from autotrade.db.models import OPTIONS_C2_TRACK, OPTIONS_C3_TRACK, OPTIONS_TRACK, PaperTrade
from autotrade.db.repositories import Repositories
from autotrade.journal.options_compare import build_comparison, format_comparison
from autotrade.journal.options_report import build_options_report, format_options_report
from tests.live_fakes import ist

ROOT = Path(__file__).resolve().parent.parent
D1, D2 = date(2026, 12, 9), date(2026, 12, 10)


@pytest.fixture
def repos(db) -> Repositories:
    return Repositories.from_db(db)


def add(repos, track, day, hour, net, reason, minutes, mae) -> None:
    entry = ist(hour, 0, day=day)
    repos.paper_trades.insert(PaperTrade(
        symbol="NIFTY15DEC2624000CE", direction="LONG", quantity=75, entry_order_id="E", exit_order_id="X",
        entry_time=entry, entry_price=100.0, exit_time=entry + timedelta(minutes=minutes), exit_price=101.0,
        exit_reason=reason, stop_loss=0.0, target=0.0, gross_pnl=net + 70, charges=70.0, net_pnl=net,
        mae_rupees=mae, track=track, details={"option_type": "CE"}))


@pytest.fixture
def filled(repos) -> Repositories:
    add(repos, OPTIONS_TRACK, D1, 10, 400.0, "TARGET", 20, 50.0)
    add(repos, OPTIONS_TRACK, D1, 11, -280.0, "STOP_LOSS", 10, 260.0)
    add(repos, OPTIONS_TRACK, D2, 10, -290.0, "STOP_LOSS", 15, 270.0)
    add(repos, OPTIONS_C3_TRACK, D1, 10, 400.0, "TIME_STOP", 45, 50.0)
    add(repos, OPTIONS_C3_TRACK, D1, 11, -900.0, "TIME_STOP", 45, 1200.0)
    add(repos, OPTIONS_C3_TRACK, D2, 10, 600.0, "OPPOSITE_CROSS", 30, 300.0)
    return repos


def test_comparison_numbers(filled) -> None:
    c = build_comparison(filled, D1, D2)
    a, b = c.stats[OPTIONS_TRACK], c.stats[OPTIONS_C3_TRACK]

    ga, gb = a.group, b.group
    assert (ga.trades, ga.wins, gb.trades, gb.wins) == (3, 1, 3, 2)
    assert ga.win_rate == pytest.approx(100 / 3) and gb.win_rate == pytest.approx(200 / 3)
    assert (ga.avg_win, ga.avg_loss) == (400.0, -285.0)
    assert (gb.avg_win, gb.avg_loss) == (500.0, -900.0)
    assert (a.largest_loss, b.largest_loss) == (-290.0, -900.0)
    assert a.worst_day == (D2, -290.0) and b.worst_day == (D1, -500.0)
    assert ga.expectancy == pytest.approx(-170 / 3) and gb.expectancy == pytest.approx(100 / 3)
    assert (ga.charges, gb.charges) == (210.0, 210.0)
    assert (ga.net, gb.net) == (-170.0, 100.0)
    assert a.exit_reasons == {"TARGET": 1, "STOP_LOSS": 2}
    assert b.exit_reasons == {"TIME_STOP": 2, "OPPOSITE_CROSS": 1}
    assert a.avg_minutes == pytest.approx(15.0) and b.avg_minutes == pytest.approx(40.0)
    assert a.mae() == (pytest.approx(580 / 3), 270.0, 3)
    assert b.mae() == (pytest.approx(1550 / 3), 1200.0, 3)


def test_comparison_text(filled) -> None:
    text = format_comparison(build_comparison(filled, D1, D2))
    for expected in [
        "OPTIONS COMPARISON — options_c vs options_c2 vs options_c3 — 09 Dec 2026 to 10 Dec 2026",
        "EXPERIMENT: no stop-loss, no target, no daily limit, paper only",
        "WARNING: options_c (SL) has only 3 closed trade(s) — fewer than 30",
        "WARNING: options_c3 (no SL) has only 3 closed trade(s) — fewer than 30",
        "Trades (sample size)", "33.3%", "66.7%", "Rs -285.00", "Rs -900.00",
        "Largest single loss", "Rs -290.00 (10 Dec)", "Rs -500.00 (09 Dec)",
        "Rs -56.67", "Rs +33.33", "Rs 210.00", "Rs -170.00", "Rs +100.00",
        "15 min", "40 min", "Rs 193.33 (n=3)", "Rs 516.67 (n=3)", "Rs 1,200.00",
        "SL (stop-loss)", "2 (67%)", "time stop", "opposite cross", "1 (33%)",
    ]:
        assert expected in text, expected


def test_no_warning_with_30_trades_each(repos) -> None:
    for track in (OPTIONS_TRACK, OPTIONS_C2_TRACK, OPTIONS_C3_TRACK):
        for n in range(30):
            add(repos, track, D1, 9 + n % 5, 10.0, "TIME_STOP", 5, 1.0)
    text = format_comparison(build_comparison(repos, D1, D1))
    assert "WARNING" not in text and "30" in text


def test_empty_comparison(repos) -> None:
    text = format_comparison(build_comparison(repos, D1, D1))
    assert "no closed trades in this period" in text and "WARNING: options_c (SL) has only 0" in text


def test_single_track_report_for_options_c3(filled) -> None:
    report = build_options_report(filled, D1, D2, OPTIONS_C3_TRACK)
    assert report.totals.trades == 3 and report.totals.net == 100.0
    assert "NIFTY OPTIONS C3 (EXPERIMENT: no stop-loss, no daily limit)" in format_options_report(report)
    assert build_options_report(filled, D1, D2).totals.net == -170.0  # default: options_c


def run_script(repos, monkeypatch, *argv: str) -> int:
    spec = importlib.util.spec_from_file_location("script_options_report", ROOT / "scripts" / "options_report.py")
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    db = repos.signals.collection.database
    monkeypatch.setattr(script, "get_settings", lambda: Settings(_env_file=None))
    monkeypatch.setattr(script.mongo, "create_client", lambda s: db.client)
    monkeypatch.setattr(script.mongo, "get_database", lambda c, s: db)
    return script.main(list(argv))


def test_script_track_and_compare(filled, monkeypatch, capsys) -> None:
    assert run_script(filled, monkeypatch, "--from", "2026-12-09", "--to", "2026-12-10", "--track", "options_c3") == 0
    assert "NIFTY OPTIONS C3 (EXPERIMENT" in capsys.readouterr().out
    assert run_script(filled, monkeypatch, "--from", "2026-12-09", "--to", "2026-12-10", "--compare") == 0
    out = capsys.readouterr().out
    assert "OPTIONS COMPARISON — options_c vs options_c2 vs options_c3" in out and "Rs -500.00 (09 Dec)" in out
    with pytest.raises(SystemExit):
        run_script(filled, monkeypatch, "--track", "equity_a")


def test_positions_are_kept_per_track(repos) -> None:
    from autotrade.db.models import Position

    for track in (OPTIONS_TRACK, OPTIONS_C3_TRACK):
        repos.positions.upsert(Position(symbol="NIFTY15DEC2624000CE", quantity=75, avg_price=100.0,
                                        track=track, opened_at=ist(10, 5)))
    repos.positions.upsert(Position(symbol="NIFTY15DEC2624000CE", quantity=0, status="CLOSED",
                                    track=OPTIONS_TRACK, opened_at=ist(10, 5)))
    assert repos.positions.collection.count_documents({}) == 2
    assert [p.track for p in repos.positions.find_open(track=OPTIONS_C3_TRACK)] == [OPTIONS_C3_TRACK]
    assert repos.positions.find_open(track=OPTIONS_TRACK) == []
    assert repos.positions.get("NIFTY15DEC2624000CE", track=OPTIONS_C3_TRACK).quantity == 75
    assert repos.positions.get("NIFTY15DEC2624000CE") is None  # equity has no such position
