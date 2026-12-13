"""Replay of logs/unsaved_db_writes_*.jsonl (11 Dec 2026: MongoDB down 14:56 -> after 15:30).

The BEL records below are copied from the real 11 Dec file: the 15:15 square-off
(exit order, trade, position close) that could not be saved."""

import json
from datetime import datetime, timezone
from pathlib import Path

import mongomock
import pytest

from autotrade.db import mongo
from autotrade.db.guard import DbGuard
from autotrade.db.models import Position
from autotrade.db.replay import (format_result, parse_candle, pending_files, position_states, replay_file,
                                 replay_pending)
from autotrade.db.repositories import Repositories

ENTRY_ORDER = {"paper_order_id": "PAPER-1d76574028224d0f", "symbol": "BEL", "side": "BUY", "quantity": 15,
               "order_type": "MARKET", "status": "FILLED", "signal_id": "SIG-b7f47cd69c064c8c",
               "purpose": "ENTRY", "reason": "SIGNAL", "reference_price": 420.65, "fill_price": 422.75,
               "filled_at": "2026-12-11T06:05:03Z", "charges": 7.93, "created_at": "2026-12-11T06:05:03Z",
               "updated_at": "2026-12-11T06:05:03Z", "mode": "paper", "track": "equity_a"}
EXIT_ORDER = {"paper_order_id": "PAPER-16b2bdbb20d947bc", "symbol": "BEL", "side": "SELL", "quantity": 15,
              "order_type": "MARKET", "limit_price": None, "status": "FILLED",
              "signal_id": "SIG-b7f47cd69c064c8c", "purpose": "EXIT", "reason": "SQUARE_OFF",
              "reference_price": 420.0, "fill_price": 417.9, "filled_at": "2026-12-11T09:45:00Z",
              "charges": 9.21, "created_at": "2026-12-11T09:45:00.060000Z",
              "updated_at": "2026-12-11T09:45:00.060000Z", "mode": "paper", "track": "equity_a",
              "slippage": None, "details": {}}
TRADE = {"trade_id": "TRADE-b4320cbe1e6d45cb", "symbol": "BEL", "direction": "LONG", "quantity": 15,
         "entry_order_id": "PAPER-1d76574028224d0f", "exit_order_id": "PAPER-16b2bdbb20d947bc",
         "signal_id": "SIG-b7f47cd69c064c8c", "entry_time": "2026-12-11T06:05:03Z", "entry_price": 422.75,
         "exit_time": "2026-12-11T09:45:00Z", "exit_price": 417.9, "exit_reason": "SQUARE_OFF",
         "stop_loss": 380.48, "target": 507.3, "gross_pnl": -72.75, "charges": 17.14,
         "charges_breakdown": {"brokerage": 12.61, "stt": 1.57, "exchange_txn": 0.41, "sebi_fee": 0.01,
                               "stamp_duty": 0.19, "gst": 2.35, "total": 17.14},
         "net_pnl": -89.89, "mode": "paper", "track": "equity_a", "details": {}, "run_id": "RUN-2026-12-11",
         "strategy_version_id": "SV-f9169f5a967cabe2"}
POSITION_CLOSED = {"symbol": "BEL", "quantity": 0, "avg_price": 422.75, "stop_loss": 380.48, "target": 507.3,
                   "last_price": 420.0, "signal_id": "SIG-b7f47cd69c064c8c",
                   "entry_order_id": "PAPER-1d76574028224d0f", "realized_pnl": -89.89, "status": "CLOSED",
                   "opened_at": "2026-12-11T06:05:03Z", "updated_at": "2026-12-11T09:45:00.062000Z",
                   "mode": "paper", "track": "equity_a", "details": {}}
OLD_CANDLE_TEXT = ("symbol='BEL' timestamp=datetime.datetime(2026, 12, 11, 9, 25, tzinfo=datetime.timezone.utc) "
                   "open=420.1 high=420.5 low=419.9 close=420.0 volume=10493 interval='FIVE_MINUTE'")
