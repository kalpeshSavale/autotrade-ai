"""Replay MongoDB writes that could not be saved during an outage.

When MongoDB is down at the end of the day, DbGuard writes every queued write
to logs/unsaved_db_writes_<date>.jsonl (one JSON object per line, in the order
they happened). This module puts them into MongoDB afterwards.

Rules:
* ORIGINAL ORDER: lines are processed top to bottom.
* IDEMPOTENT: running it twice never creates a duplicate. Every record is
  looked up first by its own id (paper_order_id, trade_id, signal_id, ...);
  if it is already there it is skipped.
* NEVER OVERWRITES NEWER DATA: a position, run or system value that is newer
  in MongoDB than in the file is left alone.
* A "STALE_PREVIOUS_DAY" close made by restart recovery (because the real exit
  was never saved) is REPLACED by the real exit from the file.
* dry_run=True only reads MongoDB and reports what would be written.

Used by scripts/replay_unsaved_writes.py and, automatically, by the paper
trader at start-up (before restart recovery); processed files are moved to
logs/replayed/.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from pydantic import BaseModel, Field

from autotrade.db import mongo
from autotrade.db.models import (AuditEvent, BatchStat, Candle, DailySummary, PaperOrder, PaperTrade, Position,
                                 Signal, StrategyVersion, SystemState, TradingRun, track_query)
from autotrade.db.repo_base import to_document
from autotrade.timeutils import UTC, ensure_utc

logger = logging.getLogger(__name__)

FILE_PATTERN = "unsaved_db_writes_*.jsonl"
REPLAYED_DIR = "replayed"
STALE_REASON = "STALE_PREVIOUS_DAY"

# What each kind of record is called in the report.
KIND = {("paper_orders", "insert"): "order", ("paper_trades", "insert"): "trade",
        ("positions", "upsert"): "position", ("signals", "insert"): "signal",
        ("signals", "set_outcome"): "signal outcome", ("paper_orders", "update_status"): "order status",
        ("audit_log", "log"): "audit line", ("candles", "upsert_many"): "candles",
        ("candles", "upsert_dataframe"): "candles", ("batch_stats", "upsert"): "batch stats",
        ("system_state", "set"): "system state", ("runs", "upsert"): "run",
        ("daily_summary", "upsert"): "daily summary", ("strategy_versions", "upsert"): "strategy version"}
# Shown one by one in the report; the rest are only counted.
IMPORTANT = {"order", "trade", "position", "signal", "signal outcome", "order status", "run", "daily summary"}


class ReplayAction(BaseModel):
    line: int
    kind: str
    action: str  # "write", "replace", "skip" or "error"
    summary: str
    reason: str = ""


class ReplayResult(BaseModel):
    path: str
    applied: bool
    actions: list[ReplayAction] = Field(default_factory=list)

    def count(self, action: str) -> int:
        return sum(1 for a in self.actions if a.action == action)

    @property
    def errors(self) -> int:
        return self.count("error")

    def touched_positions(self) -> list[tuple[str, str]]:
        """(symbol, track) of every position record in the file."""
        return list(dict.fromkeys(_position_key(a.summary) for a in self.actions
                                  if a.kind == "position" and _position_key(a.summary)))


def _position_key(summary: str) -> tuple[str, str]:
    match = re.match(r"(\S+) \[(\S+)\]", summary)
    return (match.group(1), match.group(2)) if match else ("", "")


# ---------------------------------------------------------------- reading the file

def read_records(path: Path) -> list[tuple[int, dict[str, Any]]]:
    """(line number, record) for every non-empty line. A broken line is returned
    as {"_error": ...} so it is reported instead of stopping the replay."""
    records = []
    for number, text in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not text.strip():
            continue
        try:
            records.append((number, json.loads(text)))
        except json.JSONDecodeError as exc:
            records.append((number, {"_error": f"not valid JSON ({exc.msg})"}))
    return records


_CANDLE_RE = re.compile(
    r"symbol='(?P<symbol>[^']+)' timestamp=datetime\.datetime\((?P<parts>[\d, ]+?)(?:, tzinfo=[^)]*)?\) "
    r"open=(?P<open>[-\d.e+]+) high=(?P<high>[-\d.e+]+) low=(?P<low>[-\d.e+]+) "
    r"close=(?P<close>[-\d.e+]+) volume=(?P<volume>\d+) interval='(?P<interval>[^']+)'")


def parse_candle(item: Any) -> Candle:
    """A candle from the file: a dict (current format) or the text form older files used,
    e.g. "symbol='BEL' timestamp=datetime.datetime(2026, 12, 11, 9, 25, tzinfo=...) open=..."."""
    if isinstance(item, dict):
        return Candle.model_validate(item)
    match = _CANDLE_RE.fullmatch(str(item).strip())
    if match is None:
        raise ValueError(f"unreadable candle: {str(item)[:80]}")
    parts = [int(p) for p in match.group("parts").split(",")]
    return Candle(symbol=match.group("symbol"), timestamp=datetime(*parts, tzinfo=timezone.utc),
                  open=float(match.group("open")), high=float(match.group("high")),
                  low=float(match.group("low")), close=float(match.group("close")),
                  volume=int(match.group("volume")), interval=match.group("interval"))


def _ms(value: datetime) -> datetime:
    """MongoDB keeps times to the millisecond: compare (and store) them that way."""
    return value.replace(microsecond=value.microsecond // 1000 * 1000)


def _queued_at(record: dict[str, Any]) -> datetime:
    return _ms(ensure_utc(datetime.fromisoformat(record["queued_at"])))


def _when(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return _ms(ensure_utc(value) if value.tzinfo else value.replace(tzinfo=UTC))
    return _ms(ensure_utc(datetime.fromisoformat(str(value).replace("Z", "+00:00"))))


# ---------------------------------------------------------------- the replayer

class Replayer:
    """Processes the records of one file in order (dry run or for real)."""

    def __init__(self, db: Any, apply: bool, source: str) -> None:
        self.db = db
        self.apply = apply
        self.source = source
        # Ids "written" earlier in this run: a dry run must also see its own planned writes.
        self._planned: set[tuple[str, str]] = set()
        # Documents "written" earlier in this run (a dry run reads these before MongoDB).
        self._docs: dict[tuple[str, str], dict[str, Any]] = {}

    def col(self, name: str) -> Any:
        return self.db[name]

    def process(self, number: int, record: dict[str, Any]) -> ReplayAction:
        if "_error" in record:
            return ReplayAction(line=number, kind="?", action="error", summary="", reason=record["_error"])
        repo, method = record.get("repo", "?"), record.get("method", "?")
        kind = KIND.get((repo, method), f"{repo}.{method}")
        handler: Callable[[dict[str, Any]], tuple[str, str, str]] | None = getattr(
            self, f"_{repo}_{method}", None)
        if handler is None:
            return ReplayAction(line=number, kind=kind, action="error", summary=f"{repo}.{method}",
                                reason="this kind of write cannot be replayed")
        try:
            action, summary, reason = handler(record)
        except Exception as exc:  # one bad line must not stop the others
            return ReplayAction(line=number, kind=kind, action="error", summary=f"{repo}.{method}",
                                reason=f"{type(exc).__name__}: {exc}"[:200])
        return ReplayAction(line=number, kind=kind, action=action, summary=summary, reason=reason)

    def _seen(self, collection: str, key: str) -> bool:
        return (collection, key) in self._planned

    def _plan(self, collection: str, key: str) -> None:
        self._planned.add((collection, key))

    def _find(self, collection: str, key: str, query: dict[str, Any]) -> dict[str, Any] | None:
        """The document as it is (or, in a dry run, as it would be) at this point of the file."""
        if (collection, key) in self._docs:
            return self._docs[(collection, key)]
        return self.col(collection).find_one(query)

    def _store(self, collection: str, key: str, doc: dict[str, Any]) -> None:
        self._docs[(collection, key)] = doc
        self._plan(collection, key)

    # ------------------------------------------------------------ trading records

    def _paper_orders_insert(self, record: dict[str, Any]) -> tuple[str, str, str]:
        order = PaperOrder.model_validate(record["args"][0])
        summary = (f"{order.symbol} [{order.track}] {order.purpose} {order.side} x{order.quantity} "
                   f"@ {order.fill_price} ({order.reason}) {order.paper_order_id}")
        if self._seen(mongo.PAPER_ORDERS, order.paper_order_id) or \
                self.col(mongo.PAPER_ORDERS).find_one({"paper_order_id": order.paper_order_id}):
            return "skip", summary, "already in MongoDB"
        if self.apply:
            self.col(mongo.PAPER_ORDERS).insert_one(to_document(order))
        self._plan(mongo.PAPER_ORDERS, order.paper_order_id)
        return "write", summary, ""

    def _paper_trades_insert(self, record: dict[str, Any]) -> tuple[str, str, str]:
        trade = PaperTrade.model_validate(record["args"][0])
        summary = (f"{trade.symbol} [{trade.track}] {trade.direction} x{trade.quantity} exit "
                   f"{trade.exit_reason} @ {trade.exit_price} at {_ist(trade.exit_time)} IST, "
                   f"net {trade.net_pnl:+.2f} {trade.trade_id}")
        trades = self.col(mongo.PAPER_TRADES)
        if self._seen(mongo.PAPER_TRADES, trade.trade_id) or trades.find_one({"trade_id": trade.trade_id}):
            return "skip", summary, "already in MongoDB"
        stale = trades.find_one({"entry_order_id": trade.entry_order_id, "exit_reason": STALE_REASON})
        action, reason = "write", ""
        if stale is not None:
            action, reason = "replace", f"replaces the {STALE_REASON} close {stale.get('trade_id')}"
            if self.apply:
                trades.delete_one({"_id": stale["_id"]})
                if stale.get("exit_order_id"):
                    self.col(mongo.PAPER_ORDERS).delete_one({"paper_order_id": stale["exit_order_id"],
                                                             "reason": STALE_REASON})
        if self.apply:
            trades.insert_one(to_document(trade))
        self._plan(mongo.PAPER_TRADES, trade.trade_id)
        return action, summary, reason

    def _positions_upsert(self, record: dict[str, Any]) -> tuple[str, str, str]:
        position = Position.model_validate(record["args"][0])
        summary = (f"{position.symbol} [{position.track}] -> {position.status} qty {position.quantity}"
                   f"{f' realised {position.realized_pnl:+.2f}' if position.status == 'CLOSED' else ''}")
        query = {"symbol": position.symbol, **track_query(position.track)}
        plan_key = f"{position.symbol}|{position.track}"
        existing = self._find(mongo.POSITIONS, plan_key, query)
        if existing is not None:
            opened = _ms(position.opened_at)
            same_trade = (existing.get("entry_order_id") == position.entry_order_id
                          or _when(existing.get("opened_at")) == opened)
            if not same_trade and (_when(existing.get("opened_at")) or opened) > opened:
                return "skip", summary, "MongoDB has a NEWER position for this symbol (left alone)"
            if (same_trade and existing.get("status") == position.status
                    and existing.get("quantity") == position.quantity
                    and (_when(existing.get("updated_at")) or position.updated_at) >= _ms(position.updated_at)):
                return "skip", summary, "already up to date"
        if self.apply:
            # Written as-is (keeps the original updated_at; the repository would use "now").
            self.col(mongo.POSITIONS).replace_one(query, to_document(position), upsert=True)
        self._store(mongo.POSITIONS, plan_key, to_document(position))
        was = existing.get("status") if existing else "missing"
        return "write", summary, f"was {was} in MongoDB"

    def _signals_insert(self, record: dict[str, Any]) -> tuple[str, str, str]:
        signal = Signal.model_validate(record["args"][0])
        summary = f"{signal.symbol} [{signal.track}] {signal.side} at {_ist(signal.timestamp)} IST {signal.signal_id}"
        if self._seen(mongo.SIGNALS, signal.signal_id) or \
                self.col(mongo.SIGNALS).find_one({"signal_id": signal.signal_id}):
            return "skip", summary, "already in MongoDB"
        if self.apply:
            self.col(mongo.SIGNALS).insert_one(to_document(signal))
        self._plan(mongo.SIGNALS, signal.signal_id)
        return "write", summary, ""

    def _signals_set_outcome(self, record: dict[str, Any]) -> tuple[str, str, str]:
        args, kwargs = list(record["args"]), dict(record["kwargs"])
        signal_id = args[0] if args else kwargs.pop("signal_id")
        outcome = args[1] if len(args) > 1 else kwargs.pop("outcome")
        at = _when(args[2] if len(args) > 2 else kwargs.pop("at"))
        kwargs.pop("signal_id", None), kwargs.pop("outcome", None), kwargs.pop("at", None)
        summary = f"{signal_id} -> {outcome}"
        current = self._find(mongo.SIGNALS + ".outcome", signal_id, {"signal_id": signal_id})
        if current is not None and current.get("outcome") in ("ENTERED", "SKIPPED"):
            return "skip", summary, f"already {current.get('outcome')}"
        if current is None and not self._seen(mongo.SIGNALS, signal_id):
            return "skip", summary, "signal not found in MongoDB"
        if self.apply:  # same rule as SignalRepository.set_outcome: a final outcome is never overwritten
            self.col(mongo.SIGNALS).update_one(
                {"signal_id": signal_id, "outcome": {"$nin": ["ENTERED", "SKIPPED"]}},
                {"$set": {"outcome": outcome, "outcome_at": at, **kwargs}})
        self._store(mongo.SIGNALS + ".outcome", signal_id, {"outcome": outcome})
        return "write", summary, ""

    def _paper_orders_update_status(self, record: dict[str, Any]) -> tuple[str, str, str]:
        order_id, status = record["args"][0], record["args"][1]
        current = self._find(mongo.PAPER_ORDERS + ".status", order_id, {"paper_order_id": order_id})
        summary = f"{order_id} -> {status}"
        if current is not None and current.get("status") == status:
            return "skip", summary, "already that status"
        if current is None and not self._seen(mongo.PAPER_ORDERS, order_id):
            return "skip", summary, "order not found in MongoDB"
        if self.apply:
            self.col(mongo.PAPER_ORDERS).update_one({"paper_order_id": order_id},
                                                    {"$set": {"status": status, "updated_at": _queued_at(record)}})
        self._store(mongo.PAPER_ORDERS + ".status", order_id, {"status": status})
        return "write", summary, ""

    # ------------------------------------------------------------ journal / system records

    def _audit_log_log(self, record: dict[str, Any]) -> tuple[str, str, str]:
        kwargs = dict(record["kwargs"])
        actor = kwargs.pop("actor", "system")
        event = AuditEvent(timestamp=_queued_at(record), event=record["args"][0], actor=actor,
                           details={**kwargs, "replayed_from": self.source})
        summary = f"{event.event}: {str(kwargs.get('message', ''))[:70]}"
        key = {"event": event.event, "timestamp": event.timestamp}
        if "message" in kwargs:
            key["details.message"] = kwargs["message"]
        if self._seen(mongo.AUDIT_LOG, repr(sorted(key.items()))) or self.col(mongo.AUDIT_LOG).find_one(key):
            return "skip", summary, "already in MongoDB"
        if self.apply:
            self.col(mongo.AUDIT_LOG).insert_one(to_document(event))
        self._plan(mongo.AUDIT_LOG, repr(sorted(key.items())))
        return "write", summary, ""

    def _candles_upsert_many(self, record: dict[str, Any]) -> tuple[str, str, str]:
        candles = [parse_candle(item) for item in record["args"][0]]
        new = 0
        for candle in candles:
            key = {"symbol": candle.symbol, "interval": candle.interval, "timestamp": candle.timestamp}
            planned_key = f"{candle.symbol}|{candle.interval}|{candle.timestamp.isoformat()}"
            if not self._seen(mongo.CANDLES, planned_key) and self.col(mongo.CANDLES).find_one(key) is None:
                new += 1
            self._plan(mongo.CANDLES, planned_key)
            if self.apply:  # an upsert on the unique key: never a duplicate
                self.col(mongo.CANDLES).update_one(key, {"$set": to_document(candle)}, upsert=True)
        first = candles[0].timestamp if candles else None
        summary = f"{len(candles)} candle(s){f' at {_ist(first)} IST' if first else ''}"
        if new == 0:
            return "skip", summary, "already in MongoDB"
        return "write", summary, f"{new} new"

    def _candles_upsert_dataframe(self, record: dict[str, Any]) -> tuple[str, str, str]:
        return "skip", f"{record['args'][0]} {record['args'][1] if len(record['args']) > 1 else ''}".strip(), \
            "candle table was not saved in the file; it is downloaded again when needed"

    def _batch_stats_upsert(self, record: dict[str, Any]) -> tuple[str, str, str]:
        stat = BatchStat.model_validate(record["args"][0])
        query = {"track": stat.track, "candle_end": stat.candle_end}
        summary = f"{stat.track} {_ist(stat.candle_end)} IST"
        plan_key = f"{stat.track}|{stat.candle_end.isoformat()}"
        if self._find(mongo.BATCH_STATS, plan_key, query):
            return "skip", summary, "already in MongoDB"
        if self.apply:
            self.col(mongo.BATCH_STATS).replace_one(query, to_document(stat), upsert=True)
        self._store(mongo.BATCH_STATS, plan_key, to_document(stat))
        return "write", summary, ""

    def _system_state_set(self, record: dict[str, Any]) -> tuple[str, str, str]:
        key, value = record["args"][0], record["args"][1]
        state = SystemState(key=key, value=value, updated_at=_queued_at(record))
        current = self._find(mongo.SYSTEM_STATE, key, {"key": key})
        if current is not None and (_when(current.get("updated_at")) or state.updated_at) >= state.updated_at:
            return "skip", key, "MongoDB has a newer value"
        if self.apply:
            self.col(mongo.SYSTEM_STATE).replace_one({"key": key}, to_document(state), upsert=True)
        self._store(mongo.SYSTEM_STATE, key, to_document(state))
        return "write", key, ""

    def _runs_upsert(self, record: dict[str, Any]) -> tuple[str, str, str]:
        run = TradingRun.model_validate(record["args"][0])
        current = self._find(mongo.RUNS, run.run_id, {"run_id": run.run_id})
        summary = f"{run.run_id} ({len(run.starts)} start(s), stopped {_ist(run.stopped_at)} IST)"
        if current is not None:
            starts = len(current.get("starts") or [])
            if starts > len(run.starts):
                return "skip", summary, "MongoDB has a newer run record (more starts)"
            if starts == len(run.starts) and _when(current.get("stopped_at")) == _when(run.stopped_at):
                return "skip", summary, "already up to date"
        if self.apply:
            self.col(mongo.RUNS).replace_one({"run_id": run.run_id}, to_document(run), upsert=True)
        self._store(mongo.RUNS, run.run_id, to_document(run))
        return "write", summary, ""

    def _daily_summary_upsert(self, record: dict[str, Any]) -> tuple[str, str, str]:
        summary_doc = DailySummary.model_validate(record["args"][0])
        current = self._find(mongo.DAILY_SUMMARY, summary_doc.trade_date, {"trade_date": summary_doc.trade_date})
        if current is not None and (_when(current.get("updated_at")) or _queued_at(record)) >= _queued_at(record):
            return "skip", summary_doc.trade_date, "MongoDB has a newer summary"
        if self.apply:
            self.col(mongo.DAILY_SUMMARY).replace_one({"trade_date": summary_doc.trade_date},
                                                      to_document(summary_doc), upsert=True)
        self._store(mongo.DAILY_SUMMARY, summary_doc.trade_date,
                    {**to_document(summary_doc), "updated_at": _queued_at(record)})
        return "write", summary_doc.trade_date, ""

    def _strategy_versions_upsert(self, record: dict[str, Any]) -> tuple[str, str, str]:
        version = StrategyVersion.model_validate(record["args"][0])
        if self.col(mongo.STRATEGY_VERSIONS).find_one({"strategy_version_id": version.strategy_version_id}):
            return "skip", version.strategy_version_id, "already in MongoDB"
        if self.apply:
            from autotrade.db.repo_journal import StrategyVersionRepository
            StrategyVersionRepository(self.db).upsert(version)
        return "write", version.strategy_version_id, ""


def _ist(value: datetime | None) -> str:
    if value is None:
        return "?"
    from autotrade.timeutils import IST
    return f"{ensure_utc(value).astimezone(IST):%d %b %H:%M}"


# ---------------------------------------------------------------- files

def replay_file(db: Any, path: Path, apply: bool) -> ReplayResult:
    """Replay (or, with apply=False, only check) one unsaved-writes file, in order."""
    replayer = Replayer(db, apply, source=path.name)
    result = ReplayResult(path=str(path), applied=apply)
    for number, record in read_records(path):
        result.actions.append(replayer.process(number, record))
    return result


def position_states(db: Any, keys: list[tuple[str, str]]) -> list[str]:
    """One line per position after the replay: status, and the exit of its last trade."""
    lines = []
    for symbol, track in keys:
        pos = db[mongo.POSITIONS].find_one({"symbol": symbol, **track_query(track)})
        if pos is None:
            lines.append(f"{symbol} [{track}]: no position record")
            continue
        trade = db[mongo.PAPER_TRADES].find_one({"entry_order_id": pos.get("entry_order_id")},
                                                sort=[("exit_time", -1)]) if pos.get("entry_order_id") else None
        exit_text = (f"exit {trade.get('exit_reason')} @ {trade.get('exit_price')} at "
                     f"{_ist(_when(trade.get('exit_time')))} IST, net {trade.get('net_pnl'):+.2f}"
                     if trade else "no closing trade")
        lines.append(f"{symbol} [{track}]: {pos.get('status')} qty {pos.get('quantity')} | {exit_text}")
    return lines


def format_result(result: ReplayResult, verbose: bool = False) -> str:
    verb = "WRITTEN" if result.applied else "WOULD WRITE"
    lines = [f"File: {result.path}", f"Mode: {'APPLY' if result.applied else 'DRY RUN (nothing is changed)'}", ""]
    important = [a for a in result.actions if a.kind in IMPORTANT or a.action == "error" or verbose]
    for a in important:
        label = {"write": verb, "replace": "REPLACE" if result.applied else "WOULD REPLACE",
                 "skip": "skip", "error": "ERROR"}[a.action]
        lines.append(f"  line {a.line:>4}  {label:<13} {a.kind:<15} {a.summary}"
                     + (f"  ({a.reason})" if a.reason else ""))
    others: dict[str, list[int]] = {}
    for a in result.actions:
        if a.kind in IMPORTANT or verbose or a.action == "error":
            continue
        counts = others.setdefault(a.kind, [0, 0])
        counts[0 if a.action in ("write", "replace") else 1] += 1
    if others:
        lines.append("")
        for kind, (write, skip) in sorted(others.items()):
            lines.append(f"  {kind:<15} {write} {verb.lower()}, {skip} skipped")
    lines.append("")
    lines.append(f"Total: {len(result.actions)} record(s): {result.count('write')} {verb.lower()}, "
                 f"{result.count('replace')} replace, {result.count('skip')} skipped, {result.errors} error(s)")
    return "\n".join(lines)


def pending_files(log_dir: Path) -> list[Path]:
    return sorted(p for p in log_dir.glob(FILE_PATTERN) if p.is_file())


def move_to_replayed(path: Path) -> Path:
    """Move a processed file to logs/replayed/ (never overwrites an earlier one)."""
    target_dir = path.parent / REPLAYED_DIR
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / path.name
    counter = 1
    while target.exists():
        target = target_dir / f"{path.stem}.{counter}{path.suffix}"
        counter += 1
    shutil.move(str(path), str(target))
    return target


def replay_pending(db: Any, log_dir: Path, say: Callable[[str], Any] = print) -> list[ReplayResult]:
    """At trader start-up (BEFORE restart recovery): replay every unsaved-writes file and
    move it to logs/replayed/. A file with errors stays where it is (and is reported)."""
    results = []
    for path in pending_files(log_dir):
        try:
            result = replay_file(db, path, apply=True)
        except Exception as exc:  # never stops the trader from starting
            say(f"WARNING: could not replay {path.name} ({type(exc).__name__}); it stays in {log_dir}")
            logger.exception("Replay of %s failed", path)
            continue
        results.append(result)
        written = result.count("write") + result.count("replace")
        if result.errors:
            say(f"WARNING: replayed {path.name}: {written} record(s) saved, {result.errors} could not be "
                f"replayed; the file stays in {log_dir} (check it with scripts\\replay_unsaved_writes.py)")
            logger.warning("Replay of %s had %d error(s)", path, result.errors)
            continue
        target = move_to_replayed(path)
        say(f"Saved {written} record(s) from {path.name} to MongoDB "
            f"({result.count('skip')} already there); file moved to {target}")
        logger.info("Replayed %s: %d written, %d skipped", path, written, result.count("skip"))
    return results
