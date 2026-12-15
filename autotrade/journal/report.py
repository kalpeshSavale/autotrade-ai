"""Journal report: how the strategy really performed over a date range, per track.

Shows signals vs entries, why signals were skipped, win rate, average win and
loss, expectancy per trade, charges, net P&L, results by hour of day (IST) and
by symbol, and the average MFE/MAE. Works on old records too: anything a
record does not have (e.g. MFE/MAE on trades saved before the journal) is
simply left out of that average, and the report says how many records had it.

Days listed in stats_exclusions for the track are left out by default (the report
says which and why); include_excluded=True counts them again.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any, Iterable

from autotrade.db.models import (EQUITY_TRACK, OPTIONS_C2_TRACK, OPTIONS_C3_TRACK, OPTIONS_C4_TRACK, OPTIONS_TRACK,
                                 OPTIONS_TRACKS, PaperTrade, Signal)
from autotrade.journal.exclusions import Exclusions, load_exclusions
from autotrade.journal.expiry_day import bought_same_day_expiry, days_text, entry_day, expiry_days
from autotrade.timeutils import IST, UTC

TRACK_TITLES = {EQUITY_TRACK: "EQUITY (Track A)", OPTIONS_TRACK: "NIFTY OPTIONS (Track C)",
                OPTIONS_C3_TRACK: "NIFTY OPTIONS C3 (EXPERIMENT: no stop-loss, no daily limit)",
                OPTIONS_C2_TRACK: "NIFTY OPTIONS C2 (automatic ATR stop + trailing target)",
                OPTIONS_C4_TRACK: "NIFTY OPTIONS C4 (trend continuation, stop and trailing like C2)"}
NO_OUTCOME = "NOT RECORDED"  # signals saved before the journal existed


@dataclass
class Group:
    """Totals for a set of trades (all trades, one hour, one symbol...)."""

    trades: int = 0
    wins: int = 0
    gross: float = 0.0
    charges: float = 0.0
    net: float = 0.0
    win_total: float = 0.0
    loss_total: float = 0.0

    def add(self, trade: PaperTrade) -> None:
        self.trades += 1
        self.gross += trade.gross_pnl
        self.charges += trade.charges
        self.net += trade.net_pnl
        if trade.net_pnl > 0:
            self.wins += 1
            self.win_total += trade.net_pnl
        else:
            self.loss_total += trade.net_pnl

    @property
    def losses(self) -> int:
        return self.trades - self.wins

    @property
    def win_rate(self) -> float | None:
        return self.wins / self.trades * 100 if self.trades else None

    @property
    def avg_win(self) -> float | None:
        return self.win_total / self.wins if self.wins else None

    @property
    def avg_loss(self) -> float | None:
        return self.loss_total / self.losses if self.losses else None

    @property
    def expectancy(self) -> float | None:
        """Average net result per trade = win rate x avg win + loss rate x avg loss."""
        return self.net / self.trades if self.trades else None


def _mean(values: Iterable[float | None]) -> tuple[float | None, int]:
    present = [v for v in values if v is not None]
    return (sum(present) / len(present) if present else None), len(present)


@dataclass
class JournalReport:
    track: str
    first_day: date
    last_day: date
    signals: list[Signal]
    trades: list[PaperTrade]
    entries: int  # filled paper ENTRY orders in the range
    totals: Group = field(default_factory=Group)
    by_hour: dict[int, Group] = field(default_factory=dict)
    by_symbol: dict[str, Group] = field(default_factory=dict)
    exclusions: Exclusions | None = None
    expiry_days: set[date] = field(default_factory=set)  # options tracks: expiry days in the range

    @property
    def outcomes(self) -> Counter[str]:
        return Counter(s.outcome or NO_OUTCOME for s in self.signals)

    @property
    def skip_reasons(self) -> list[tuple[str, int, str]]:
        """(category, count, most common exact reason), most frequent first."""
        skipped = [s for s in self.signals if s.outcome == "SKIPPED"]
        counts = Counter(s.skip_code or "OTHER" for s in skipped)
        examples: dict[str, Counter[str]] = defaultdict(Counter)
        for s in skipped:
            examples[s.skip_code or "OTHER"][s.skip_reason or ""] += 1
        return [(code, n, examples[code].most_common(1)[0][0]) for code, n in counts.most_common()]

    def expiry_facts(self) -> list[tuple[str, str]]:
        """Options tracks only: expiry days in the period and what was bought on them."""
        return [("Expiry days in this period", days_text(self.expiry_days)),
                ("Trades opened on an expiry day", str(sum(entry_day(t) in self.expiry_days for t in self.trades))),
                ("... that expired the same day", str(sum(bought_same_day_expiry(t) for t in self.trades)))]

    def average(self, name: str) -> tuple[float | None, int]:
        return _mean(getattr(t, name) for t in self.trades)

    @property
    def avg_minutes_in_trade(self) -> float | None:
        values = [(t.exit_time - t.entry_time).total_seconds() / 60 for t in self.trades]
        return sum(values) / len(values) if values else None

    @property
    def versions(self) -> Counter[str]:
        return Counter(t.strategy_version_id or "none (older records)" for t in self.trades)


def _day_bounds(first_day: date, last_day: date) -> tuple[datetime, datetime]:
    start = datetime.combine(first_day, time(0, 0), IST).astimezone(UTC)
    end = datetime.combine(last_day + timedelta(days=1), time(0, 0), IST).astimezone(UTC)
    return start, end


def group_key(trade: PaperTrade) -> str:
    """Equity: the stock. Options: CE or PE (each contract is a different symbol)."""
    if trade.track in OPTIONS_TRACKS and trade.details.get("option_type"):
        return str(trade.details["option_type"])
    return trade.symbol


def build_journal_report(repos: Any, first_day: date, last_day: date,
                         track: str = EQUITY_TRACK, include_excluded: bool = False) -> JournalReport:
    start, end = _day_bounds(first_day, last_day)
    last_moment = end - timedelta(microseconds=1)
    excl = load_exclusions(repos, track, first_day, last_day, include=include_excluded)
    trades = excl.keep(repos.paper_trades.find_between(start, last_moment, track=track), lambda t: t.exit_time)
    signals = excl.keep(repos.signals.find_between(start, last_moment, track=track), lambda s: s.timestamp)
    entries = repos.paper_orders.count_entries_between(start, end, track=track)
    for day in excl.days:
        if excl.skips(day):
            day_start, day_end = _day_bounds(day, day)
            entries -= repos.paper_orders.count_entries_between(day_start, day_end, track=track)
    report = JournalReport(track=track, first_day=first_day, last_day=last_day, signals=signals,
                           trades=trades, entries=entries, exclusions=excl)
    if track in OPTIONS_TRACKS:
        report.expiry_days = expiry_days(repos, first_day, last_day, trades)
    for trade in trades:
        report.totals.add(trade)
        hour = trade.entry_time.astimezone(IST).hour
        report.by_hour.setdefault(hour, Group()).add(trade)
        report.by_symbol.setdefault(group_key(trade), Group()).add(trade)
    return report


# ---------------------------------------------------------------- text

def _rs(value: float | None, signed: bool = True) -> str:
    if value is None:
        return "-"
    sign = ("+" if value >= 0 else "-") if signed else ("-" if value < 0 else "")
    return f"Rs {sign}{abs(value):,.2f}"


def _pct(value: float | None, digits: int = 1) -> str:
    return "-" if value is None else f"{value:.{digits}f}%"


def _group_line(label: str, g: Group) -> str:
    return (f"  {label:<14} {g.trades:>4} trades  win {_pct(g.win_rate, 0):>5}  "
            f"net {_rs(g.net):>14}  per trade {_rs(g.expectancy):>13}")


def format_journal_report(r: JournalReport) -> str:
    title = TRACK_TITLES.get(r.track, r.track)
    days = r.first_day.strftime("%d %b %Y") if r.first_day == r.last_day else \
        f"{r.first_day:%d %b %Y} to {r.last_day:%d %b %Y}"
    t = r.totals
    out = ["=" * 76, f"TRADE JOURNAL — {title} — {days} (times IST, paper trading)", "=" * 76]
    note = r.exclusions.note() if r.exclusions else None
    if note:
        out.append(note)

    outcomes = r.outcomes
    out += ["SIGNALS", f"  Signals        : {len(r.signals)}",
            f"  Entered        : {outcomes.get('ENTERED', 0)}",
            f"  Skipped        : {outcomes.get('SKIPPED', 0)}"]
    if outcomes.get("PENDING"):
        out.append(f"  No outcome yet : {outcomes['PENDING']} (e.g. the trader stopped before the fill)")
    if outcomes.get(NO_OUTCOME):
        out.append(f"  Older records  : {outcomes[NO_OUTCOME]} signal(s) saved before the journal "
                   f"(outcome not recorded)")
    out.append(f"  Paper entries  : {r.entries} (filled entry orders)")
    if r.skip_reasons:
        out.append("SKIP REASONS")
        for code, count, example in r.skip_reasons:
            out.append(f"  {code:<20} {count:>4}  e.g. \"{example}\"")

    if r.track in OPTIONS_TRACKS:
        out += ["EXPIRY DAY", *(f"  {label:<30}: {value}" for label, value in r.expiry_facts())]

    out += ["RESULTS (after charges)", f"  Closed trades  : {t.trades} ({t.wins} won, {t.losses} lost)",
            f"  Win rate       : {_pct(t.win_rate)}",
            f"  Average win    : {_rs(t.avg_win)}", f"  Average loss   : {_rs(t.avg_loss)}",
            f"  Expectancy     : {_rs(t.expectancy)} per trade",
            f"  Gross P&L      : {_rs(t.gross)}", f"  Total charges  : {_rs(t.charges, signed=False)}",
            f"  NET P&L        : {_rs(t.net)}"]
    minutes = r.avg_minutes_in_trade
    if minutes is not None:
        out.append(f"  Avg time held  : {minutes:.0f} minutes")

    if t.trades:
        mfe_pct, n = r.average("mfe_pct")
        mae_pct, _ = r.average("mae_pct")
        mfe_rs, _ = r.average("mfe_rupees")
        mae_rs, _ = r.average("mae_rupees")
        slip, n_slip = r.average("slippage_cost")
        out.append("PRICE MOVES WHILE OPEN")
        if n:
            out += [f"  Avg MFE (best) : {_pct(mfe_pct, 2)} = {_rs(mfe_rs, signed=False)}  ({n} of {t.trades} trades)",
                    f"  Avg MAE (worst): {_pct(mae_pct, 2)} = {_rs(mae_rs, signed=False)}"]
        else:
            out.append("  MFE/MAE        : not recorded for these trades (older records)")
        if n_slip:
            out.append(f"  Avg slippage   : {_rs(slip, signed=False)} per trade ({n_slip} trades)")

        out.append("BY HOUR OF ENTRY (IST)")
        for hour in sorted(r.by_hour):
            out.append(_group_line(f"{hour:02d}:00-{hour:02d}:59", r.by_hour[hour]))
        out.append("BY SYMBOL" if r.track not in OPTIONS_TRACKS else "BY OPTION TYPE")
        for key, group in sorted(r.by_symbol.items(), key=lambda kv: (-kv[1].net, kv[0])):
            out.append(_group_line(key, group))
        out.append("STRATEGY VERSIONS")
        for version, count in r.versions.most_common():
            out.append(f"  {version:<28} {count:>4} trades")
    else:
        out.append("  No closed trades in this period.")
    return "\n".join(out)
