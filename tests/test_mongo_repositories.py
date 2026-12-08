"""MongoDB client options, indexes and repositories, using mongomock."""

from datetime import datetime, timedelta

import mongomock
import pandas as pd
import pytest
from pydantic import ValidationError
from pymongo.errors import DuplicateKeyError

from autotrade.config import Settings
from autotrade.db import mongo
from autotrade.db.models import (AuditEvent, Candle, DailySummary, PaperOrder, PaperTrade,
                                 Position, Signal)
from autotrade.db.repositories import Repositories
from autotrade.timeutils import IST, UTC

T0 = datetime(2024, 1, 2, 3, 45, tzinfo=UTC)  # 09:15 IST


def candle(minutes: int = 0, close: float = 100.0, symbol: str = "SBIN") -> Candle:
    return Candle(symbol=symbol, timestamp=T0 + timedelta(minutes=minutes),
                  open=99, high=101, low=98, close=close, volume=10)


@pytest.fixture
def repos(db) -> Repositories:
    return Repositories.from_db(db)


# ---------- client and indexes ----------

def test_create_client_uses_pool_and_timeouts(settings) -> None:
    captured = {}

    def fake_factory(uri, **options):
        captured.update(uri=uri, **options)
        return "client"

    assert mongo.create_client(settings, client_factory=fake_factory) == "client"
    assert captured["uri"] == settings.mongodb_uri.get_secret_value()
    assert captured["maxPoolSize"] > 0
    for key in ("serverSelectionTimeoutMS", "connectTimeoutMS", "socketTimeoutMS"):
        assert 0 < captured[key] <= 60_000
    assert captured["tz_aware"] is True


def test_create_client_requires_uri() -> None:
    with pytest.raises(ValueError, match="MONGODB_URI"):
        mongo.create_client(Settings(_env_file=None))


def test_ping_with_mongomock(mongo_client) -> None:
    assert mongo.ping(mongo_client) is True


def test_indexes_created(db) -> None:
    info = db[mongo.CANDLES].index_information()
    index = info["uniq_symbol_interval_timestamp"]
    assert index["unique"] is True
    assert index["key"] == [("symbol", 1), ("interval", 1), ("timestamp", 1)]
    for collection, _, options in mongo.INDEXES:
        assert options["name"] in db[collection].index_information()


def test_ensure_indexes_is_repeatable(db) -> None:
    mongo.ensure_indexes(db)
    mongo.ensure_indexes(db)


def test_ensure_indexes_drops_old_phase2_candle_index(mongo_client) -> None:
    db = mongo_client["upgrade_test"]
    db[mongo.CANDLES].create_index([("symbol", 1), ("timestamp", 1)], unique=True,
                                   name="uniq_symbol_timestamp")
    mongo.ensure_indexes(db)
    info = db[mongo.CANDLES].index_information()
    assert "uniq_symbol_timestamp" not in info
    assert "uniq_symbol_interval_timestamp" in info


def test_candle_unique_index_blocks_duplicates(db) -> None:
    doc = {"symbol": "SBIN", "interval": "FIVE_MINUTE", "timestamp": T0}
    db[mongo.CANDLES].insert_one(dict(doc))
    with pytest.raises(DuplicateKeyError):
        db[mongo.CANDLES].insert_one(dict(doc))


def test_candle_index_allows_same_time_in_different_interval(db) -> None:
    db[mongo.CANDLES].insert_one({"symbol": "SBIN", "interval": "FIVE_MINUTE", "timestamp": T0})
    db[mongo.CANDLES].insert_one({"symbol": "SBIN", "interval": "FIFTEEN_MINUTE", "timestamp": T0})
    assert db[mongo.CANDLES].count_documents({}) == 2


def test_repository_keeps_intervals_separate(repos) -> None:
    five = candle(0, close=100.0)
    fifteen = five.model_copy(update={"interval": "FIFTEEN_MINUTE", "close": 150.0})
    assert repos.candles.upsert_many([five, fifteen]) == 2
    assert repos.candles.count() == 2
    end = T0 + timedelta(hours=1)
    assert [c.close for c in repos.candles.find_range("SBIN", T0, end)] == [100.0]
    assert [c.close for c in repos.candles.find_range("SBIN", T0, end, "FIFTEEN_MINUTE")] == [150.0]
    assert repos.candles.find_dataframe("SBIN", T0, end, "FIFTEEN_MINUTE")["close"].tolist() == [150.0]
    assert repos.candles.latest_timestamp("SBIN", "FIFTEEN_MINUTE") == T0
    assert repos.candles.latest_timestamp("SBIN", "ONE_DAY") is None
    # updating the 15-min candle leaves the 5-min one alone
    repos.candles.upsert_many([fifteen.model_copy(update={"close": 155.0})])
    assert repos.candles.find_range("SBIN", T0, end)[0].close == 100.0


