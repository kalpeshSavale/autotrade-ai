"""Shared helpers for repositories (the classes that read/write one collection)."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Generic, TypeVar

from pydantic import BaseModel
from pymongo.collection import Collection
from pymongo.database import Database

from autotrade.timeutils import UTC

M = TypeVar("M", bound=BaseModel)


def to_document(model: BaseModel) -> dict[str, Any]:
    """Model → MongoDB document (datetimes stay datetimes, already UTC)."""
    return model.model_dump(mode="python")


def _utc_dates(doc: dict[str, Any]) -> dict[str, Any]:
    """MongoDB may return naive or odd-tz datetimes; they are always UTC."""
    fixed = {}
    for key, value in doc.items():
        if isinstance(value, datetime):
            value = value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
        fixed[key] = value
    return fixed


class Repository(Generic[M]):
    collection_name: str
    model: type[M]

    def __init__(self, db: Database) -> None:
        self.collection: Collection = db[self.collection_name]

    def _load(self, doc: dict[str, Any] | None) -> M | None:
        if doc is None:
            return None
        doc = {k: v for k, v in doc.items() if k != "_id"}
        return self.model.model_validate(_utc_dates(doc))

    def _load_many(self, cursor: Any) -> list[M]:
        return [m for m in (self._load(d) for d in cursor) if m is not None]

    def insert(self, item: M) -> M:
        self.collection.insert_one(to_document(item))
        return item

    def count(self, query: dict[str, Any] | None = None) -> int:
        return self.collection.count_documents(query or {})