SIGNAL = {"signal_id": "SIG-new1", "symbol": "TCS", "timestamp": "2026-12-11T09:30:00Z", "strategy": "ema",
          "side": "LONG", "price": 3000.0, "reason": "all four", "created_at": "2026-12-11T09:35:01Z",
          "track": "equity_a", "outcome": "PENDING"}


def rec(repo: str, method: str, at: str, *args, **kwargs) -> dict:
    return {"repo": repo, "method": method, "queued_at": at, "args": list(args), "kwargs": kwargs}


def write_file(path: Path, records: list, broken: bool = False) -> Path:
    lines = [json.dumps(r) for r in records]
    if broken:
        lines.append("{not json")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def day_records() -> list[dict]:
    return [
        rec("audit_log", "log", "2026-12-11T09:25:59.987127+00:00", "engine.warning",
            message="WARNING: MongoDB unavailable", db_status="down"),
        rec("audit_log", "log", "2026-12-11T09:25:59.987500+00:00", "engine.warning",  # same millisecond
            message="WARNING: second line in the same millisecond", db_status="down"),
        rec("candles", "upsert_many", "2026-12-11T09:30:03.25+00:00", [OLD_CANDLE_TEXT]),
        rec("signals", "insert", "2026-12-11T09:35:01+00:00", SIGNAL),
        rec("signals", "set_outcome", "2026-12-11T09:35:02+00:00", "SIG-new1", "SKIPPED",
            "2026-12-11T09:35:02Z", skip_reason="MongoDB unavailable"),
        rec("paper_orders", "insert", "2026-12-11T09:45:00.060771+00:00", EXIT_ORDER),
        rec("paper_trades", "insert", "2026-12-11T09:45:00.062565+00:00", TRADE),
        rec("positions", "upsert", "2026-12-11T09:45:00.062674+00:00", POSITION_CLOSED),
        rec("batch_stats", "upsert", "2026-12-11T09:45:03.46+00:00",
            {"track": "equity_a", "candle_end": "2026-12-11T09:45:00Z", "trade_date": "2026-12-11",
             "candles": 50, "evaluated": 0, "updated_at": "2026-12-11T09:45:03.459988Z"}),
        rec("system_state", "set", "2026-12-11T10:00:00.524232+00:00", "paper_trader_heartbeat",
            {"status": "stopped", "mode": "paper"}),
    ]


@pytest.fixture()
def db():
    database = mongomock.MongoClient(tz_aware=True)["autotrade_test"]
    mongo.ensure_indexes(database)
    repos = Repositories.from_db(database)
    # The state MongoDB was left in on 11 Dec: BEL bought at 11:35 IST and still OPEN.
    from autotrade.db.models import PaperOrder
    repos.paper_orders.insert(PaperOrder.model_validate(ENTRY_ORDER))
    database[mongo.POSITIONS].insert_one(Position.model_validate(
        {**POSITION_CLOSED, "quantity": 15, "status": "OPEN", "realized_pnl": 0.0,
         "updated_at": "2026-12-11T06:05:03Z"}).model_dump())
    return database


def counts(database) -> dict[str, int]:
    return {name: database[name].count_documents({}) for name in database.list_collection_names()}


def test_dry_run_lists_writes_and_changes_nothing(db, tmp_path) -> None:
    path = write_file(tmp_path / "unsaved_db_writes_2026-12-11.jsonl", day_records())
    before = counts(db)
    result = replay_file(db, path, apply=False)
    assert counts(db) == before  # nothing written
    text = format_result(result)
    assert "DRY RUN" in text
    assert "WOULD WRITE   order" in text and "PAPER-16b2bdbb20d947bc" in text
    assert "WOULD WRITE   trade" in text and "SQUARE_OFF @ 417.9 at 11 Dec 15:15 IST" in text
    assert "WOULD WRITE   position" in text and "BEL [equity_a] -> CLOSED" in text and "was OPEN" in text
    assert "WOULD WRITE   signal" in text and "SIG-new1" in text
    assert result.errors == 0 and result.count("write") == len(day_records())
    assert position_states(db, result.touched_positions()) == ["BEL [equity_a]: OPEN qty 15 | no closing trade"]


