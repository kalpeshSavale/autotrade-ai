"""Side-by-side comparison of the options paper tracks (options_c, c2 and c3 use the same signals):

  options_c   fixed premium stop-loss (Rs per lot) and a fixed target
  options_c2  automatic stop from the futures ATR + a trailing target
  options_c3  EXPERIMENT: no stop-loss, no target, no daily limit
  options_c4  DIFFERENT entries (trend continuation), the same kind of exits as options_c2

Between options_c, c2 and c3 the difference is mostly the effect of the exit rules; between
options_c2 and options_c4 it is mostly the effect of the entry rules. For each
track: trades, win rate, average win / loss, largest win, largest loss, worst day,
expectancy, total charges, net P&L, exit reasons, average time in trade and MFE /
MAE (the best / worst move while the trade was open). Every number shows its
sample size; below MIN_TRADES trades per track a warning says the comparison is
not meaningful yet.
Days listed in stats_exclusions are left out per track by default (the report
says which).

options_c3 is a PAPER experiment: never use these numbers as the basis for
live trading rules without a separate review.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from autotrade.db.models import OPTIONS_C2_TRACK, OPTIONS_C3_TRACK, OPTIONS_C4_TRACK, OPTIONS_TRACK, PaperTrade
from autotrade.journal.exclusions import Exclusions
from autotrade.journal.expiry_day import bought_same_day_expiry, days_text, entry_day, expiry_days
from autotrade.journal.options_report import EXIT_LABELS, MIN_TRADES, load_counted_trades
from autotrade.journal.report import Group, _pct, _rs
from autotrade.timeutils import IST

COMPARED = (OPTIONS_TRACK, OPTIONS_C2_TRACK, OPTIONS_C3_TRACK, OPTIONS_C4_TRACK)
SHORT_NAMES = {OPTIONS_TRACK: "options_c (SL)", OPTIONS_C2_TRACK: "options_c2 (ATR+trail)",
               OPTIONS_C3_TRACK: "options_c3 (no SL)", OPTIONS_C4_TRACK: "options_c4 (trend)"}
COLUMN = 22


@dataclass
class TrackStats:
    track: str
    trades: list[PaperTrade]
    exclusions: Exclusions | None = field(default=None, compare=False)

    @property
    def group(self) -> Group:
        g = Group()
        for t in self.trades:
            g.add(t)
        return g

    @property
    def largest_loss(self) -> float | None:
        losses = [t.net_pnl for t in self.trades if t.net_pnl < 0]
        return min(losses) if losses else None

    @property
    def day_results(self) -> dict[date, float]:
        days: dict[date, float] = defaultdict(float)
        for t in self.trades:
            days[t.exit_time.astimezone(IST).date()] += t.net_pnl
        return dict(days)

    @property
    def largest_win(self) -> float | None:
        wins = [t.net_pnl for t in self.trades if t.net_pnl > 0]
        return max(wins) if wins else None

    @property
    def worst_day(self) -> tuple[date, float] | None:
        days = self.day_results
        if not days:
            return None
        day = min(days, key=lambda d: days[d])
        return day, round(days[day], 2)

    @property
    def exit_reasons(self) -> Counter[str]:
        return Counter(t.exit_reason for t in self.trades)

    @property
    def avg_minutes(self) -> float | None:
        if not self.trades:
            return None
        return sum((t.exit_time - t.entry_time).total_seconds() for t in self.trades) / 60 / len(self.trades)

    def mfe(self) -> tuple[float | None, float | None, int]:
        """(average MFE, best MFE, how many trades had it) in rupees."""
        values = [t.mfe_rupees for t in self.trades if t.mfe_rupees is not None]
        if not values:
            return None, None, 0
        return sum(values) / len(values), max(values), len(values)

    def mae(self) -> tuple[float | None, float | None, int]:
        """(average MAE, worst MAE, how many trades had it) in rupees."""
        values = [t.mae_rupees for t in self.trades if t.mae_rupees is not None]
        if not values:
            return None, None, 0
        return sum(values) / len(values), max(values), len(values)


@dataclass
class Comparison:
    first_day: date
    last_day: date
    stats: dict[str, TrackStats]
    expiry_days: set[date] = field(default_factory=set)


def build_comparison(repos: Any, first_day: date, last_day: date, include_excluded: bool = False) -> Comparison:
    stats = {}
    for track in COMPARED:
        trades, excl = load_counted_trades(repos, first_day, last_day, track, include_excluded)
        stats[track] = TrackStats(track, trades, excl)
    days = expiry_days(repos, first_day, last_day, [t for s in stats.values() for t in s.trades])
    return Comparison(first_day, last_day, stats, days)


def exclusion_notes(c: Comparison) -> list[str]:
    """One 'options_c (SL) — Excluded: ...' line per track that has excluded days."""
    notes = []
    for track in COMPARED:
        excl = c.stats[track].exclusions
        note = excl.note() if excl else None
        if note:
            notes.append(f"{SHORT_NAMES[track]} — {note}")
    return notes


def _cell(value: Any) -> str:
    return "-" if value is None else str(value)


def format_comparison(c: Comparison) -> str:
    days = c.first_day.strftime("%d %b %Y") if c.first_day == c.last_day else \
        f"{c.first_day:%d %b %Y} to {c.last_day:%d %b %Y}"
    out = ["=" * 124, f"OPTIONS COMPARISON — {' vs '.join(COMPARED)} — {days} (IST, paper trading)",
           "options_c2 = automatic stop (futures ATR or signal candle) + premium hard cap + trailing target.",
           "options_c3 = EXPERIMENT: no stop-loss, no target, no daily limit, paper only.",
           "options_c4 = trend continuation entries (pullback to EMA 9), exits like options_c2.",
           f"Options expiry days in this period: {days_text(c.expiry_days)}",
           "Never use these results for live trading rules without a separate review.", "=" * 124]
    out += exclusion_notes(c)
    for track in COMPARED:
        n = len(c.stats[track].trades)
        if n < MIN_TRADES:
            out.append(f"WARNING: {SHORT_NAMES[track]} has only {n} closed trade(s) — fewer than "
                       f"{MIN_TRADES}. Not statistically meaningful yet.")

    width = 32
    header = f"  {'':<{width}}" + "".join(f" {SHORT_NAMES[t]:>{COLUMN}}" for t in COMPARED)
    out += [header, "  " + "-" * (len(header) - 2)]
    out += [f"  {label:<{width}}" + "".join(f" {x:>{COLUMN}}" for x in cells) for label, *cells in comparison_rows(c)]
    out.append("  EXIT REASONS (count, % of the track's trades)")
    reasons = exit_reason_rows(c)
    out += [f"    {label:<{width - 2}}" + "".join(f" {x:>{COLUMN}}" for x in cells) for label, *cells in reasons]
    if not reasons:
        out.append("    no closed trades in this period")
    return "\n".join(out)


def comparison_rows(c: Comparison) -> list[tuple[str, ...]]:
    """(measure, one cell per track in COMPARED) rows: used by the text report and the control panel."""
    stats = [c.stats[t] for t in COMPARED]
    rows: list[tuple[str, ...]] = []

    def row(label: str, fn: Any) -> None:
        rows.append((label, *(_cell(fn(s)) for s in stats)))

    def with_n(value: float | None, n: int) -> str | None:
        return f"{_rs(value)} (n={n})" if value is not None else None

    def worst_day(s: TrackStats) -> str | None:
        w = s.worst_day
        return f"{_rs(w[1])} ({w[0]:%d %b})" if w else None

    def excursion(s: TrackStats, kind: str, which: int) -> str | None:
        values = s.mfe() if kind == "mfe" else s.mae()
        if not values[2]:
            return None
        return f"{_rs(values[0], signed=False)} (n={values[2]})" if which == 0 else _rs(values[1], signed=False)

    row("Trades (sample size)", lambda s: s.group.trades)
    row("Won / lost", lambda s: f"{s.group.wins} / {s.group.losses}")
    row("Win rate", lambda s: _pct(s.group.win_rate))
    row("Average win", lambda s: with_n(s.group.avg_win, s.group.wins))
    row("Average loss", lambda s: with_n(s.group.avg_loss, s.group.losses))
    row("Largest single win", lambda s: _rs(s.largest_win) if s.largest_win is not None else None)
    row("Largest single loss", lambda s: _rs(s.largest_loss) if s.largest_loss is not None else None)
    row("Worst day", worst_day)
    row("Days traded", lambda s: len(s.day_results))
    row("Expectancy per trade", lambda s: _rs(s.group.expectancy))
    row("Total charges", lambda s: _rs(s.group.charges, signed=False))
    row("NET P&L (after charges)", lambda s: _rs(s.group.net))
    row("Trades on an expiry day", lambda s: sum(entry_day(t) in c.expiry_days for t in s.trades))
    row("Same-day-expiry contracts bought", lambda s: sum(bought_same_day_expiry(t) for t in s.trades))
    row("Avg time in trade", lambda s: f"{s.avg_minutes:.0f} min" if s.avg_minutes is not None else None)
    row("Avg MFE (best move in favour)", lambda s: excursion(s, "mfe", 0))
    row("Avg MAE (worst move against)", lambda s: excursion(s, "mae", 0))
    row("Worst MAE", lambda s: excursion(s, "mae", 1))
    return rows


def exit_reason_rows(c: Comparison) -> list[tuple[str, ...]]:
    """(exit reason, one "count (%)" cell per track in COMPARED), most frequent first."""
    stats = [c.stats[t] for t in COMPARED]
    reasons = sorted({r for s in stats for r in s.exit_reasons},
                     key=lambda r: (-sum(s.exit_reasons[r] for s in stats), r))
    result = []
    for reason in reasons:
        cells = []
        for s in stats:
            n, total = s.exit_reasons[reason], len(s.trades)
            cells.append(f"{n} ({n / total * 100:.0f}%)" if total else "0")
        result.append((EXIT_LABELS.get(reason, reason), *cells))
    return result
