"""Expiry day in the journal, options_report (and --compare), the panel tables and Charts."""

from datetime import date, timedelta

import pytest

from autotrade.db.models import OPTIONS_C4_TRACK, OPTIONS_TRACK, PaperTrade, TradingRun
from autotrade.db.repositories import Repositories
from autotrade.journal.expiry_day import LATER_CONTRACT, OTHER_DAY, SAME_DAY, expiry_days, trade_label
from autotrade.journal.options_compare import build_comparison, comparison_rows, format_comparison
from autotrade.journal.options_report import build_options_report, format_options_report
from autotrade.journal.report import build_journal_report, format_journal_report
from autotrade.panel.chart_data import charts_for_day
from autotrade.panel.report_tables import journal_tables, trade_rows
from tests.live_fakes import ist
from tests.options_fakes import options_settings

DEC14, DEC15 = date(2026, 12, 14), date(2026, 12, 15)


@pytest.fixture
def repos(db) -> Repositories:
    r = Repositories.from_db(db)
    # 14 Dec traded the 15 Dec expiry; 15 Dec (an expiry day) already used the next one.
    for day, expiry in ((DEC14, "2026-12-15"), (DEC15, "2026-12-22")):
        r.runs.upsert(TradingRun(run_id=f"RUN-{day}", trade_date=day.isoformat(), started_at=ist(9, 0, day=day),
                                 tracks={OPTIONS_TRACK: {"options_expiry": expiry}}))
    return r


def add(repos, day: date, expiry: str, track: str = OPTIONS_TRACK, net: float = -100.0, **entry) -> PaperTrade:
    at = ist(10, 5, day=day)
    trade = PaperTrade(symbol=f"NIFTY{expiry}CE", direction="LONG", quantity=65, entry_order_id="E",
                       exit_order_id="X", entry_time=at, entry_price=100.0, exit_time=at + timedelta(minutes=9),
                       exit_price=99.0, exit_reason="HARD_CAP", stop_loss=0.0, target=0.0, gross_pnl=net + 70,
                       charges=70.0, net_pnl=net, track=track,
                       details={"option_type": "CE", "expiry": expiry, "entry": entry})
    repos.paper_trades.insert(trade)
    return trade


def test_expiry_days_from_earlier_runs_flags_and_trades(repos) -> None:
    assert expiry_days(repos, DEC14, DEC15) == {DEC15}  # known from the 14 Dec run
    assert expiry_days(repos, DEC14, DEC14) == set()
    flagged = TradingRun(run_id="R", trade_date="2026-12-29", started_at=ist(9, 0), tracks={
        OPTIONS_C4_TRACK: {"options_expiry": "2027-01-05", "expiry_day": True}})
    repos.runs.upsert(flagged)
    assert expiry_days(repos, date(2026, 12, 28), date(2026, 12, 31)) == {date(2026, 12, 29)}


def test_label_tells_the_day_and_the_contract_apart(repos) -> None:
    days = {DEC15}
    assert trade_label(add(repos, DEC15, "2026-12-15"), days) == SAME_DAY
    assert trade_label(add(repos, DEC15, "2026-12-22"), days) == LATER_CONTRACT
    assert trade_label(add(repos, DEC14, "2026-12-15"), days) == OTHER_DAY


def test_options_report_shows_expiry_day_groups(repos) -> None:
    add(repos, DEC14, "2026-12-15", days_to_expiry=1)
    add(repos, DEC15, "2026-12-22", days_to_expiry=7, expiry_day=True)
    text = format_options_report(build_options_report(repos, DEC14, DEC15))
    assert "Options expiry days in this period: Tue 15 Dec 2026" in text
    assert "EXPIRY DAY — contracts bought on the day they expire: 0" in text
    assert LATER_CONTRACT in text and OTHER_DAY in text
    add(repos, DEC15, "2026-12-15", days_to_expiry=0)
    text = format_options_report(build_options_report(repos, DEC14, DEC15))
    assert "contracts bought on the day they expire: 1" in text and SAME_DAY in text and "0 (expiry day)" in text


def test_journal_report_and_panel_tables(repos) -> None:
    add(repos, DEC15, "2026-12-22")
    add(repos, DEC15, "2026-12-15")
    text = format_journal_report(build_journal_report(repos, DEC14, DEC15, OPTIONS_TRACK))
    assert "EXPIRY DAY" in text and "Tue 15 Dec 2026" in text
    assert "Trades opened on an expiry day: 2" in text and "... that expired the same day : 1" in text
    assert "EXPIRY DAY" not in format_journal_report(build_journal_report(repos, DEC14, DEC15))  # equity
    assert sorted(r["expiry day"] for r in trade_rows(repos, DEC14, DEC15)) == ["YES, contract expired that day", "yes"]
    summary = {r["measure"]: r["value"] for r in journal_tables(repos, DEC14, DEC15, OPTIONS_TRACK)["summary"]}
    assert summary["Expiry days in this period"] == "Tue 15 Dec 2026"


def test_comparison_includes_c4_and_expiry_day_rows(repos) -> None:
    add(repos, DEC15, "2026-12-22", track=OPTIONS_C4_TRACK, net=250.0)
    c = build_comparison(repos, DEC14, DEC15)
    rows = {label: cells for label, *cells in comparison_rows(c)}
    assert rows["Trades on an expiry day"] == ["0", "0", "0", "1"]
    assert rows["Same-day-expiry contracts bought"] == ["0", "0", "0", "0"]
    text = format_comparison(c)
    assert "options_c4 (trend)" in text and "Options expiry days in this period: Tue 15 Dec 2026" in text


def test_chart_says_expiry_day(repos) -> None:
    add(repos, DEC14, "2026-12-15")
    add(repos, DEC15, "2026-12-22")
    [normal] = charts_for_day(repos, options_settings(), OPTIONS_TRACK, DEC14)
    assert not normal.expiry_day and not any("EXPIRY DAY" in n for n in normal.notes)
    [chart] = charts_for_day(repos, options_settings(), OPTIONS_TRACK, DEC15)
    assert chart.expiry_day and "no contract that expired the same day was bought" in chart.notes[0]
    add(repos, DEC15, "2026-12-15")
    charts = charts_for_day(repos, options_settings(), OPTIONS_TRACK, DEC15)
    assert all("expired the same day: NIFTY2026-12-15CE" in c.notes[0] for c in charts)
    assert any("EXPIRY DAY" in m.text for c in charts for m in c.markers if m.kind == "ENTRY")


def test_c4_chart_uses_its_own_rsi_bands_and_volume_limit(repos) -> None:
    add(repos, DEC15, "2026-12-22", track=OPTIONS_C4_TRACK)
    [c4] = charts_for_day(repos, options_settings(), OPTIONS_C4_TRACK, DEC15)
    assert (c4.rsi_band, c4.rsi_band_short, c4.volume_multiplier) == ((55, 72), (28, 45), 1.2)
    add(repos, DEC15, "2026-12-22")
    [c] = charts_for_day(repos, options_settings(), OPTIONS_TRACK, DEC15)
    assert (c.rsi_band, c.volume_multiplier) == ((55, 70), 1.5)
