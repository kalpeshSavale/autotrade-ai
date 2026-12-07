"""Repositories for the audit log (append-only) and system state (key/value)."""

from __future__ import annotations

from typing import Any

from pymongo import DESCENDING

from autotrade.db import mongo
from autotrade.db.models import AuditEvent, SystemState
from autotrade.db.repo_base import Repository, to_document
from autotrade.timeutils import utc_now


class AuditLogRepository(Repository[AuditEvent]):
    """Append-only record of important events. Never put secrets in `details`."""

    collection_name = mongo.AUDIT_LOG
    model = AuditEvent

    def log(self, event: str, actor: str = "system", **details: Any) -> AuditEvent:
        return self.insert(AuditEvent(event=event, actor=actor, details=details))

    def recent(self, limit: int = 100, event: str | None = None) -> list[AuditEvent]:
        query = {"event": event} if event else {}
        return self._load_many(self.collection.find(query).sort("timestamp", DESCENDING).limit(limit))


class SystemStateRepository(Repository[SystemState]):
    """Small key/value store, e.g. 'last_candle_sync' or 'kill_switch'."""

    collection_name = mongo.SYSTEM_STATE
    model = SystemState

    def set(self, key: str, value: Any) -> SystemState:
        state = SystemState(key=key, value=value, updated_at=utc_now())
        self.collection.replace_one({"key": key}, to_document(state), upsert=True)
        return state

    def get(self, key: str, default: Any = None) -> Any:
        state = self._load(self.collection.find_one({"key": key}))
        return state.value if state else default
