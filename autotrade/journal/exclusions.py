"""Days left OUT of performance statistics, per track (collection stats_exclusions).

Some days' results are known to be wrong, e.g. a bug sized positions on the wrong
capital. Deleting those trades would destroy evidence, so instead the day is
"excluded": every report (journal, options, comparison, control panel) skips it
by default and prints a line saying which days it skipped and why:

    Excluded: 09 Dec 2026 (I1 capital bug: ...)

Reports have an option to include them again. Nothing is ever deleted from
paper_trades, signals or paper_orders. Adding or removing an exclusion is written
to the audit log.

Only REPORTS use this. The trader's own checks (daily loss limit, trade counts)
never read it, so an exclusion can't change what the bot does.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Iterable, TypeVar

from autotrade.db.models import (EQUITY_TRACK, OPTIONS_C2_TRACK, OPTIONS_C3_TRACK, OPTIONS_C4_TRACK, OPTIONS_TRACK,
                                 StatsExclusion)
from autotrade.timeutils import IST

TRACKS = (EQUITY_TRACK, OPTIONS_TRACK, OPTIONS_C2_TRACK, OPTIONS_C3_TRACK, OPTIONS_C4_TRACK)
MAX_REASON = 300
ADDED_EVENT = "stats_exclusion.added"
REMOVED_EVENT = "stats_exclusion.removed"

T = TypeVar("T")


class ExclusionError(ValueError):
    """The exclusion can't be added or removed (the message says why)."""


@dataclass
class Exclusions:
    """The excluded days of ONE track in a report's date range, and whether the report skips them."""

    track: str
    days: dict[date, str] = field(default_factory=dict)  # day -> reason
    include: bool = False  # True: the report counts these days anyway

    def skips(self, day: date) -> bool:
        return not self.include and day in self.days

    def keep(self, items: Iterable[T], when: Any) -> list[T]:
        """The items whose IST date (from when(item), a UTC datetime) is not skipped."""
        return [item for item in items if not self.skips(ist_date(when(item)))]

    def note(self) -> str | None:
        """'Excluded: <dates> (<reason>)' for the report, or None if nothing is excluded."""
        if not self.days:
            return None
        text = describe(self.days)
        if self.include:
            return f"Excluded days INCLUDED in these numbers (normally left out): {text}"
        return f"Excluded: {text}"


def ist_date(moment: datetime) -> date:
    return moment.astimezone(IST).date()


def describe(days: dict[date, str]) -> str:
    """'09 Dec 2026, 10 Dec 2026 (reason A); 12 Dec 2026 (reason B)': days with the same reason together."""
    by_reason: dict[str, list[date]] = {}
    for day in sorted(days):
        by_reason.setdefault(days[day], []).append(day)
    return "; ".join(", ".join(f"{d:%d %b %Y}" for d in group) + f" ({reason})"
                     for reason, group in by_reason.items())


def load_exclusions(repos: Any, track: str, first_day: date, last_day: date,
                    include: bool = False) -> Exclusions:
    """The excluded days of `track` between first_day and last_day (inclusive)."""
    repo = getattr(repos, "stats_exclusions", None)
    if repo is None:  # e.g. a test double without the collection: nothing is excluded
        return Exclusions(track, include=include)
    found = repo.find(track=track, first_day=first_day.isoformat(), last_day=last_day.isoformat())
    return Exclusions(track, {date.fromisoformat(x.date): x.reason for x in found}, include)


def _check_track(track: str) -> None:
    if track not in TRACKS:
        raise ExclusionError(f"Unknown track {track!r}. Use one of: {', '.join(TRACKS)}.")


def add_exclusion(repos: Any, track: str, day: date, reason: str, actor: str,
                  today: date) -> StatsExclusion:
    """Exclude `day` of `track` from statistics and write it to the audit log."""
    _check_track(track)
    reason = " ".join(reason.split())
    if not reason:
        raise ExclusionError("A reason is required (it is shown on every report).")
    if len(reason) > MAX_REASON:
        raise ExclusionError(f"The reason is too long ({len(reason)} characters, at most {MAX_REASON}).")
    if day > today:
        raise ExclusionError(f"{day:%d %b %Y} is in the future; only past or current days can be excluded.")
    exclusion = StatsExclusion(track=track, date=day.isoformat(), reason=reason, created_by=actor)
    if not repos.stats_exclusions.add(exclusion):
        existing = repos.stats_exclusions.get(track, day.isoformat())
        why = f" ({existing.reason})" if existing else ""
        raise ExclusionError(f"{track} {day:%d %b %Y} is already excluded{why}. Remove it first to change "
                             f"the reason.")
    repos.audit_log.log(ADDED_EVENT, actor=actor, track=track, date=day.isoformat(), reason=reason)
    return exclusion


def remove_exclusion(repos: Any, track: str, day: date, actor: str) -> StatsExclusion:
    """Count `day` of `track` in statistics again and write it to the audit log."""
    _check_track(track)
    removed = repos.stats_exclusions.remove(track, day.isoformat())
    if removed is None:
        raise ExclusionError(f"{track} {day:%d %b %Y} is not excluded.")
    repos.audit_log.log(REMOVED_EVENT, actor=actor, track=track, date=removed.date, reason=removed.reason)
    return removed
