"""Repositories for the trade journal: strategy versions, runs and batch stats.

Every write here is an upsert keyed by a stable id, so writing the same thing
twice (e.g. after a restart, or when a queued write is replayed after a
MongoDB outage) never creates duplicates.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pymongo import ASCENDING, DESCENDING

from autotrade.db import mongo
from autotrade.db.models import BatchStat, RunStart, StatsExclusion, StrategyVersion, TradingRun
from autotrade.db.repo_base import Repository, to_document
from autotrade.timeutils import ensure_utc


class StrategyVersionRepository(Repository[StrategyVersion]):
    collection_name = mongo.STRATEGY_VERSIONS
    model = StrategyVersion

    def upsert(self, version: StrategyVersion) -> StrategyVersion:
        """Create the version if new; otherwise only note when (and with which code) it ran."""
        doc = to_document(version)
        on_insert = {k: v for k, v in doc.items() if k not in ("last_seen_at", "code_versions")}
        update: dict[str, Any] = {"$setOnInsert": on_insert, "$set": {"last_seen_at": doc["last_seen_at"]}}
        if version.code_version:
            update["$addToSet"] = {"code_versions": version.code_version}
        self.collection.update_one({"strategy_version_id": version.strategy_version_id}, update, upsert=True)
        return version

    def get(self, strategy_version_id: str) -> StrategyVersion | None:
        return self._load(self.collection.find_one({"strategy_version_id": strategy_version_id}))

    def all(self) -> list[StrategyVersion]:
        return self._load_many(self.collection.find().sort("first_seen_at", ASCENDING))


class RunRepository(Repository[TradingRun]):
    collection_name = mongo.RUNS
    model = TradingRun

    def upsert(self, run: TradingRun) -> TradingRun:
        self.collection.replace_one({"run_id": run.run_id}, to_document(run), upsert=True)
        return run

    def get(self, run_id: str) -> TradingRun | None:
        return self._load(self.collection.find_one({"run_id": run_id}))

    def find_between(self, first_day: str, last_day: str) -> list[TradingRun]:
        query = {"trade_date": {"$gte": first_day, "$lte": last_day}}
        return self._load_many(self.collection.find(query).sort("trade_date", ASCENDING))

    def latest(self) -> TradingRun | None:
        return self._load(self.collection.find_one(sort=[("trade_date", DESCENDING)]))


class BatchStatRepository(Repository[BatchStat]):
    collection_name = mongo.BATCH_STATS
    model = BatchStat

    def upsert(self, stat: BatchStat) -> BatchStat:
        self.collection.replace_one({"track": stat.track, "candle_end": stat.candle_end},
                                    to_document(stat), upsert=True)
        return stat

    def find_between(self, start: datetime, end: datetime, track: str | None = None) -> list[BatchStat]:
        query: dict[str, Any] = {"candle_end": {"$gte": ensure_utc(start), "$lte": ensure_utc(end)}}
        if track is not None:
            query["track"] = track
        return self._load_many(self.collection.find(query).sort("candle_end", ASCENDING))


class StatsExclusionRepository(Repository[StatsExclusion]):
    """Days (per track) left out of performance statistics. At most one entry per track and date.

    Only reports read this. The trader itself (daily loss limit, trade counts) never does.
    """

    collection_name = mongo.STATS_EXCLUSIONS
    model = StatsExclusion

    def get(self, track: str, day: str) -> StatsExclusion | None:
        return self._load(self.collection.find_one({"track": track, "date": day}))

    def add(self, exclusion: StatsExclusion) -> bool:
        """Insert it. False (and nothing changed) if that track and date are already excluded."""
        result = self.collection.update_one({"track": exclusion.track, "date": exclusion.date},
                                            {"$setOnInsert": to_document(exclusion)}, upsert=True)
        return result.upserted_id is not None

    def remove(self, track: str, day: str) -> StatsExclusion | None:
        """Delete it and return what was deleted (None if it did not exist)."""
        return self._load(self.collection.find_one_and_delete({"track": track, "date": day}))

    def find(self, track: str | None = None, first_day: str | None = None,
             last_day: str | None = None) -> list[StatsExclusion]:
        query: dict[str, Any] = {}
        if track is not None:
            query["track"] = track
        if first_day is not None or last_day is not None:
            query["date"] = {**({"$gte": first_day} if first_day else {}),
                             **({"$lte": last_day} if last_day else {})}
        return self._load_many(self.collection.find(query).sort([("date", ASCENDING), ("track", ASCENDING)]))


__all__ = ["BatchStatRepository", "RunRepository", "RunStart", "StatsExclusionRepository",
           "StrategyVersionRepository"]
