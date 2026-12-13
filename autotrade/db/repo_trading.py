"""Repositories for simulated trading: paper orders, paper trades, positions,
daily summaries. Nothing here talks to the broker.

Queries take a `track` argument: "equity_a" (the default, also matches old
records without a track), "options_c", "options_c3", or None for all tracks. This keeps the
equity track's counts (trades today, P&L, open positions) free of options records."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pymongo import ASCENDING, DESCENDING, ReturnDocument

from autotrade.db import mongo
from autotrade.db.models import (EQUITY_TRACK, DailySummary, PaperOrder, PaperTrade, Position,
                                 track_query)
from autotrade.db.repo_base import Repository, to_document
from autotrade.timeutils import ensure_utc, utc_now

OrderStatus = Literal["OPEN", "FILLED", "CANCELLED", "REJECTED"]


class PaperOrderRepository(Repository[PaperOrder]):
    collection_name = mongo.PAPER_ORDERS
    model = PaperOrder

    def get(self, paper_order_id: str) -> PaperOrder | None:
        return self._load(self.collection.find_one({"paper_order_id": paper_order_id}))

    def update_status(self, paper_order_id: str, status: OrderStatus) -> PaperOrder | None:
        if status not in ("OPEN", "FILLED", "CANCELLED", "REJECTED"):
            raise ValueError(f"Invalid status {status!r}")
        doc = self.collection.find_one_and_update(
            {"paper_order_id": paper_order_id},
            {"$set": {"status": status, "updated_at": utc_now()}},
            return_document=ReturnDocument.AFTER,
        )
        return self._load(doc)

    def find_open(self) -> list[PaperOrder]:
        return self._load_many(self.collection.find({"status": "OPEN"}).sort("created_at", ASCENDING))

    def find_entries_between(self, start: datetime, end: datetime,
                             track: str | None = EQUITY_TRACK) -> list[PaperOrder]:
        """Filled ENTRY orders with start <= filled_at < end, oldest first."""
        query = {"purpose": "ENTRY", "status": "FILLED",
                 "filled_at": {"$gte": ensure_utc(start), "$lt": ensure_utc(end)}, **track_query(track)}
        return self._load_many(self.collection.find(query).sort("filled_at", ASCENDING))

    def find_latest_entry(self, symbol: str, track: str | None = EQUITY_TRACK) -> PaperOrder | None:
        """The most recent filled ENTRY order for a symbol."""
        doc = self.collection.find_one({"symbol": symbol, "purpose": "ENTRY", "status": "FILLED",
                                        **track_query(track)},
                                       sort=[("filled_at", DESCENDING)])
        return self._load(doc)

    def count_entries_between(self, start: datetime, end: datetime,
                              track: str | None = EQUITY_TRACK) -> int:
        """Filled ENTRY orders with start <= filled_at < end (trades opened)."""
        query = {"purpose": "ENTRY", "status": "FILLED",
                 "filled_at": {"$gte": ensure_utc(start), "$lt": ensure_utc(end)}, **track_query(track)}
        return self.collection.count_documents(query)


class PaperTradeRepository(Repository[PaperTrade]):
    collection_name = mongo.PAPER_TRADES
    model = PaperTrade

    def find_between(self, start: datetime, end: datetime,
                     track: str | None = EQUITY_TRACK, limit: int = 0) -> list[PaperTrade]:
        """Completed trades whose EXIT happened between start and end (limit=0: no limit)."""
        query = {"exit_time": {"$gte": ensure_utc(start), "$lte": ensure_utc(end)}, **track_query(track)}
        return self._load_many(self.collection.find(query).sort("exit_time", ASCENDING).limit(limit))

    def find_for_order(self, paper_order_id: str) -> list[PaperTrade]:
        """Trades that used this order as their entry or exit."""
        query = {"$or": [{"entry_order_id": paper_order_id}, {"exit_order_id": paper_order_id}]}
        return self._load_many(self.collection.find(query))


class PositionRepository(Repository[Position]):
    collection_name = mongo.POSITIONS
    model = Position

    def upsert(self, position: Position) -> Position:
        """Save the position for its symbol AND track (one document per symbol per track).
        Two options tracks can hold the same contract at the same time."""
        position = Position.model_validate({**position.model_dump(), "updated_at": utc_now()})
        self.collection.replace_one({"symbol": position.symbol, **track_query(position.track)},
                                    to_document(position), upsert=True)
        return position

    def get(self, symbol: str, track: str | None = EQUITY_TRACK) -> Position | None:
        return self._load(self.collection.find_one({"symbol": symbol, **track_query(track)}))

    def find_open(self, track: str | None = EQUITY_TRACK) -> list[Position]:
        query = {"status": "OPEN", **track_query(track)}
        return self._load_many(self.collection.find(query).sort("symbol", ASCENDING))


class DailySummaryRepository(Repository[DailySummary]):
    collection_name = mongo.DAILY_SUMMARY
    model = DailySummary

    def upsert(self, summary: DailySummary) -> DailySummary:
        summary = DailySummary.model_validate({**summary.model_dump(), "updated_at": utc_now()})
        self.collection.replace_one({"trade_date": summary.trade_date}, to_document(summary), upsert=True)
        return summary

    def get(self, trade_date: str) -> DailySummary | None:
        return self._load(self.collection.find_one({"trade_date": trade_date}))

    def recent(self, limit: int = 30) -> list[DailySummary]:
        return self._load_many(self.collection.find().sort("trade_date", DESCENDING).limit(limit))
