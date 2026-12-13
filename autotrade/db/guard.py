"""Keep the paper trader running when MongoDB is unreachable (FAIL CLOSED).

What happened in the first live session: at 11:16 the MongoDB connection
was reset, a routine read of the kill switch raised an exception, and the
whole trader crashed.

DbGuard sits between the trading code and every repository:

* While MongoDB works, calls go straight through (with a time limit, so a
  dead connection fails in seconds instead of hanging).
* When a call fails with a connection error, the guard marks the database
  DOWN and tells its listener (the console prints a warning). Then:
    - WRITES (new paper orders, trades, positions, candles, audit lines) are
      kept in memory in their original order and saved later. Nothing is lost.
    - READS raise DatabaseUnavailable at once. The risk manager treats that as
      "not safe": NEW ENTRIES ARE BLOCKED. Open positions keep being managed
      in memory (stop-loss, target and the 15:15 square-off do not need the
      database).
* maybe_reconnect() is called by the main loop. It pings MongoDB with growing
  waits (5 s, 10 s, 20 s ... at most 60 s). When the ping works, the queued
  writes are saved in order, and only then is the database marked UP again.
"""

from __future__ import annotations

import functools
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

import pymongo
from pymongo.errors import ConnectionFailure, DuplicateKeyError, ExecutionTimeout

from autotrade.log_redaction import short_error
from autotrade.timeutils import ensure_utc, utc_now

logger = logging.getLogger(__name__)

# Errors that mean "the database cannot be reached" (AutoReconnect,
# NetworkTimeout, ServerSelectionTimeoutError, NotPrimaryError, ...).
OUTAGE_ERRORS: tuple[type[BaseException], ...] = (ConnectionFailure, ExecutionTimeout)

WRITE_METHODS = frozenset({"insert", "upsert", "upsert_many", "upsert_dataframe", "set", "log",
                           "update_status", "set_outcome"})
# What a queued write returns instead of the database's answer.
_RETURNS_FIRST_ARG = frozenset({"insert", "upsert"})
_RETURNS_ZERO = frozenset({"upsert_many", "upsert_dataframe"})
# Writes that may be dropped if the queue is full (never orders/trades/positions).
LOW_PRIORITY = frozenset({"audit_log", "candles", "signals", "batch_stats"})

StatusListener = Callable[[str, dict[str, Any]], None]


class DatabaseUnavailable(RuntimeError):
    """MongoDB cannot be reached right now (the caller must fail closed)."""


@dataclass
class PendingWrite:
    repo: str
    method: str
    fn: Callable[..., Any]
    args: tuple[Any, ...]
    kwargs: dict[str, Any]
    queued_at: datetime
    key: tuple[str, ...] | None = None  # writes with the same key replace each other

    def describe(self) -> dict[str, Any]:
        return {"repo": self.repo, "method": self.method, "queued_at": self.queued_at.isoformat(),
                "args": [_jsonable(a) for a in self.args],
                "kwargs": {k: _jsonable(v) for k, v in self.kwargs.items()}}


def _jsonable(value: Any) -> Any:
    """Make a queued write's argument JSON-friendly. Lists are converted item by item
    (11 Dec 2026: a list of candles was saved as text instead of as JSON)."""
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    if hasattr(value, "to_dict"):  # pandas DataFrame
        return f"<{type(value).__name__} with {len(value)} rows>"
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_jsonable(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, datetime):
        return value.isoformat()
    return value


