"""Reports as tables (lists of dicts) for the control panel: daily results per
track, the trade list, the trade journal and options_c vs c2 vs c3 vs c4.

Days listed in stats_exclusions are left out unless include_excluded=True;
exclusion_notes() gives the "Excluded: <dates> (<reason>)" lines to show with them,
exclusion_list() the table for managing them."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from autotrade.db.models import (EQUITY_TRACK, OPTIONS_C2_TRACK, OPTIONS_C3_TRACK, OPTIONS_C4_TRACK, OPTIONS_TRACK,
                                 OPTIONS_TRACKS)
from autotrade.journal.exclusions import load_exclusions
from autotrade.journal.expiry_day import bought_same_day_expiry, entry_day
from autotrade.journal.options_compare import (COMPARED, SHORT_NAMES, build_comparison, comparison_rows,
                                              exit_reason_rows)
from autotrade.journal.report import build_journal_report
from autotrade.reports.daily_report import build_daily_report
from autotrade.timeutils import IST

TRACKS = [EQUITY_TRACK, OPTIONS_TRACK, OPTIONS_C2_TRACK, OPTIONS_C3_TRACK, OPTIONS_C4_TRACK]
MAX_DAYS = 370  # a year is plenty for one screen


def trading_days(first: date, last: date) -> list[date]:
    if last < first:
        first, last = last, first
    days = []
    day = first
    while day <= last and len(days) < MAX_DAYS:
        if day.weekday() < 5:
            days.append(day)
        day += timedelta(days=1)
    return days


def exclusion_notes(repos: Any, first: date, last: date, tracks: list[str] | None = None,
                    include_excluded: bool = False) -> list[str]:
    """'equity_a — Excluded: 09 Dec 2026 (reason)' for every track with excluded days in the range."""
    notes = []
    for track in tracks or TRACKS:
        note = load_exclusions(repos, track, min(first, last), max(first, last), include_excluded).note()
        if note:
            notes.append(f"{track} — {note}")
    return notes


def exclusion_list(repos: Any) -> list[dict[str, Any]]:
    """Every excluded day of every track, for the 'Excluded days' tab."""
    return [{"track": x.track, "date": x.date, "reason": x.reason, "added by": x.created_by,
             "added (IST)": x.created_at.astimezone(IST).strftime("%d %b %Y %H:%M")}
            for x in repos.stats_exclusions.find()]


def daily_rows(repos: Any, first: date, last: date, tracks: list[str] | None = None,
               include_excluded: bool = False) -> list[dict[str, Any]]:
    """One row per trading day and track that had any activity (excluded days left out by default)."""
    days = trading_days(first, last)
    if not days:
        return []
    excluded = {t: load_exclusions(repos, t, days[0], days[-1], include_excluded) for t in tracks or TRACKS}
    rows = []
    for day in days:
        for track in tracks or TRACKS:
            if excluded[track].skips(day):
                continue
            r = build_daily_report(repos, day, track)
            if not (r.trades or r.entries or r.still_open or r.skipped_signals):
                continue
            row: dict[str, Any] = {
                "date": day.isoformat(), "track": track, "trades": len(r.trades), "wins": r.wins,
                "entries": r.entries, "still open": len(r.still_open), "skipped": r.skipped_signals,
                "gross P&L": r.gross_pnl, "charges": r.charges, "NET P&L": r.net_pnl}
            if include_excluded:
                row["excluded day"] = "yes" if day in excluded[track].days else ""
            rows.append(row)
    return rows


def trade_rows(repos: Any, first: date, last: date, tracks: list[str] | None = None,
               include_excluded: bool = False) -> list[dict[str, Any]]:
    rows = []
    for track in tracks or TRACKS:
        report = build_journal_report(repos, min(first, last), max(first, last), track, include_excluded)
        for t in report.trades:
            rows.append({
                "entry (IST)": t.entry_time.astimezone(IST).strftime("%d %b %H:%M"),
                "exit (IST)": t.exit_time.astimezone(IST).strftime("%H:%M"),
                "track": t.track, "symbol": t.symbol, "side": t.direction, "qty": t.quantity,
                "entry": t.entry_price, "exit": t.exit_price, "reason": t.exit_reason,
                "expiry day": expiry_note(t, report.expiry_days) if track in OPTIONS_TRACKS else "",
                "gross": round(t.gross_pnl, 2), "charges": round(t.charges, 2), "NET": round(t.net_pnl, 2)})
    return sorted(rows, key=lambda r: (r["entry (IST)"], r["track"]))


def expiry_note(trade: Any, days: set[date]) -> str:
    if bought_same_day_expiry(trade):
        return "YES, contract expired that day"
    return "yes" if entry_day(trade) in days else ""


def _num(value: float | None, digits: int = 2) -> float | None:
    return None if value is None else round(value, digits)


def journal_tables(repos: Any, first: date, last: date, track: str,
                   include_excluded: bool = False) -> dict[str, list[dict[str, Any]]]:
    r = build_journal_report(repos, min(first, last), max(first, last), track, include_excluded)
    g = r.totals
    summary = [
        {"measure": "Signals", "value": len(r.signals)},
        {"measure": "Entries", "value": r.entries},
        {"measure": "Closed trades", "value": g.trades},
        {"measure": "Won / lost", "value": f"{g.wins} / {g.losses}"},
        {"measure": "Win rate %", "value": _num(g.win_rate, 1)},
        {"measure": "Average win (Rs)", "value": _num(g.avg_win)},
        {"measure": "Average loss (Rs)", "value": _num(g.avg_loss)},
        {"measure": "Expectancy per trade (Rs)", "value": _num(g.expectancy)},
        {"measure": "Charges (Rs)", "value": _num(g.charges)},
        {"measure": "NET P&L (Rs)", "value": _num(g.net)},
        {"measure": "Avg minutes in trade", "value": _num(r.avg_minutes_in_trade, 0)},
    ]
    if track in OPTIONS_TRACKS:
        summary += [{"measure": label, "value": value} for label, value in r.expiry_facts()]
    outcomes = [{"outcome": k, "signals": v} for k, v in r.outcomes.most_common()]
    skips = [{"skip code": code, "count": n, "most common reason": reason}
             for code, n, reason in r.skip_reasons]
    by_hour = [{"hour (IST)": f"{h:02d}:00", "trades": grp.trades, "wins": grp.wins, "NET": _num(grp.net)}
               for h, grp in sorted(r.by_hour.items())]
    for row in summary:  # one text column, so the table shows "-" for "no data yet"
        row["value"] = "-" if row["value"] is None else str(row["value"])
    return {"summary": summary, "outcomes": outcomes, "skip reasons": skips, "by hour": by_hour}


def comparison_tables(repos: Any, first: date, last: date,
                      include_excluded: bool = False) -> dict[str, list[dict[str, Any]]]:
    c = build_comparison(repos, min(first, last), max(first, last), include_excluded)
    names = [SHORT_NAMES[t] for t in COMPARED]
    return {
        "comparison": [{"measure": m, **dict(zip(names, cells))} for m, *cells in comparison_rows(c)],
        "exit reasons": [{"exit reason": m, **dict(zip(names, cells))} for m, *cells in exit_reason_rows(c)],
    }
