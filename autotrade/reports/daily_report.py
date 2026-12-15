"""Today's paper trades and total P&L after charges, as a printable table.

Reads only from MongoDB (paper_trades, paper_orders, positions, audit_log).
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any

from pydantic import BaseModel

from autotrade.db.models import (EQUITY_TRACK, OPTIONS_C2_TRACK, OPTIONS_C3_TRACK, OPTIONS_C4_TRACK, OPTIONS_TRACK,
                                 PaperTrade, Position)
from autotrade.db.repositories import Repositories
from autotrade.engine.feed_health import format_duration, read_feed_downtime
from autotrade.engine.market_hours import ist_clock, ist_datetime


TRACK_TITLES = {EQUITY_TRACK: "EQUITY (Track A)", OPTIONS_TRACK: "NIFTY OPTIONS (Track C)",
                OPTIONS_C3_TRACK: "NIFTY OPTIONS C3 (EXPERIMENT: no stop-loss, no daily limit, paper only)",
                OPTIONS_C2_TRACK: "NIFTY OPTIONS C2 (automatic ATR stop + trailing target, paper only)",
                OPTIONS_C4_TRACK: "NIFTY OPTIONS C4 (trend continuation, stop and trailing like C2, paper only)"}
# Console-line events are saved as "<prefix>.skipped" in audit_log.
SKIPPED_EVENT = {EQUITY_TRACK: "engine.skipped", OPTIONS_TRACK: "options.skipped",
                 OPTIONS_C3_TRACK: "options_c3.skipped", OPTIONS_C2_TRACK: "options_c2.skipped",
                 OPTIONS_C4_TRACK: "options_c4.skipped"}


class DailyReport(BaseModel):
    trade_date: date
    track: str = EQUITY_TRACK
    trades: list[PaperTrade]
    entries: int  # paper positions opened that day
    still_open: list[Position]  # positions opened that day that are not closed
    skipped_signals: int
    # Price feed outages that day (14 Dec 2026): downtime is for the whole trader,
    # FEED_DOWN skips are this track's signals skipped because the feed was down.
    feed_downtime_seconds: float = 0.0
    feed_outages: int = 0
    feed_down_skips: int = 0

    @property
    def gross_pnl(self) -> float:
        return round(sum(t.gross_pnl for t in self.trades), 2)

    @property
    def charges(self) -> float:
        return round(sum(t.charges for t in self.trades), 2)

    @property
    def net_pnl(self) -> float:
        return round(sum(t.net_pnl for t in self.trades), 2)

    @property
    def wins(self) -> int:
        return sum(1 for t in self.trades if t.net_pnl > 0)


def build_daily_report(repos: Repositories, day: date, track: str = EQUITY_TRACK) -> DailyReport:
    start = ist_datetime(day, datetime.min.time())
    end = start + timedelta(days=1)
    trades = repos.paper_trades.find_between(start, end - timedelta(microseconds=1), track=track)
    still_open = [p for p in repos.positions.find_open(track=track) if start <= p.opened_at < end]
    skipped = repos.audit_log.count({"event": SKIPPED_EVENT[track],
                                     "timestamp": {"$gte": start, "$lt": end}})
    downtime, outages = read_feed_downtime(repos.system_state, day)
    feed_skips = repos.signals.count({"track": track, "skip_code": "FEED_DOWN",
                                      "timestamp": {"$gte": start, "$lt": end}})
    return DailyReport(
        trade_date=day, track=track, trades=trades,
        entries=repos.paper_orders.count_entries_between(start, end, track=track),
        still_open=still_open, skipped_signals=skipped,
        feed_downtime_seconds=downtime, feed_outages=outages, feed_down_skips=feed_skips,
    )


def _downtime(seconds: float, outages: int) -> str:
    if seconds <= 0 and not outages:
        return "none"
    return f"{format_duration(seconds)} ({outages} outage{'s' if outages != 1 else ''})"


def feed_lines(downtime_seconds: float, outages: int, feed_skips: int) -> list[str]:
    """Telegram summary lines about price feed outages."""
    return [f"Price feed down: {_downtime(downtime_seconds, outages)}", f"FEED_DOWN skips: {feed_skips}"]


def format_all_tracks(repos: Repositories, day: date, include_options: bool = True) -> str:
    """One report per track, each with its own totals (capital is separate)."""
    tracks = [EQUITY_TRACK] + ([OPTIONS_TRACK] if include_options else [])
    reports = [build_daily_report(repos, day, t) for t in tracks]
    if include_options:  # options_c2, options_c3 and options_c4 only when they did something that day
        for track in (OPTIONS_C2_TRACK, OPTIONS_C3_TRACK, OPTIONS_C4_TRACK):
            extra = build_daily_report(repos, day, track)
            if extra.trades or extra.entries or extra.still_open:
                reports.append(extra)
    return "\n\n".join(format_daily_report(r) for r in reports)


def _money(value: float, signed: bool = True) -> str:
    return f"{value:+,.2f}" if signed else f"{value:,.2f}"


def format_daily_report(report: DailyReport) -> str:
    title = f"PAPER TRADING REPORT — {report.trade_date:%A %d %b %Y} (times in IST)"
    if report.track != EQUITY_TRACK:
        title = f"PAPER TRADING REPORT — {TRACK_TITLES[report.track]} — {report.trade_date:%d %b %Y}"
    lines = [title, "=" * len(title)]
    if not report.trades:
        lines.append("No paper trades were closed on this day.")
    else:
        header = (f"{'#':>2}  {'SYMBOL':<11}{'SIDE':<6}{'QTY':>5}  {'ENTRY':>5} {'PRICE':>9}  "
                  f"{'EXIT':>5} {'PRICE':>9}  {'REASON':<19}{'GROSS':>10}{'CHARGES':>9}{'NET':>10}")
        lines += [header, "-" * len(header)]
        for n, t in enumerate(report.trades, start=1):
            lines.append(
                f"{n:>2}  {t.symbol:<11}{t.direction:<6}{t.quantity:>5}  "
                f"{ist_clock(t.entry_time):>5} {t.entry_price:>9.2f}  "
                f"{ist_clock(t.exit_time):>5} {t.exit_price:>9.2f}  {t.exit_reason:<19}"
                f"{_money(t.gross_pnl):>10}{_money(t.charges, False):>9}{_money(t.net_pnl):>10}")
        lines.append("-" * len(header))
    count = len(report.trades)
    lines += [
        "",
        f"Closed trades : {count}  (winners {report.wins}, losers {count - report.wins})",
        f"Entries opened: {report.entries}",
        f"Skipped trades: {report.skipped_signals} (see the console log / audit_log for reasons)",
        f"Feed downtime : {_downtime(report.feed_downtime_seconds, report.feed_outages)}",
        f"FEED_DOWN     : {report.feed_down_skips} signal(s) skipped because the price feed was down",
        f"Gross P&L     : Rs {_money(report.gross_pnl)}",
        f"Charges       : Rs {_money(report.charges, False)}",
        f"NET P&L       : Rs {_money(report.net_pnl)}  (after all charges)",
    ]
    if report.still_open:
        names = ", ".join(p.symbol for p in report.still_open)
        lines.append(f"STILL OPEN    : {names} — start the paper trader to manage/close them.")
    return "\n".join(lines)


def format_memory_summary(executor: Any, day: date, reason: str) -> str:
    """Short end-of-day summary from the trader's MEMORY, used when MongoDB
    can't be read for the full report. Run scripts/daily_report.py later."""
    title = f"PAPER TRADING SUMMARY (from memory) — {day:%A %d %b %Y}"
    lines = [title, "=" * len(title), f"The full report could not be read from MongoDB: {reason}"]
    if executor is not None:
        lines += [
            f"Entries opened: {executor.trades_today}",
            f"NET P&L       : Rs {_money(executor.realised_pnl_today)}  (after all charges, closed trades)",
        ]
        if executor.open_positions:
            lines.append(f"STILL OPEN    : {', '.join(sorted(executor.open_positions))}")
    lines.append(r"When MongoDB is reachable again, run:  .\.venv\Scripts\python.exe scripts\daily_report.py")
    return "\n".join(lines)