def test_apply_closes_bel_with_its_real_15_15_exit(db, tmp_path) -> None:
    path = write_file(tmp_path / "unsaved_db_writes_2026-12-11.jsonl", day_records())
    result = replay_file(db, path, apply=True)
    assert result.errors == 0
    assert position_states(db, [("BEL", "equity_a")]) == [
        "BEL [equity_a]: CLOSED qty 0 | exit SQUARE_OFF @ 417.9 at 11 Dec 15:15 IST, net -89.89"]
    repos = Repositories.from_db(db)
    assert repos.positions.find_open() == []
    pos = repos.positions.get("BEL")
    assert pos.updated_at == datetime(2026, 12, 11, 9, 45, 0, 62000, tzinfo=timezone.utc)  # original time kept
    assert repos.paper_orders.get("PAPER-16b2bdbb20d947bc").reason == "SQUARE_OFF"
    assert repos.signals.get("SIG-new1").outcome == "SKIPPED"
    assert db[mongo.CANDLES].find_one({"symbol": "BEL"})["close"] == 420.0  # old text format parsed
    assert db[mongo.AUDIT_LOG].count_documents({}) == 2  # both lines of the same millisecond
    assert repos.system_state.get("paper_trader_heartbeat")["status"] == "stopped"


def test_replay_is_idempotent(db, tmp_path) -> None:
    path = write_file(tmp_path / "unsaved_db_writes_2026-12-11.jsonl", day_records())
    replay_file(db, path, apply=True)
    after_first = counts(db)
    second = replay_file(db, path, apply=True)
    assert counts(db) == after_first  # NOT ONE duplicate
    assert second.count("write") == 0 and second.count("skip") == len(day_records())
    assert db[mongo.PAPER_TRADES].count_documents({"trade_id": TRADE["trade_id"]}) == 1
    # A dry run after the apply also has nothing to do.
    assert replay_file(db, path, apply=False).count("write") == 0


def test_duplicate_lines_in_one_file_are_written_once(db, tmp_path) -> None:
    records = day_records()
    path = write_file(tmp_path / "unsaved_db_writes_2026-12-11.jsonl", records + records)
    dry = replay_file(db, path, apply=False)
    applied = replay_file(db, path, apply=True)
    assert [a.action for a in dry.actions] == [a.action for a in applied.actions]  # dry run predicts the apply
    assert db[mongo.PAPER_ORDERS].count_documents({"paper_order_id": EXIT_ORDER["paper_order_id"]}) == 1
    assert db[mongo.AUDIT_LOG].count_documents({}) == 2


def test_records_are_processed_in_original_order(db, tmp_path) -> None:
    path = write_file(tmp_path / "unsaved_db_writes_2026-12-11.jsonl", day_records())
    result = replay_file(db, path, apply=True)
    assert [a.line for a in result.actions] == sorted(a.line for a in result.actions)
    assert [a.kind for a in result.actions][5:8] == ["order", "trade", "position"]


def test_a_stale_close_from_recovery_is_replaced_by_the_real_exit(db, tmp_path) -> None:
    # Someone restarted before replaying: recovery closed BEL as STALE_PREVIOUS_DAY.
    db[mongo.PAPER_ORDERS].insert_one({**EXIT_ORDER, "paper_order_id": "PAPER-stale", "reason": "STALE_PREVIOUS_DAY",
                                       "filled_at": datetime(2026, 12, 11, 9, 45, tzinfo=timezone.utc)})
    db[mongo.PAPER_TRADES].insert_one({**TRADE, "trade_id": "TRADE-stale", "exit_order_id": "PAPER-stale",
                                       "exit_reason": "STALE_PREVIOUS_DAY", "exit_price": 420.0})
    path = write_file(tmp_path / "unsaved_db_writes_2026-12-11.jsonl", day_records())
    dry = replay_file(db, path, apply=False)
    assert "WOULD REPLACE" in format_result(dry) and "TRADE-stale" in format_result(dry)
    replay_file(db, path, apply=True)
    trades = list(db[mongo.PAPER_TRADES].find({"entry_order_id": TRADE["entry_order_id"]}))
    assert [t["exit_reason"] for t in trades] == ["SQUARE_OFF"]
    assert db[mongo.PAPER_ORDERS].find_one({"paper_order_id": "PAPER-stale"}) is None


