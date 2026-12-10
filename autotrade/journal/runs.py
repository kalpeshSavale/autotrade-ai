"""The `runs` record: one per trading day, covering every start and restart.

It holds: the date, first start / last stop, how many restarts, each start's
strategy versions and code version, the effective risk settings (no secrets),
the symbols loaded, warm-up failures, and how the session ended.

The strategy versions are saved to `strategy_versions` at the same time
(created automatically the first time a configuration is used).
"""

from __future__ import annotations

import logging
import os
from datetime import datetime
from typing import Any

from autotrade.config import OPTIONS_FIELDS, RISK_AND_COST_FIELDS
from autotrade.db.models import RunStart, StrategyVersion, TradingRun
from autotrade.journal.recorder import TradeJournal
from autotrade.timeutils import ensure_utc, ist_today

logger = logging.getLogger(__name__)

# Only these settings are copied into a run (an allowlist: secrets can never slip in).
SNAPSHOT_FIELDS = ("execution_mode", *RISK_AND_COST_FIELDS, *OPTIONS_FIELDS, "allow_short",
                   "alerts_trades")


def run_id_for(day: Any) -> str:
    return f"RUN-{day.isoformat()}"


def risk_settings_snapshot(settings: Any) -> dict[str, Any]:
    """The effective risk/cost settings (settings.json + .env + defaults). Never secrets."""
    return settings.model_dump(mode="json", include=set(SNAPSHOT_FIELDS))


class RunRecorder:
    def __init__(self, repos: Any, settings: Any, code_version: str | None = None,
                 pid: int | None = None) -> None:
        self.repos = repos
        self.settings = settings
        self.code_version = code_version
        self.pid = pid if pid is not None else os.getpid()
        self.run: TradingRun | None = None
        self.journal: TradeJournal | None = None

    # ------------------------------------------------------------ start

    def begin(self, now: datetime, versions: dict[str, StrategyVersion]) -> TradeJournal:
        """First start of the day creates the run; a restart adds to it."""
        now = ensure_utc(now)
        run_id = run_id_for(ist_today(now))
        versions = {track: self._with_code(v) for track, v in versions.items()}
        ids = {track: v.strategy_version_id for track, v in versions.items()}
        run = None
        try:
            for version in versions.values():
                self.repos.strategy_versions.upsert(version)
            run = self.repos.runs.get(run_id)
        except Exception as exc:  # the journal must never stop trading
            logger.warning("Journal: could not read/save the run record at start: %s", exc)
        if run is None:
            run = TradingRun(run_id=run_id, trade_date=ist_today(now).isoformat(), started_at=now)
        else:
            run.restarts += 1
        run.starts.append(RunStart(started_at=now, pid=self.pid, code_version=self.code_version,
                                   strategy_version_ids=ids))
        run.strategy_version_ids = {**run.strategy_version_ids, **ids}
        run.risk_settings = risk_settings_snapshot(self.settings)
        run.stopped_at = run.end_reason = run.ended_with_error = None
        self.run = run
        self._save()
        self.journal = TradeJournal(self.repos, run_id, ids)
        return self.journal

    def add_track(self, track: str, version: StrategyVersion, info: dict[str, Any] | None = None) -> None:
        """A track that starts later (the options track)."""
        if self.run is None:
            return
        version = self._with_code(version)
        try:
            self.repos.strategy_versions.upsert(version)
        except Exception as exc:
            logger.warning("Journal: could not save strategy version: %s", exc)
        self.run.strategy_version_ids[track] = version.strategy_version_id
        self.run.starts[-1].strategy_version_ids[track] = version.strategy_version_id
        if info:
            self.run.tracks[track] = info
        if self.journal is not None:
            self.journal.versions[track] = version.strategy_version_id
        self._save()

    def loaded(self, symbols: list[str], warmup_failed: list[str]) -> None:
        if self.run is None:
            return
        self.run.symbols = sorted(set(self.run.symbols) | set(symbols))
        self.run.warmup_failed = sorted(set(self.run.warmup_failed) | set(warmup_failed))
        self._save()

    # ------------------------------------------------------------ stop

    def end(self, now: datetime, reason: str, error: bool, warmup_still_failing: list[str] | None = None) -> None:
        if self.run is None:
            return
        now = ensure_utc(now)
        start = self.run.starts[-1]
        start.stopped_at, start.end_reason, start.ended_with_error = now, reason, error
        self.run.stopped_at, self.run.end_reason, self.run.ended_with_error = now, reason, error
        self.run.warmup_still_failing = sorted(warmup_still_failing or [])
        self._save()

    def _with_code(self, version: StrategyVersion) -> StrategyVersion:
        """The version as run by THIS code (git commit of the running program)."""
        if not self.code_version:
            return version
        return version.model_copy(update={"code_version": self.code_version,
                                          "code_versions": [self.code_version]})

    def _save(self) -> None:
        try:
            self.repos.runs.upsert(self.run.model_copy(deep=True))  # type: ignore[union-attr]
        except Exception as exc:  # the journal must never stop trading
            logger.warning("Journal: could not save the run record: %s", exc)
