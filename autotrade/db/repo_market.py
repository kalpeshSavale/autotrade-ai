"""Repositories for market data: candles and strategy signals."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Iterable

import pandas as pd
from pymongo import ASCENDING, DESCENDING, UpdateOne

from autotrade.data.futures_volume import fix_stored_lots
from autotrade.db import mongo
from autotrade.db.models import Candle, Signal, track_query
from autotrade.db.repo_base import Repository, to_document
from autotrade.timeutils import ensure_utc

CANDLE_FIELDS = ["timestamp", "open", "high", "low", "close", "volume"]
DEFAULT_INTERVAL = "FIVE_MINUTE"


class CandleRepository(Repository[Candle]):
    collection_name = mongo.CANDLES
    model = Candle

    def upsert_many(self, candles: Iterable[Candle]) -> int:
        """Insert or update candles (no duplicates thanks to symbol+interval+timestamp).
        Returns how many were newly inserted or changed."""
        ops = [
            UpdateOne({"symbol": c.symbol, "interval": c.interval, "timestamp": c.timestamp},
                      {"$set": to_document(c)}, upsert=True)
            for c in candles
        ]
        if not ops:
            return 0
        result = self.collection.bulk_write(ops, ordered=False)
        return result.upserted_count + result.modified_count

    def upsert_dataframe(self, symbol: str, frame: pd.DataFrame, interval: str = DEFAULT_INTERVAL) -> int:
        """Save a DataFrame from CandleFetcher.fetch()."""
        candles = [
            Candle(symbol=symbol, interval=interval, timestamp=row.timestamp.to_pydatetime(),
                   open=row.open, high=row.high, low=row.low, close=row.close, volume=int(row.volume))
            for row in frame.itertuples(index=False)
        ]
        return self.upsert_many(candles)

    def find_range(
        self, symbol: str, start: datetime, end: datetime, interval: str = DEFAULT_INTERVAL
    ) -> list[Candle]:
        query = {"symbol": symbol, "interval": interval,
                 "timestamp": {"$gte": ensure_utc(start), "$lte": ensure_utc(end)}}
        return self._load_many(self.collection.find(query).sort("timestamp", ASCENDING))

    def find_dataframe(
        self, symbol: str, start: datetime, end: datetime, interval: str = DEFAULT_INTERVAL
    ) -> pd.DataFrame:
        candles = self.find_range(symbol, start, end, interval)
        rows = [c.model_dump(include=set(CANDLE_FIELDS)) for c in candles]
        frame = pd.DataFrame(rows, columns=CANDLE_FIELDS)
        frame["timestamp"] = pd.to_datetime(frame["timestamp"], utc=True)
        return fix_stored_lots(symbol, frame)  # old futures candles: lots -> quantity

    def latest_timestamp(self, symbol: str, interval: str = DEFAULT_INTERVAL) -> datetime | None:
        doc = self.collection.find_one({"symbol": symbol, "interval": interval},
                                       sort=[("timestamp", DESCENDING)])
        candle = self._load(doc)
        return candle.timestamp if candle else None


class SignalRepository(Repository[Signal]):
    collection_name = mongo.SIGNALS
    model = Signal

    def find_for_symbol(self, symbol: str, limit: int = 100) -> list[Signal]:
        cursor = self.collection.find({"symbol": symbol}).sort("timestamp", DESCENDING).limit(limit)
        return self._load_many(cursor)

    def find_between(self, start: datetime, end: datetime, track: str | None = None,
                     limit: int = 0) -> list[Signal]:
        """Signals whose candle started between start and end (track=None: all tracks).
        limit=0: no limit."""
        query = {"timestamp": {"$gte": ensure_utc(start), "$lte": ensure_utc(end)}, **track_query(track)}
        return self._load_many(self.collection.find(query).sort("timestamp", ASCENDING).limit(limit))

    def recent(self, limit: int = 20, track: str | None = None) -> list[Signal]:
        """The newest signals (all tracks by default), newest first."""
        cursor = self.collection.find(track_query(track)).sort("timestamp", DESCENDING).limit(limit)
        return self._load_many(cursor)

    def get(self, signal_id: str) -> Signal | None:
        return self._load(self.collection.find_one({"signal_id": signal_id}))

    def set_outcome(self, signal_id: str, outcome: str, at: datetime, **fields: Any) -> None:
        """Record what happened to a signal: ENTERED or SKIPPED (with the reason).
        A signal's final outcome is written once; later calls do not overwrite it."""
        update = {"outcome": outcome, "outcome_at": ensure_utc(at), **fields}
        self.collection.update_one(
            {"signal_id": signal_id, "outcome": {"$nin": ["ENTERED", "SKIPPED"]}}, {"$set": update})