def test_a_newer_position_is_never_overwritten(db, tmp_path) -> None:
    # BEL was bought again on 14 Dec before the replay ran: that position must stay OPEN.
    db[mongo.POSITIONS].delete_many({})
    db[mongo.POSITIONS].insert_one(Position.model_validate(
        {**POSITION_CLOSED, "quantity": 10, "status": "OPEN", "entry_order_id": "PAPER-dec14",
         "opened_at": "2026-12-14T04:00:00Z", "updated_at": "2026-12-14T04:00:00Z"}).model_dump())
    path = write_file(tmp_path / "unsaved_db_writes_2026-12-11.jsonl", day_records())
    result = replay_file(db, path, apply=True)
    assert any(a.kind == "position" and a.action == "skip" and "NEWER" in a.reason for a in result.actions)
    assert Repositories.from_db(db).positions.get("BEL").status == "OPEN"


def test_bad_lines_are_reported_not_fatal(db, tmp_path) -> None:
    records = day_records() + [rec("mystery", "frobnicate", "2026-12-11T10:00:00+00:00", 1)]
    path = write_file(tmp_path / "unsaved_db_writes_2026-12-11.jsonl", records, broken=True)
    result = replay_file(db, path, apply=True)
    assert result.errors == 2
    assert Repositories.from_db(db).positions.get("BEL").status == "CLOSED"  # the rest was saved


def test_parse_candle_old_text_and_new_dict() -> None:
    candle = parse_candle(OLD_CANDLE_TEXT)
    assert candle.symbol == "BEL" and candle.timestamp == datetime(2026, 12, 11, 9, 25, tzinfo=timezone.utc)
    assert candle.volume == 10493
    assert parse_candle(candle.model_dump(mode="json")) == candle


def test_guard_now_saves_lists_of_models_as_json(tmp_path) -> None:
    """The cause of the unreadable candle text: lists were not converted."""
    guard = DbGuard()
    guard.status = "down"
    guard.call("candles", "upsert_many", lambda c: 0, ([parse_candle(OLD_CANDLE_TEXT)],), {})
    path = tmp_path / "unsaved_db_writes_2026-12-14.jsonl"
    guard.save_unsent(path)
    record = json.loads(path.read_text(encoding="utf-8"))
    assert record["args"][0][0]["symbol"] == "BEL"  # a dict now, not text


def test_startup_replay_moves_files_and_runs_before_recovery(db, tmp_path) -> None:
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    write_file(log_dir / "unsaved_db_writes_2026-12-11.jsonl", day_records())
    said: list[str] = []
    replay_pending(db, log_dir, say=said.append)
    assert pending_files(log_dir) == []
    assert (log_dir / "replayed" / "unsaved_db_writes_2026-12-11.jsonl").exists()
    assert "moved to" in said[0]
    # Restart recovery afterwards finds nothing to close as STALE.
    from autotrade.config import Settings
    from autotrade.engine.state_recovery import recover_state
    from autotrade.execution.factory import create_executor
    repos = Repositories.from_db(db)
    executor = create_executor(repos, settings=Settings(_env_file=None))
    report = recover_state(executor, repos, datetime(2026, 12, 14, 3, 30, tzinfo=timezone.utc))
    assert report.stale_closed == [] and report.restored == []
    assert db[mongo.PAPER_TRADES].count_documents({"exit_reason": "STALE_PREVIOUS_DAY"}) == 0


