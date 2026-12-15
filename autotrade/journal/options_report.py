"""Options journal report (Track C, options_c2, options_c4 or the options_c3 experiment) for a date range.

Results (trades, win rate, average win/loss, expectancy, charges, net P&L),
broken down by exit reason, CE vs PE, hour of entry, days to expiry and expiry day; the
average bid/ask spread and slippage cost; the average change in ESTIMATED
implied volatility; and a rough "loss attribution" for every losing trade.

LOSS ATTRIBUTION (an estimate, checked in this order):
  1. costs          the premium did not fall (gross P&L >= 0) but charges and
                    spread made the trade a loser
  2. not enough data futures prices were not recorded (older trades)
  3. direction wrong the futures moved AGAINST the option by more than
                    FLAT_BAND_PCT (CE: futures fell; PE: futures rose)
  4. IV drop        estimated IV fell by at least IV_DROP_POINTS
  5. time decay     futures flat (within +/- FLAT_BAND_PCT) and IV did not
                    drop: the premium fell because time passed
  6. other          futures moved in favour, IV did not drop, premium still fell
Every number comes with its sample size; below MIN_TRADES trades a warning
says the results are not yet meaningful.
Days listed in stats_exclusions are left out by default (the report says which).
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from autotrade.db.models import OPTIONS_C2_TRACK, OPTIONS_C3_TRACK, OPTIONS_C4_TRACK, OPTIONS_TRACK, PaperTrade
from autotrade.journal.exclusions import Exclusions, load_exclusions
from autotrade.journal.expiry_day import SAME_DAY, days_text, expiry_days, trade_label
from autotrade.journal.report import Group, _day_bounds, _pct, _rs
from autotrade.timeutils import IST

MIN_TRADES = 30
FLAT_BAND_PCT = 0.10  # futures move within +/-0.10% counts as "flat"
IV_DROP_POINTS = 1.0  # IV down by 1 percentage point or more counts as an "IV drop"

EXIT_LABELS = {"STOP_LOSS": "SL (stop-loss)", "TARGET": "target", "TIME_STOP": "time stop",
               "OPPOSITE_CROSS": "opposite cross", "SQUARE_OFF": "15:15 square-off",
               "KILL_SWITCH": "kill switch", "DAILY_LOSS": "daily loss stop",
               "STALE_PREVIOUS_DAY": "left over from an earlier day",
               "TRACK_DISABLED": "track switched off (error)",
               # options_c2 and options_c4
               "AUTO_STOP": "ATR auto stop (futures)", "SIGNAL_CANDLE_STOP": "signal-candle stop",
               "HARD_CAP": "premium hard cap", "BREAKEVEN_STOP": "breakeven stop", "TRAIL_STOP": "trailing stop",
               "STOP_STATE_LOST": "stop state lost (restart)"}
TRACK_NAMES = {OPTIONS_TRACK: "NIFTY OPTIONS (Track C)",
               OPTIONS_C2_TRACK: "NIFTY OPTIONS C2 (automatic ATR stop + trailing target)",
               OPTIONS_C3_TRACK: "NIFTY OPTIONS C3 (EXPERIMENT: no stop-loss, no daily limit)",
               OPTIONS_C4_TRACK: "NIFTY OPTIONS C4 (trend continuation, stop and trailing like C2)"}
COSTS, NO_DATA, DIRECTION, IV_DROP, TIME_DECAY, OTHER = (
    "costs (charges/spread)", "not enough data", "direction wrong", "IV drop", "time decay", "other")


def _get(trade: PaperTrade, *keys: str) -> Any:
    value: Any = trade.details
    for key in keys:
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


def attribute_loss(trade: PaperTrade) -> str:
    """Why did this losing trade lose? (an estimate; see the module docstring)"""
    if trade.gross_pnl >= 0:
        return COSTS
    move = _get(trade, "futures_move_pct")
    if move is None:
        return NO_DATA
    option_type = _get(trade, "option_type")
    if (option_type == "CE" and move < -FLAT_BAND_PCT) or (option_type == "PE" and move > FLAT_BAND_PCT):
        return DIRECTION
    iv_change = _get(trade, "iv_change_pct_points")
    if iv_change is not None and iv_change <= -IV_DROP_POINTS:
        return IV_DROP
    if abs(move) <= FLAT_BAND_PCT:
        return TIME_DECAY
    return OTHER


def _mean(values: list[float | None]) -> tuple[float | None, int]:
    present = [float(v) for v in values if v is not None]
    return (sum(present) / len(present) if present else None), len(present)


def dte_bucket(trade: PaperTrade) -> str:
    days = _get(trade, "entry", "days_to_expiry")
    if days is None:
        return "unknown"
    if days == 0:
        return "0 (expiry day)"
    if days >= 5:
        return "5+ days"
    return f"{days} day" if days == 1 else f"{days} days"


@dataclass
class OptionsReport:
    first_day: date
    last_day: date
    trades: list[PaperTrade]
    track: str = OPTIONS_TRACK
    totals: Group = field(default_factory=Group)
    by_exit: dict[str, Group] = field(default_factory=dict)
    by_type: dict[str, Group] = field(default_factory=dict)
    by_hour: dict[int, Group] = field(default_factory=dict)
    by_dte: dict[str, Group] = field(default_factory=dict)
    exclusions: Exclusions | None = None
    by_expiry_day: dict[str, Group] = field(default_factory=dict)
    expiry_days: set[date] = field(default_factory=set)  # options expiry days in the period

    @property
    def losers(self) -> list[PaperTrade]:
        return [t for t in self.trades if t.net_pnl < 0]

    @property
    def attribution(self) -> Counter[str]:
        return Counter(attribute_loss(t) for t in self.losers)

    def average(self, *keys: str) -> tuple[float | None, int]:
        return _mean([_get(t, *keys) for t in self.trades])

    def average_field(self, name: str) -> tuple[float | None, int]:
        return _mean([getattr(t, name) for t in self.trades])


def load_trades(repos: Any, first_day: date, last_day: date, track: str = OPTIONS_TRACK) -> list[PaperTrade]:
    start, end = _day_bounds(first_day, last_day)
    return repos.paper_trades.find_between(start, end - timedelta(microseconds=1), track=track)


def load_counted_trades(repos: Any, first_day: date, last_day: date, track: str,
                        include_excluded: bool = False) -> tuple[list[PaperTrade], Exclusions]:
    """The trades the statistics count (excluded days left out unless include_excluded)."""
    excl = load_exclusions(repos, track, first_day, last_day, include=include_excluded)
    return excl.keep(load_trades(repos, first_day, last_day, track), lambda t: t.exit_time), excl


def build_options_report(repos: Any, first_day: date, last_day: date,
                         track: str = OPTIONS_TRACK, include_excluded: bool = False) -> OptionsReport:
    trades, excl = load_counted_trades(repos, first_day, last_day, track, include_excluded)
    report = OptionsReport(first_day=first_day, last_day=last_day, trades=trades, track=track, exclusions=excl,
                           expiry_days=expiry_days(repos, first_day, last_day, trades))
    for t in trades:
        report.totals.add(t)
        report.by_exit.setdefault(t.exit_reason, Group()).add(t)
        report.by_type.setdefault(_get(t, "option_type") or "unknown", Group()).add(t)
        report.by_hour.setdefault(t.entry_time.astimezone(IST).hour, Group()).add(t)
        report.by_dte.setdefault(dte_bucket(t), Group()).add(t)
        report.by_expiry_day.setdefault(trade_label(t, report.expiry_days), Group()).add(t)
    return report


# ---------------------------------------------------------------- text

def _row(label: str, g: Group) -> str:
    return (f"  {label:<26} n={g.trades:<4} win {_pct(g.win_rate, 0):>5}  avg win {_rs(g.avg_win):>12}  "
            f"avg loss {_rs(g.avg_loss):>12}  net {_rs(g.net):>13}")


def _num(value: float | None, digits: int = 2, signed: bool = False) -> str:
    if value is None:
        return "-"
    return f"{value:+.{digits}f}" if signed else f"{value:.{digits}f}"


def format_options_report(r: OptionsReport) -> str:
    days = r.first_day.strftime("%d %b %Y") if r.first_day == r.last_day else \
        f"{r.first_day:%d %b %Y} to {r.last_day:%d %b %Y}"
    t = r.totals
    out = ["=" * 78, f"OPTIONS JOURNAL — {TRACK_NAMES.get(r.track, r.track)} — {days} (IST, paper trading)",
           "=" * 78]
    note = r.exclusions.note() if r.exclusions else None
    if note:
        out.append(note)
    if t.trades < MIN_TRADES:
        out.append(f"WARNING: only {t.trades} closed trade(s) — fewer than {MIN_TRADES}. These numbers are "
                   f"NOT statistically meaningful yet; treat them as anecdotes.")
    out.append(f"Options expiry days in this period: {days_text(r.expiry_days)}")
    out += ["RESULTS (after charges)",
            f"  Trades         : {t.trades} ({t.wins} won, {t.losses} lost)",
            f"  Win rate       : {_pct(t.win_rate)}",
            f"  Average win    : {_rs(t.avg_win)}   Average loss: {_rs(t.avg_loss)}",
            f"  Expectancy     : {_rs(t.expectancy)} per trade",
            f"  Gross P&L      : {_rs(t.gross)}",
            f"  Charges        : {_rs(t.charges, signed=False)}",
            f"  NET P&L        : {_rs(t.net)}"]
    if not t.trades:
        out.append("  No closed options trades in this period.")
        return "\n".join(out)

    out.append("BY EXIT REASON")
    for reason, g in sorted(r.by_exit.items(), key=lambda kv: -kv[1].trades):
        out.append(_row(EXIT_LABELS.get(reason, reason), g))
    out.append("CE vs PE")
    for kind in sorted(r.by_type):
        out.append(_row({"CE": "CE (calls)", "PE": "PE (puts)"}.get(kind, kind), r.by_type[kind]))
    out.append("BY HOUR OF ENTRY (IST)")
    for hour in sorted(r.by_hour):
        out.append(_row(f"{hour:02d}:00-{hour:02d}:59", r.by_hour[hour]))
    out.append("BY DAYS TO EXPIRY (at entry)")
    for bucket in sorted(r.by_dte):
        out.append(_row(bucket, r.by_dte[bucket]))
    same_day = r.by_expiry_day[SAME_DAY].trades if SAME_DAY in r.by_expiry_day else 0
    out.append(f"EXPIRY DAY — contracts bought on the day they expire: {same_day}")
    for label in sorted(r.by_expiry_day):
        out.append(_row(label, r.by_expiry_day[label]))

    spread_in, n_in = r.average("entry", "spread")
    spread_in_pct, _ = r.average("entry", "spread_pct")
    spread_out, n_out = r.average("exit", "spread")
    spread_out_pct, _ = r.average("exit", "spread_pct")
    slip, n_slip = r.average_field("slippage_cost")
    out += ["COSTS",
            f"  Avg spread at entry : {_num(spread_in)} ({_num(spread_in_pct)}% of mid)  n={n_in}",
            f"  Avg spread at exit  : {_num(spread_out)} ({_num(spread_out_pct)}% of mid)  n={n_out}",
            f"  Avg slippage cost   : {_rs(slip, signed=False)} per trade  n={n_slip}",
            f"  Avg charges         : {_rs(t.charges / t.trades, signed=False)} per trade  n={t.trades}"]

    iv_in, n_iv_in = r.average("entry", "iv_estimated_pct")
    iv_out, n_iv_out = r.average("exit", "iv_estimated_pct")
    iv_change, n_iv = r.average("iv_change_pct_points")
    mfe, n_mfe = r.average_field("mfe_rupees")
    mae, _ = r.average_field("mae_rupees")
    fut, n_fut = r.average("futures_move_pct")
    minutes = sum((x.exit_time - x.entry_time).total_seconds() for x in r.trades) / 60 / t.trades
    out += ["VOLATILITY (ESTIMATED, Black-Scholes — see iv_model on each trade)",
            f"  Avg IV at entry     : {_num(iv_in)}%  n={n_iv_in}",
            f"  Avg IV at exit      : {_num(iv_out)}%  n={n_iv_out}",
            f"  Avg IV change       : {_num(iv_change, signed=True)} pts  n={n_iv}",
            "TRADE PATH",
            f"  Avg time in trade   : {minutes:.0f} minutes  n={t.trades}",
            f"  Avg premium MFE     : {_rs(mfe, signed=False)}  MAE: {_rs(mae, signed=False)}  n={n_mfe}",
            f"  Avg futures move    : {_num(fut, 3, signed=True)}%  n={n_fut}"]

    if r.track in (OPTIONS_C2_TRACK, OPTIONS_C4_TRACK):
        out += c2_stop_lines(r.trades, r.track)

    losers = r.losers
    out.append(f"LOSS ATTRIBUTION (ESTIMATE) — {len(losers)} losing trade(s); flat = futures within "
               f"+/-{FLAT_BAND_PCT:g}%, IV drop = {IV_DROP_POINTS:g}+ points")
    for category, count in r.attribution.most_common():
        out.append(f"  {category:<24} {count:>3}  ({count / len(losers) * 100:.0f}% of losers)")
    for trade in losers:
        out.append(f"    {trade.entry_time.astimezone(IST):%d %b %H:%M} {trade.symbol:<22} "
                   f"{EXIT_LABELS.get(trade.exit_reason, trade.exit_reason):<16} net {_rs(trade.net_pnl):>11}  "
                   f"futures {_num(_get(trade, 'futures_move_pct'), 3, signed=True)}%  "
                   f"IV {_num(_get(trade, 'iv_change_pct_points'), signed=True)} pts"
                   f"  -> {attribute_loss(trade)}")
    return "\n".join(out)


def c2_stop_lines(trades: list[PaperTrade], track: str = OPTIONS_C2_TRACK) -> list[str]:
    """options_c2 / options_c4: the automatic stop and the trailing stop, from each trade's saved plan."""
    plans = [(t, t.details["plan"]) for t in trades if isinstance(t.details.get("plan"), dict)]
    out = [f"AUTO STOP AND TRAILING ({track}) — {len(plans)} of {len(trades)} trade(s) have the stop record"]
    if not plans:
        return out
    atr, n = _mean([p.get("atr") for _, p in plans])
    points, _ = _mean([p.get("stop_points") for _, p in plans])
    risk, _ = _mean([p.get("risk_r") for _, p in plans])
    peak, _ = _mean([p.get("peak_gain") for _, p in plans])
    in_r, n_r = _mean([t.net_pnl / p["risk_r"] for t, p in plans if p.get("risk_r")])
    clamped = sum(1 for _, p in plans if p.get("clamped"))
    breakeven = sum(1 for _, p in plans if p.get("trailing"))
    moves, _ = _mean([len(p.get("stop_moves") or []) for _, p in plans])
    out += [f"  Avg ATR(14) at entry : {_num(atr)} futures pts  n={n}",
            f"  Avg stop distance    : {_num(points)} futures pts ({clamped} of {n} clamped to min/max)",
            f"  Avg R (est. loss)    : {_rs(risk, signed=False)}  n={n}",
            f"  Reached breakeven    : {breakeven} of {n} ({breakeven / n * 100:.0f}%)",
            f"  Avg peak gain        : {_rs(peak)}  n={n}",
            f"  Avg result in R      : {_num(in_r, signed=True)} R (net P&L / R)  n={n_r}",
            f"  Avg stop records     : {_num(moves, 1)} per trade (initial stops + every move)"]
    return out