# ---------- candles ----------

def test_candle_upsert_is_idempotent_and_updates(repos) -> None:
    assert repos.candles.upsert_many([candle(0), candle(5)]) == 2
    assert repos.candles.upsert_many([candle(0), candle(5)]) == 0  # nothing changed
    assert repos.candles.upsert_many([candle(5, close=105)]) == 1
    assert repos.candles.count() == 2
    found = repos.candles.find_range("SBIN", T0, T0 + timedelta(hours=1))
    assert [c.close for c in found] == [100.0, 105.0]


def test_candles_come_back_in_utc(repos) -> None:
    repos.candles.upsert_many([candle(0)])
    stored = repos.candles.find_range("SBIN", T0, T0)[0]
    assert stored.timestamp == T0 and stored.timestamp.utcoffset() == timedelta(0)
    assert repos.candles.latest_timestamp("SBIN") == T0
    assert repos.candles.latest_timestamp("NOPE") is None


def test_ist_timestamp_stored_as_utc(repos, db) -> None:
    repos.candles.upsert_many([Candle(symbol="SBIN", timestamp=datetime(2024, 1, 2, 9, 15, tzinfo=IST),
                                      open=1, high=1, low=1, close=1, volume=1)])
    raw = db[mongo.CANDLES].find_one()
    assert raw["timestamp"].astimezone(UTC) == T0


def test_dataframe_round_trip(repos) -> None:
    frame = pd.DataFrame({
        "timestamp": pd.to_datetime(["2024-01-02 03:45", "2024-01-02 03:50"], utc=True),
        "open": [1.0, 2.0], "high": [1.5, 2.5], "low": [0.5, 1.5], "close": [1.2, 2.2], "volume": [10, 20]})
    assert repos.candles.upsert_dataframe("TCS", frame) == 2
    back = repos.candles.find_dataframe("TCS", T0, T0 + timedelta(minutes=5))
    assert back["close"].tolist() == [1.2, 2.2]
    assert str(back["timestamp"].dt.tz) == "UTC"


def test_naive_datetime_rejected() -> None:
    with pytest.raises(ValidationError):
        Candle(symbol="SBIN", timestamp=datetime(2024, 1, 2, 9, 15), open=1, high=1, low=1, close=1, volume=1)


# ---------- signals, orders, trades ----------

def test_signals(repos) -> None:
    first = repos.signals.insert(Signal(symbol="SBIN", timestamp=T0, strategy="ema_cross", side="LONG",
                                        price=600, reason="test", indicators={"rsi": 61.2}))
    repos.signals.insert(Signal(symbol="SBIN", timestamp=T0 + timedelta(minutes=5), strategy="ema_cross",
                                side="SHORT", price=598, reason="test"))
    latest = repos.signals.find_for_symbol("SBIN")
    assert [s.side for s in latest] == ["SHORT", "LONG"]
    assert latest[1] == first  # indicator values survive the round trip
    assert len(repos.signals.find_between(T0, T0)) == 1


def test_paper_orders(repos) -> None:
    order = repos.paper_orders.insert(PaperOrder(symbol="SBIN", side="BUY", quantity=5))
    assert order.paper_order_id.startswith("PAPER-")
    assert [o.paper_order_id for o in repos.paper_orders.find_open()] == [order.paper_order_id]
    updated = repos.paper_orders.update_status(order.paper_order_id, "FILLED")
    assert updated.status == "FILLED" and updated.updated_at >= order.updated_at
    assert repos.paper_orders.find_open() == []
    assert repos.paper_orders.update_status("missing", "FILLED") is None
    with pytest.raises(ValueError):
        repos.paper_orders.update_status(order.paper_order_id, "SENT_TO_EXCHANGE")  # type: ignore[arg-type]


