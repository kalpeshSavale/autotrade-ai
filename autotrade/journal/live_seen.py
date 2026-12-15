"""Did the LIVE trader see the same thing as the stored candles show? (read-only)

scripts/signal_diagnostics.py judges STORED candles. This module compares each result with
what the trader itself wrote down when that candle closed:

* options tracks: batch_stats has one record per candle with every condition (yes/no).
    "yes"                       same conditions failed live
    "no (live failed: ...)"     the trader saw something else: the stored candle differs from
                                the one the trader used (or the settings changed since)
    "no (no record ...)"        the trader did not run, or skipped an incomplete candle
* equity: batch_stats only counts over all 50 stocks, so the stored signals and the
  NEAR MISS lines (audit_log) are used. A candle with two or more failed conditions is not
  logged per stock: "unknown".
The entry window is left out of the comparison: it does not depend on the candle.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any

from autotrade.db.models import EQUITY_TRACK, BatchStat
from autotrade.strategy.near_miss import WINDOW, ConditionCheck, Side
from autotrade.timeutils import ensure_utc, ist_today

YES = "yes"
NO_RECORD = "no (no record from the live trader)"
WARMING_UP = "no (live indicators were still warming up)"
NOT_LOGGED = "unknown (per stock only signals and near misses are logged)"
NO_NEAR_MISS_LOG = "unknown (no near-miss log for this day)"
NEAR_MISS_EVENT = "engine.near_miss"
_NEAR_MISS = re.compile(r"^(LONG|SHORT) (\S+) \(failed: (.+)\)$")


class LiveRecord:
    """What the live trader recorded between two moments, for one track."""

    def __init__(self, repos: Any, track: str, begin: datetime, end: datetime,
                 names: dict[Side, dict[str, str]]) -> None:
        self.track, self.names = track, names
        self.stats: dict[datetime, BatchStat] = {
            ensure_utc(s.candle_end): s for s in repos.batch_stats.find_between(begin, end, track)}
        self.signals: set[tuple[str, str, datetime]] = set()
        self.near_misses: dict[tuple[str, str, datetime], str] = {}
        self.near_miss_days: set[Any] = set()
        if track == EQUITY_TRACK:
            self._load_equity(repos, begin, end)

    def _load_equity(self, repos: Any, begin: datetime, end: datetime) -> None:
        for s in repos.signals.find_between(begin, end, track=self.track):
            self.signals.add((s.symbol, s.side, ensure_utc(s.timestamp) + timedelta(minutes=5)))
        query = {"event": NEAR_MISS_EVENT, "timestamp": {"$gte": ensure_utc(begin), "$lte": ensure_utc(end)}}
        for doc in repos.audit_log.collection.find(query, {"_id": 0, "details": 1}):
            details = doc.get("details") or {}
            at = details.get("candle_end")
            if at is None:
                continue
            at = ensure_utc(datetime.fromisoformat(at) if isinstance(at, str) else at)
            self.near_miss_days.add(ist_today(at))
            for text in details.get("near_misses") or []:
                match = _NEAR_MISS.match(text)
                if match:
                    self.near_misses[(match[2], match[1], at)] = match[3]

    def seen(self, symbol: str, check: ConditionCheck, candle_end: datetime) -> str:
        """ "yes", "no (why)" or "unknown (why)" for one side of one stored candle."""
        at = ensure_utc(candle_end)
        stat = self.stats.get(at)
        if stat is None:
            return NO_RECORD
        if self.track == EQUITY_TRACK:
            return self._seen_equity(symbol, check, at)
        if not stat.evaluated:
            return WARMING_UP
        live = [name for name, flag in self.names[check.side].items() if not stat.conditions.get(flag)]
        if live == [name for name in check.failed if name != WINDOW]:
            return YES
        return f"no (live failed: {', '.join(live)})" if live else "no (live: all conditions true)"

    def _seen_equity(self, symbol: str, check: ConditionCheck, at: datetime) -> str:
        key = (symbol, check.side, at)
        if key in self.signals:
            return YES if check.failed in ([], [WINDOW]) else "no (live: all conditions true)"
        if key in self.near_misses:
            live = self.near_misses[key]
            return YES if check.failed == [live] else f"no (live failed: {live})"
        if not check.failed:
            return "no (no live signal)"
        if not check.near_miss:
            return NOT_LOGGED
        return "no (no live near miss)" if ist_today(at) in self.near_miss_days else NO_NEAR_MISS_LOG