@dataclass
class DbGuard:
    ping: Callable[[], Any] | None = None  # raises if MongoDB is unreachable
    clock: Callable[[], datetime] = utc_now
    retry_wait: tuple[float, float] = (5.0, 60.0)  # first and longest wait between pings
    op_timeout: float = 10.0  # seconds a single database call may take
    max_pending: int = 50_000
    listener: StatusListener | None = None

    status: str = field(default="connected", init=False)  # "connected" or "down"
    down_since: datetime | None = field(default=None, init=False)
    last_error: str = field(default="", init=False)
    attempts: int = field(default=0, init=False)
    next_retry_at: datetime | None = field(default=None, init=False)
    pending: list[PendingWrite] = field(default_factory=list, init=False)
    dropped: int = field(default=0, init=False)
    _wait: float = field(default=0.0, init=False)

    # ------------------------------------------------------------ status

    @property
    def available(self) -> bool:
        return self.status == "connected"

    def describe(self) -> str:
        """Short text for console lines, e.g. 'DB: DOWN 2m (entries blocked, 14 writes waiting)'."""
        if self.available:
            return "DB: ok"
        minutes = int((self.clock() - self.down_since).total_seconds() // 60) if self.down_since else 0
        return (f"DB: DOWN {minutes}m (new entries blocked, "
                f"{len(self.pending)} write(s) waiting)")

    def status_info(self) -> dict[str, Any]:
        """For the heartbeat document."""
        return {"db_status": self.status, "db_down_since": self.down_since,
                "db_last_error": self.last_error, "db_pending_writes": len(self.pending),
                "db_dropped_writes": self.dropped, "db_next_retry_at": self.next_retry_at}

    def _notify(self, event: str, **info: Any) -> None:
        if self.listener is not None:
            try:
                self.listener(event, info)
            except Exception as exc:  # the listener must never break trading
                logger.warning("DB status listener failed: %s", short_error(exc))

    def mark_down(self, exc: BaseException | str) -> None:
        self.last_error = exc if isinstance(exc, str) else short_error(exc)
        if not self.available:
            return
        now = ensure_utc(self.clock())
        self.status, self.down_since, self.attempts = "down", now, 0
        self._wait = self.retry_wait[0]
        self.next_retry_at = now + timedelta(seconds=self._wait)
        logger.warning("MongoDB unavailable: %s", self.last_error)
        self._notify("down", error=self.last_error, retry_in=self._wait)

    # ------------------------------------------------------------ calls

    def call(self, repo: str, method: str, fn: Callable[..., Any], args: tuple[Any, ...],
             kwargs: dict[str, Any]) -> Any:
        is_write = method in WRITE_METHODS
        if not self.available:
            if is_write:
                return self._queue(repo, method, fn, args, kwargs)
            raise DatabaseUnavailable(f"MongoDB unavailable ({self.last_error})")
        try:
            with pymongo.timeout(self.op_timeout):
                return fn(*args, **kwargs)
        except OUTAGE_ERRORS as exc:
            self.mark_down(exc)
            if is_write:
                return self._queue(repo, method, fn, args, kwargs)
            raise DatabaseUnavailable(f"MongoDB unavailable ({self.last_error})") from exc

    def _queue(self, repo: str, method: str, fn: Callable[..., Any], args: tuple[Any, ...],
               kwargs: dict[str, Any]) -> Any:
        key = (repo, method, str(args[0])) if (repo, method) == ("system_state", "set") and args else None
        if key is not None:
            self.pending = [p for p in self.pending if p.key != key]  # keep only the newest value
        if len(self.pending) >= self.max_pending and repo in LOW_PRIORITY:
            self.dropped += 1
        else:
            self.pending.append(PendingWrite(repo, method, fn, args, dict(kwargs),
                                             ensure_utc(self.clock()), key))
        if method in _RETURNS_FIRST_ARG and args:
            return args[0]
        return 0 if method in _RETURNS_ZERO else None

    # ------------------------------------------------------------ recovery

    def maybe_reconnect(self, force: bool = False) -> bool:
        """If the database is down and a retry is due (or force=True), ping it and
        save the queued writes. Returns True if the database is up."""
        if self.available:
            return True
        now = ensure_utc(self.clock())
        if not force and self.next_retry_at is not None and now < self.next_retry_at:
            return False
        self.attempts += 1
        try:
            if self.ping is not None:
                with pymongo.timeout(min(self.op_timeout, 5.0)):
                    self.ping()
            saved = self.flush()
        except Exception as exc:  # still down (or failed again half-way through saving)
            self.last_error = short_error(exc)
            self._wait = min(max(self._wait, self.retry_wait[0]) * 2, self.retry_wait[1])
            self.next_retry_at = now + timedelta(seconds=self._wait)
            logger.info("MongoDB still unavailable (attempt %d): %s", self.attempts, self.last_error)
            self._notify("still_down", attempt=self.attempts, error=self.last_error,
                         retry_in=self._wait, pending=len(self.pending))
            return False
        down_for = now - self.down_since if self.down_since else timedelta(0)
        self.status, self.down_since, self.next_retry_at, self.last_error = "connected", None, None, ""
        logger.warning("MongoDB reconnected after %s; saved %d queued writes", down_for, saved)
        self._notify("restored", down_for=down_for, saved=saved, dropped=self.dropped)
        return True

    def flush(self) -> int:
        """Save queued writes in order. Stops (and raises) at the first connection error."""
        saved = 0
        while self.pending:
            op = self.pending[0]
            try:
                with pymongo.timeout(self.op_timeout):
                    op.fn(*op.args, **op.kwargs)
            except DuplicateKeyError:
                pass  # it was saved before the connection dropped
            except OUTAGE_ERRORS:
                raise
            except Exception as exc:  # a bad record must not block the others
                logger.error("Dropping queued %s.%s write: %s", op.repo, op.method, short_error(exc))
            self.pending.pop(0)
            saved += 1
        return saved

    def save_unsent(self, path: Path) -> int:
        """At shutdown: write still-queued writes to a JSON-lines file so they are not lost."""
        if not self.pending:
            return 0
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            for op in self.pending:
                fh.write(json.dumps(op.describe(), default=str) + "\n")
        return len(self.pending)

    # ------------------------------------------------------------ wrapping

    def wrap(self, repos: Any) -> Any:
        """Return a copy of a Repositories object whose repositories go through this guard."""
        from dataclasses import fields, replace

        wrapped = {f.name: GuardedRepository(f.name, getattr(repos, f.name), self)
                   for f in fields(repos) if f.name != "guard"}
        return replace(repos, guard=self, **wrapped)


class GuardedRepository:
    """Looks like the repository it wraps; every method call goes through DbGuard."""

    def __init__(self, name: str, repo: Any, guard: DbGuard) -> None:
        self._name = name
        self._repo = repo
        self._guard = guard

    @property
    def raw(self) -> Any:
        return self._repo

    def __getattr__(self, attr: str) -> Any:
        value = getattr(self._repo, attr)
        if attr.startswith("_") or not callable(value):
            return value

        @functools.wraps(value)
        def guarded(*args: Any, **kwargs: Any) -> Any:
            return self._guard.call(self._name, attr, value, args, kwargs)

        return guarded


def wait_for_database(
    ping: Callable[[], Any],
    clock: Callable[[], datetime],
    sleep: Callable[[float], None],
    say: Callable[[str], Any],
    until: datetime,
    waits: tuple[float, float] = (5.0, 60.0),
) -> bool:
    """At start-up: try MongoDB until it answers or `until` passes. Returns True
    when connected. (Without MongoDB we can't know today's open positions, so
    the trader does not start trading without it.) Ctrl+C works while waiting."""
    wait, attempt = waits[0], 0
    while True:
        attempt += 1
        try:
            with pymongo.timeout(10.0):
                ping()
            if attempt > 1:
                say(f"MongoDB connected (attempt {attempt}).")
            return True
        except Exception as exc:
            now = ensure_utc(clock())
            if now + timedelta(seconds=wait) >= ensure_utc(until):
                say(f"WARNING: MongoDB still unavailable ({short_error(exc)}). Giving up.")
                return False
            say(f"WARNING: MongoDB unavailable ({short_error(exc)}). "
                f"Retrying in {int(wait)}s (attempt {attempt}); press Ctrl+C to stop.")
        end = ensure_utc(clock()) + timedelta(seconds=wait)
        while ensure_utc(clock()) < end:  # 1-second steps so Ctrl+C is responsive
            sleep(min(1.0, (end - ensure_utc(clock())).total_seconds()))
        wait = min(wait * 2, waits[1])
