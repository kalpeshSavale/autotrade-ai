"""Writes the journal while trading: signal outcomes and per-batch statistics.

* `stamp(signal, track)`  -> the signal gets run_id, strategy_version_id and
                              outcome PENDING before it is saved.
* `entered(...)` / `skipped(...)` -> the saved signal is updated once with its
                              outcome (and the exact skip reason + a category).
* `batch(...)`             -> one batch_stats record per 5-minute batch per track
                              (condition counts, signals, entered, skipped).

Journal problems never stop trading: every error is logged and ignored.
While MongoDB is down the writes wait in the DbGuard queue like other writes.
"""

from __future__ import annotations

import logging
from collections import OrderedDict
from datetime import datetime, timedelta
from typing import Any

from autotrade.db.models import BatchStat, Signal
from autotrade.engine.diagnostics import BatchDiagnostics
from autotrade.journal.skip_codes import skip_code
from autotrade.timeutils import ensure_utc, ist_today, utc_now

logger = logging.getLogger(__name__)

INTERVAL = timedelta(minutes=5)
KEEP_BATCHES = 300  # batch counters kept in memory (a day has 75 per track)


class TradeJournal:
    def __init__(self, repos: Any, run_id: str | None = None,
                 versions: dict[str, str] | None = None) -> None:
        self.repos = repos
        self.run_id = run_id
        self.versions: dict[str, str] = dict(versions or {})  # track -> strategy_version_id
        self._batches: OrderedDict[tuple[str, datetime], BatchStat] = OrderedDict()

    # ------------------------------------------------------------ signals

    def stamp(self, signal: Signal, track: str) -> Signal:
        """A copy of the signal with its journal references, ready to be saved."""
        return signal.model_copy(update={
            "track": track, "run_id": self.run_id,
            "strategy_version_id": self.versions.get(track), "outcome": "PENDING"})

    def entered(self, signal: Signal, at: datetime, entry_order_id: str | None,
                entered_symbol: str | None = None) -> None:
        self._outcome(signal, "ENTERED", at, entry_order_id=entry_order_id,
                      entered_symbol=entered_symbol or signal.symbol)

    def skipped(self, signal: Signal, reason: str, at: datetime) -> None:
        self._outcome(signal, "SKIPPED", at, skip_reason=reason, skip_code=skip_code(reason))

    def _outcome(self, signal: Signal, outcome: str, at: datetime, **fields: Any) -> None:
        try:
            self.repos.signals.set_outcome(signal.signal_id, outcome, ensure_utc(at), **fields)
            stat = self._stat(signal.track, ensure_utc(signal.timestamp) + INTERVAL)
            if outcome == "ENTERED":
                stat.entered += 1
            else:
                stat.skipped += 1
            self._save(stat)
        except Exception as exc:  # the journal must never stop trading
            logger.warning("Journal: could not record %s for signal %s: %s", outcome,
                           signal.signal_id, exc)

    # ------------------------------------------------------------ batches

    def batch(self, track: str, candle_end: datetime, candles: int,
              diagnostics: BatchDiagnostics | None, signals: int) -> None:
        try:
            stat = self._stat(track, ensure_utc(candle_end))
            stat.candles = candles
            stat.signals = signals
            if diagnostics is not None:
                info = diagnostics.as_dict()
                stat.evaluated, stat.not_ready = info.pop("evaluated", 0), info.pop("not_ready", 0)
                stat.conditions = info
            self._save(stat)
        except Exception as exc:
            logger.warning("Journal: could not save batch stats for %s: %s", track, exc)

    def _stat(self, track: str, candle_end: datetime) -> BatchStat:
        key = (track, candle_end)
        stat = self._batches.get(key)
        if stat is None:
            stat = BatchStat(track=track, candle_end=candle_end, trade_date=ist_today(candle_end).isoformat(),
                             run_id=self.run_id, strategy_version_id=self.versions.get(track))
            self._batches[key] = stat
            while len(self._batches) > KEEP_BATCHES:
                self._batches.popitem(last=False)
        return stat

    def _save(self, stat: BatchStat) -> None:
        stat.updated_at = utc_now()
        self.repos.batch_stats.upsert(stat.model_copy())
