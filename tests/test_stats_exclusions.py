"""Excluding trading days (per track) from performance statistics, without deleting data.

The data: equity_a trades on 9 and 10 Dec 2026, options_c and options_c3 trades on
10 Dec. 9 Dec equity_a is excluded ("I1 capital bug"). Every report must skip it
by default, say so in an "Excluded: ..." line, and count it again when asked.
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from autotrade.db import mongo
from autotrade.db.models import EQUITY_TRACK, OPTIONS_C3_TRACK, OPTIONS_TRACK, PaperOrder, Signal
from autotrade.db.repositories import Repositories
from autotrade.journal.exclusions import (ADDED_EVENT, REMOVED_EVENT, ExclusionError, Exclusions,
                                          add_exclusion, describe, load_exclusions, remove_exclusion)
from autotrade.journal.options_compare import build_comparison, format_comparison
from autotrade.journal.options_report import build_options_report, format_options_report
from autotrade.journal.report import build_journal_report, format_journal_report
from autotrade.panel.report_tables import (comparison_tables, daily_rows, exclusion_list, exclusion_notes,
                                           journal_tables, trade_rows)
from tests.live_fakes import ist
from tests.panel_fakes import DAY, add_trade
from tests.test_control_panel_app import all_text, panel, run_app  # noqa: F401 - panel is a fixture

BUG_DAY = date(2026, 12, 9)  # the day before DAY (10 Dec 2026)
REASON = "I1 capital bug: positions sized on Rs 1,00,000 instead of Rs 20,000"


def add_equity_day(repos: Repositories, day: date, net: float) -> None:
    """One signal, one filled entry order and one closed trade for equity_a on `day`."""
    add_trade(repos, EQUITY_TRACK, 10, 0, net, 40.0, reason="TARGET", symbol="RELIANCE", day=day)
    repos.signals.insert(Signal(symbol="RELIANCE", timestamp=ist(9, 55, day=day), strategy="ema_vwap_rsi",
                                side="LONG", price=1500.0, reason="EMA cross", track=EQUITY_TRACK,
                                outcome="ENTERED"))
    repos.paper_orders.insert(PaperOrder(symbol="RELIANCE", side="BUY", quantity=10, status="FILLED",
                                         purpose="ENTRY", fill_price=1500.0, filled_at=ist(10, 0, day=day),
                                         track=EQUITY_TRACK))


@pytest.fixture
def data(db) -> Repositories:
    repos = Repositories.from_db(db)
    add_equity_day(repos, BUG_DAY, 5000.0)  # the inflated day
    add_equity_day(repos, DAY, 100.0)
    add_trade(repos, OPTIONS_TRACK, 9, 30, -200.0, 70.0)
    add_trade(repos, OPTIONS_C3_TRACK, 9, 30, 300.0, 70.0, reason="TIME_STOP")
    return repos


@pytest.fixture
def excluded(data) -> Repositories:
    add_exclusion(data, EQUITY_TRACK, BUG_DAY, REASON, actor="test", today=DAY)
    return data


# ---------------------------------------------------------------- adding and removing

def test_add_is_stored_and_audited_and_keeps_the_data(excluded) -> None:
    [stored] = excluded.stats_exclusions.find()
    assert (stored.track, stored.date, stored.reason, stored.created_by) == (EQUITY_TRACK, "2026-12-09", REASON,
                                                                             "test")
    event = excluded.audit_log.recent(event=ADDED_EVENT)[0]
    assert event.actor == "test"
    assert event.details == {"track": EQUITY_TRACK, "date": "2026-12-09", "reason": REASON}
    # nothing deleted: the trades of that day are still there
    assert excluded.paper_trades.count({"symbol": "RELIANCE"}) == 2


def test_remove_counts_the_day_again_and_is_audited(excluded) -> None:
    removed = remove_exclusion(excluded, EQUITY_TRACK, BUG_DAY, actor="test")
    assert removed.reason == REASON
    assert excluded.stats_exclusions.find() == []
    assert excluded.audit_log.recent(event=REMOVED_EVENT)[0].details["date"] == "2026-12-09"
    assert build_journal_report(excluded, BUG_DAY, DAY).totals.trades == 2


@pytest.mark.parametrize("track, day, reason, problem", [
    (EQUITY_TRACK, BUG_DAY, REASON, "already excluded"),
    (EQUITY_TRACK, DAY + timedelta(days=1), REASON, "future"),
    (EQUITY_TRACK, DAY, "   ", "reason is required"),
    (EQUITY_TRACK, DAY, "x" * 301, "too long"),
    ("live_track", DAY, REASON, "Unknown track"),
])
def test_bad_exclusions_are_refused(excluded, track, day, reason, problem) -> None:
    with pytest.raises(ExclusionError, match=problem):
        add_exclusion(excluded, track, day, reason, actor="test", today=DAY)
    assert len(excluded.stats_exclusions.find()) == 1
    assert len(excluded.audit_log.recent(event=ADDED_EVENT)) == 1


def test_removing_a_day_that_is_not_excluded_is_refused(data) -> None:
    with pytest.raises(ExclusionError, match="not excluded"):
        remove_exclusion(data, EQUITY_TRACK, BUG_DAY, actor="test")
    assert data.audit_log.recent(event=REMOVED_EVENT) == []


def test_one_exclusion_per_track_and_date_index(db) -> None:
    mongo.ensure_indexes(db)
    index = db[mongo.STATS_EXCLUSIONS].index_information()["uniq_track_date"]
    assert index["unique"] and index["key"] == [("track", 1), ("date", 1)]


def test_exclusions_are_per_track(excluded) -> None:
    assert load_exclusions(excluded, EQUITY_TRACK, BUG_DAY, DAY).days == {BUG_DAY: REASON}
    assert load_exclusions(excluded, OPTIONS_TRACK, BUG_DAY, DAY).days == {}
    assert load_exclusions(excluded, EQUITY_TRACK, DAY, DAY).days == {}  # outside the range


def test_note_text() -> None:
    days = {date(2026, 12, 9): "bug A", date(2026, 12, 10): "bug A", date(2026, 12, 11): "bug B"}
    assert describe(days) == "09 Dec 2026, 10 Dec 2026 (bug A); 11 Dec 2026 (bug B)"
    assert Exclusions(EQUITY_TRACK, days).note().startswith("Excluded: 09 Dec 2026")
    assert "INCLUDED" in Exclusions(EQUITY_TRACK, days, include=True).note()
    assert Exclusions(EQUITY_TRACK).note() is None


# ---------------------------------------------------------------- reports

def test_journal_report_skips_the_excluded_day(excluded) -> None:
    r = build_journal_report(excluded, BUG_DAY, DAY, EQUITY_TRACK)
    assert r.totals.trades == 1 and r.totals.net == 100.0
    assert len(r.signals) == 1 and r.entries == 1
    text = format_journal_report(r)
    assert f"Excluded: 09 Dec 2026 ({REASON})" in text


def test_journal_report_can_include_the_excluded_day(excluded) -> None:
    r = build_journal_report(excluded, BUG_DAY, DAY, EQUITY_TRACK, include_excluded=True)
    assert r.totals.trades == 2 and r.totals.net == 5100.0
    assert len(r.signals) == 2 and r.entries == 2
    assert "INCLUDED in these numbers (normally left out): 09 Dec 2026" in format_journal_report(r)


def test_reports_without_exclusions_have_no_note(data) -> None:
    text = format_journal_report(build_journal_report(data, BUG_DAY, DAY, EQUITY_TRACK))
    assert "Excluded" not in text


def test_options_report_and_comparison_skip_excluded_days(data) -> None:
    add_exclusion(data, OPTIONS_TRACK, DAY, "feed outage", actor="test", today=DAY)
    r = build_options_report(data, DAY, DAY, OPTIONS_TRACK)
    assert r.totals.trades == 0
    assert "Excluded: 10 Dec 2026 (feed outage)" in format_options_report(r)
    assert build_options_report(data, DAY, DAY, OPTIONS_TRACK, include_excluded=True).totals.trades == 1

    c = build_comparison(data, DAY, DAY)
    assert len(c.stats[OPTIONS_TRACK].trades) == 0
    assert len(c.stats[OPTIONS_C3_TRACK].trades) == 1  # options_c3 is not excluded
    assert "options_c (SL) — Excluded: 10 Dec 2026 (feed outage)" in format_comparison(c)
    assert len(build_comparison(data, DAY, DAY, include_excluded=True).stats[OPTIONS_TRACK].trades) == 1


def test_panel_tables_skip_excluded_days(excluded) -> None:
    rows = daily_rows(excluded, BUG_DAY, DAY)
    assert (BUG_DAY.isoformat(), EQUITY_TRACK) not in {(r["date"], r["track"]) for r in rows}
    assert (DAY.isoformat(), EQUITY_TRACK) in {(r["date"], r["track"]) for r in rows}
    assert [t for t in trade_rows(excluded, BUG_DAY, DAY) if t["track"] == EQUITY_TRACK][0]["NET"] == 100.0
    summary = {r["measure"]: r["value"] for r in journal_tables(excluded, BUG_DAY, DAY, EQUITY_TRACK)["summary"]}
    assert summary["Closed trades"] == "1" and summary["NET P&L (Rs)"] == "100.0"
    assert comparison_tables(excluded, BUG_DAY, DAY)["comparison"]  # unaffected tracks still compare
    assert exclusion_notes(excluded, BUG_DAY, DAY) == [f"equity_a — Excluded: 09 Dec 2026 ({REASON})"]
    assert exclusion_list(excluded)[0]["reason"] == REASON


def test_panel_tables_can_include_excluded_days(excluded) -> None:
    rows = daily_rows(excluded, BUG_DAY, DAY, include_excluded=True)
    bug_row = next(r for r in rows if r["date"] == BUG_DAY.isoformat() and r["track"] == EQUITY_TRACK)
    assert bug_row["excluded day"] == "yes" and bug_row["NET P&L"] == 5000.0
    assert len([t for t in trade_rows(excluded, BUG_DAY, DAY, include_excluded=True)
                if t["track"] == EQUITY_TRACK]) == 2
    assert "INCLUDED" in exclusion_notes(excluded, BUG_DAY, DAY, include_excluded=True)[0]


def test_report_scripts_have_the_include_flag(excluded, monkeypatch, capsys) -> None:
    import scripts.journal_report as journal_script

    class FakeClient:
        def close(self) -> None:
            pass

    monkeypatch.setattr(journal_script.mongo, "create_client", lambda s: FakeClient())
    monkeypatch.setattr(journal_script.Repositories, "from_db", classmethod(lambda cls, db: excluded))
    monkeypatch.setattr(journal_script.mongo, "get_database", lambda c, s: None)
    journal_script.main(["--from", "2026-12-09", "--to", "2026-12-10", "--track", "equity_a"])
    assert "Excluded: 09 Dec 2026" in capsys.readouterr().out
    journal_script.main(["--from", "2026-12-09", "--to", "2026-12-10", "--track", "equity_a",
                         "--include-excluded"])
    assert "INCLUDED" in capsys.readouterr().out


# ---------------------------------------------------------------- the command-line script

def test_exclusions_script_add_list_remove(data, capsys) -> None:
    from scripts.stats_exclusions import main

    closed: list[bool] = []
    opener = lambda: (data, lambda: closed.append(True))  # noqa: E731
    assert main(["add", "equity_a", "2026-12-09", REASON], opener=opener, today=DAY) == 0
    assert "Excluded: equity_a 2026-12-09" in capsys.readouterr().out
    assert data.audit_log.recent(event=ADDED_EVENT)[0].actor == "cli"
    assert main(["add", "equity_a", "2026-12-09", REASON], opener=opener, today=DAY) == 1
    assert "already excluded" in capsys.readouterr().out
    assert main(["list"], opener=opener) == 0
    assert REASON in capsys.readouterr().out
    assert main(["remove", "equity_a", "2026-12-09"], opener=opener) == 0
    assert data.stats_exclusions.find() == []
    assert closed == [True] * 4  # the MongoDB connection is always closed


# ---------------------------------------------------------------- control panel

def test_reports_page_shows_the_excluded_line_and_toggle(panel) -> None:  # noqa: F811
    add_equity_day(panel.repos, BUG_DAY, 5000.0)
    add_exclusion(panel.repos, EQUITY_TRACK, BUG_DAY, REASON, actor="test", today=DAY)
    at = run_app("Reports")
    assert any(f"Excluded: 09 Dec 2026 ({REASON})" in i.value for i in at.info)
    assert "5000" not in all_text(at)  # the inflated trade is not listed anywhere
    at.toggle(key="include_excluded").set_value(True).run()
    assert not at.exception
    assert any("INCLUDED" in i.value for i in at.info)


def test_panel_adds_an_exclusion_only_after_confirmation(panel) -> None:  # noqa: F811
    at = run_app("Reports")
    at.selectbox(key="excl_track").set_value(EQUITY_TRACK)
    at.date_input(key="excl_date").set_value(BUG_DAY)
    at.text_input(key="excl_reason").input(REASON).run()
    assert at.button(key="excl_add").disabled  # not confirmed yet
    at.checkbox(key="excl_confirm_add").check().run()
    at.button(key="excl_add").click().run()
    assert not at.exception
    [stored] = panel.repos.stats_exclusions.find()
    assert (stored.track, stored.date, stored.reason) == (EQUITY_TRACK, "2026-12-09", REASON)
    assert panel.repos.audit_log.recent(event=ADDED_EVENT)[0].actor == "control_panel"
    assert any("EXCLUDED" in n for n in panel.notes)
    assert any("now EXCLUDED" in s.value for s in at.success)


def test_panel_removes_an_exclusion_only_after_confirmation(panel) -> None:  # noqa: F811
    add_exclusion(panel.repos, EQUITY_TRACK, BUG_DAY, REASON, actor="test", today=DAY)
    at = run_app("Reports")
    assert at.button(key="excl_remove").disabled
    at.checkbox(key="excl_confirm_remove").check().run()
    at.button(key="excl_remove").click().run()
    assert not at.exception
    assert panel.repos.stats_exclusions.find() == []
    assert panel.repos.audit_log.recent(event=REMOVED_EVENT)[0].actor == "control_panel"
    assert any("counted again" in n for n in panel.notes)