def test_paper_order_id_is_unique(repos) -> None:
    order = PaperOrder(symbol="SBIN", side="BUY", quantity=5)
    repos.paper_orders.insert(order)
    with pytest.raises(DuplicateKeyError):
        repos.paper_orders.insert(order)


def test_trading_records_are_paper_only() -> None:
    with pytest.raises(ValidationError):
        PaperOrder(symbol="SBIN", side="BUY", quantity=1, mode="live")  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        PaperTrade(**trade_fields(), mode="live")  # type: ignore[arg-type]


def trade_fields() -> dict:
    return dict(symbol="SBIN", direction="LONG", quantity=5, entry_order_id="PAPER-1",
                exit_order_id="PAPER-2", entry_time=T0 - timedelta(minutes=30), entry_price=600.5,
                exit_time=T0, exit_price=604.0, exit_reason="TARGET", stop_loss=596.9,
                target=607.71, gross_pnl=17.5, charges=3.1, net_pnl=14.4)


def test_paper_trades(repos) -> None:
    trade = repos.paper_trades.insert(PaperTrade(**trade_fields()))
    assert repos.paper_trades.find_for_order("PAPER-1") == [trade]
    assert repos.paper_trades.find_for_order("PAPER-2") == [trade]
    assert repos.paper_trades.find_between(T0 - timedelta(minutes=1), T0) == [trade]
    assert repos.paper_trades.find_between(T0 + timedelta(seconds=1), T0 + timedelta(hours=1)) == []


def test_count_entry_orders_between(repos) -> None:
    def order(purpose: str, minutes: int, status: str = "FILLED") -> PaperOrder:
        return PaperOrder(symbol="SBIN", side="BUY", quantity=1, status=status, purpose=purpose,
                          filled_at=T0 + timedelta(minutes=minutes))

    for o in (order("ENTRY", 0), order("ENTRY", 5), order("EXIT", 10),
              order("ENTRY", 60 * 24), order("ENTRY", 1, status="REJECTED")):
        repos.paper_orders.insert(o)
    assert repos.paper_orders.count_entries_between(T0, T0 + timedelta(hours=6)) == 2


# ---------- positions, daily summary ----------

def test_positions_upsert_one_per_symbol(repos) -> None:
    repos.positions.upsert(Position(symbol="SBIN", quantity=5, avg_price=600))
    repos.positions.upsert(Position(symbol="SBIN", quantity=10, avg_price=605))
    repos.positions.upsert(Position(symbol="TCS", quantity=0, status="CLOSED"))
    assert repos.positions.count() == 2
    assert repos.positions.get("SBIN").quantity == 10
    assert [p.symbol for p in repos.positions.find_open()] == ["SBIN"]
    assert repos.positions.get("NOPE") is None


def test_daily_summary(repos) -> None:
    repos.daily_summary.upsert(DailySummary(trade_date="2024-01-02", trades_count=3, net_pnl=150.0))
    repos.daily_summary.upsert(DailySummary(trade_date="2024-01-02", trades_count=4, net_pnl=90.0))
    repos.daily_summary.upsert(DailySummary(trade_date="2024-01-03"))
    assert repos.daily_summary.get("2024-01-02").trades_count == 4
    assert [d.trade_date for d in repos.daily_summary.recent()] == ["2024-01-03", "2024-01-02"]
    with pytest.raises(ValidationError):
        DailySummary(trade_date="02/01/2024")


# ---------- audit log, system state ----------

def test_audit_log(repos) -> None:
    repos.audit_log.log("startup", mode="paper")
    repos.audit_log.log("candle_sync", symbols=50)
    assert [e.event for e in repos.audit_log.recent()][0] in {"startup", "candle_sync"}
    sync = repos.audit_log.recent(event="candle_sync")
    assert len(sync) == 1 and sync[0].details == {"symbols": 50}
    assert isinstance(sync[0], AuditEvent)


def test_system_state(repos) -> None:
    assert repos.system_state.get("kill_switch", default=False) is False
    repos.system_state.set("kill_switch", True)
    repos.system_state.set("kill_switch", False)
    assert repos.system_state.get("kill_switch") is False
    assert repos.system_state.count() == 1


def test_mongomock_create_client_accepts_options(settings) -> None:
    client = mongo.create_client(settings, client_factory=mongomock.MongoClient)
    assert mongo.ping(client)
