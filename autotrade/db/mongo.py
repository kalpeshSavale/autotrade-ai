"""MongoDB connection and index setup.

* One MongoClient per program (it keeps a pool of connections internally).
* Timeouts so a network problem fails in seconds instead of hanging.
* tz_aware=True so dates come back from MongoDB as UTC-aware datetimes.
The connection string (MONGODB_URI) contains a password: never log it.
"""

from __future__ import annotations

from datetime import timezone
from typing import Any, Callable

from pymongo import ASCENDING, DESCENDING, MongoClient
from pymongo.database import Database

from autotrade.config import Settings

CANDLES = "candles"
SIGNALS = "signals"
PAPER_ORDERS = "paper_orders"
PAPER_TRADES = "paper_trades"
POSITIONS = "positions"
DAILY_SUMMARY = "daily_summary"
AUDIT_LOG = "audit_log"
SYSTEM_STATE = "system_state"

CLIENT_OPTIONS: dict[str, Any] = {
    "appname": "autotrade-ai",
    "maxPoolSize": 20,
    "minPoolSize": 0,
    "maxIdleTimeMS": 300_000,
    "waitQueueTimeoutMS": 10_000,
    "serverSelectionTimeoutMS": 5_000,
    "connectTimeoutMS": 5_000,
    "socketTimeoutMS": 30_000,
    "retryWrites": True,
    "retryReads": True,
    "tz_aware": True,
    "tzinfo": timezone.utc,
}

# (collection, keys, options)
INDEXES: list[tuple[str, list[tuple[str, int]], dict[str, Any]]] = [
    (CANDLES, [("symbol", ASCENDING), ("interval", ASCENDING), ("timestamp", ASCENDING)],
     {"unique": True, "name": "uniq_symbol_interval_timestamp"}),
    (SIGNALS, [("signal_id", ASCENDING)], {"unique": True, "name": "uniq_signal_id"}),
    (SIGNALS, [("symbol", ASCENDING), ("timestamp", DESCENDING)], {"name": "symbol_time"}),
    (PAPER_ORDERS, [("paper_order_id", ASCENDING)], {"unique": True, "name": "uniq_order_id"}),
    (PAPER_ORDERS, [("status", ASCENDING), ("created_at", DESCENDING)], {"name": "status_time"}),
    (PAPER_TRADES, [("trade_id", ASCENDING)], {"unique": True, "name": "uniq_trade_id"}),
    (PAPER_TRADES, [("symbol", ASCENDING), ("exit_time", DESCENDING)], {"name": "symbol_exit_time"}),
    (PAPER_TRADES, [("exit_time", DESCENDING)], {"name": "exit_time"}),
    (POSITIONS, [("symbol", ASCENDING)], {"unique": True, "name": "uniq_symbol"}),
    (DAILY_SUMMARY, [("trade_date", ASCENDING)], {"unique": True, "name": "uniq_trade_date"}),
    (AUDIT_LOG, [("timestamp", DESCENDING)], {"name": "time"}),
    (AUDIT_LOG, [("event", ASCENDING), ("timestamp", DESCENDING)], {"name": "event_time"}),
    (SYSTEM_STATE, [("key", ASCENDING)], {"unique": True, "name": "uniq_key"}),
]


def create_client(
    settings: Settings,
    client_factory: Callable[..., Any] = MongoClient,
    **overrides: Any,
) -> Any:
    """Create the MongoClient. Tests pass mongomock.MongoClient as client_factory."""
    if settings.mongodb_uri is None:
        raise ValueError("MONGODB_URI is not set in .env")
    options = {**CLIENT_OPTIONS, **overrides}
    return client_factory(settings.mongodb_uri.get_secret_value(), **options)


def get_database(client: Any, settings: Settings) -> Database:
    return client[settings.mongodb_db]


def ping(client: Any) -> bool:
    """True if the server answers. Raises on connection problems."""
    return client.admin.command("ping").get("ok") == 1


# Old indexes that must be removed. The Phase 2 candle index (symbol+timestamp)
# would wrongly stop us storing 5-min and 15-min candles for the same time.
OBSOLETE_INDEXES: list[tuple[str, str]] = [
    (CANDLES, "uniq_symbol_timestamp"),
    # Phase 4: paper_trades now stores round trips keyed by exit_time.
    (PAPER_TRADES, "symbol_time"),
]


def ensure_indexes(db: Database) -> None:
    """Create all indexes and drop obsolete ones. Safe to run every time."""
    for collection, name in OBSOLETE_INDEXES:
        if name in db[collection].index_information():
            db[collection].drop_index(name)
    for collection, keys, options in INDEXES:
        db[collection].create_index(keys, **options)