def test_startup_replay_keeps_a_file_with_errors(db, tmp_path) -> None:
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    write_file(log_dir / "unsaved_db_writes_2026-12-11.jsonl", day_records(), broken=True)
    said: list[str] = []
    replay_pending(db, log_dir, say=said.append)
    assert len(pending_files(log_dir)) == 1 and "WARNING" in said[0]


def test_replayed_file_names_never_overwrite(db, tmp_path) -> None:
    log_dir = tmp_path / "logs"
    (log_dir / "replayed").mkdir(parents=True)
    (log_dir / "replayed" / "unsaved_db_writes_2026-12-11.jsonl").write_text("old", encoding="utf-8")
    write_file(log_dir / "unsaved_db_writes_2026-12-11.jsonl", day_records())
    replay_pending(db, log_dir, say=lambda _: None)
    assert (log_dir / "replayed" / "unsaved_db_writes_2026-12-11.1.jsonl").exists()
    assert (log_dir / "replayed" / "unsaved_db_writes_2026-12-11.jsonl").read_text(encoding="utf-8") == "old"


def test_trader_replays_before_restart_recovery() -> None:
    source = (Path(__file__).resolve().parent.parent / "scripts" / "run_paper_trader.py").read_text(encoding="utf-8")
    assert source.index("replay_pending(db, LOG_DIR") < source.index("engine.start(utc_now())")


def test_script_dry_run_then_apply(db, tmp_path, capsys) -> None:
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "replay_script", Path(__file__).resolve().parent.parent / "scripts" / "replay_unsaved_writes.py")
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    path = write_file(log_dir / "unsaved_db_writes_2026-12-11.jsonl", day_records())
    opener = lambda: (db, lambda: None)  # noqa: E731
    assert script.main([str(path), "--dry-run"], opener=opener, log_dir=log_dir) == 0
    out = capsys.readouterr().out
    assert "DRY RUN: nothing was changed" in out and path.exists()
    assert "BEL [equity_a]: OPEN" in out
    assert script.main([str(path), "--apply"], opener=opener, log_dir=log_dir) == 0
    out = capsys.readouterr().out
    assert "BEL [equity_a]: CLOSED qty 0 | exit SQUARE_OFF @ 417.9 at 11 Dec 15:15 IST" in out
    assert not path.exists() and (log_dir / "replayed" / path.name).exists()
    assert script.main(["--dry-run"], opener=opener, log_dir=log_dir) == 0  # no files left: fine
    assert "Nothing to do" in capsys.readouterr().out


_LOGS = Path(__file__).resolve().parent.parent / "logs"
REAL_FILE = next((p for p in (_LOGS / "unsaved_db_writes_2026-12-11.jsonl",
                              _LOGS / "replayed" / "unsaved_db_writes_2026-12-11.jsonl") if p.exists()),
                 _LOGS / "unsaved_db_writes_2026-12-11.jsonl")


@pytest.mark.skipif(not REAL_FILE.exists(), reason="the real 11 Dec file is only on the trading PC")
def test_real_11_dec_file_closes_bel_lt_powergrid(tmp_path) -> None:
    database = mongomock.MongoClient(tz_aware=True)["real"]
    mongo.ensure_indexes(database)
    for line in REAL_FILE.read_text(encoding="utf-8").splitlines():
        record = json.loads(line)
        if record["repo"] == "positions":  # as MongoDB has them now: still OPEN
            open_doc = {**record["args"][0], "status": "OPEN", "quantity": 1, "updated_at": "2026-12-11T06:00:00Z"}
            database[mongo.POSITIONS].insert_one(Position.model_validate(open_doc).model_dump())
    copy = tmp_path / REAL_FILE.name
    copy.write_bytes(REAL_FILE.read_bytes())
    result = replay_file(database, copy, apply=True)
    assert result.errors == 0
    states = position_states(database, result.touched_positions())
    assert [s.split(" [")[0] for s in states] == ["BEL", "LT", "POWERGRID"]
    assert all("CLOSED qty 0 | exit SQUARE_OFF" in s and "11 Dec 15:15 IST" in s for s in states)
    assert replay_file(database, copy, apply=True).count("write") == 0
