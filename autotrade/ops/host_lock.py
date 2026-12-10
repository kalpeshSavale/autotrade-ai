"""Only ONE MACHINE may run the paper trader on a MongoDB database at a time.

The local lock (autotrade/single_instance.py) stops two traders on the SAME
computer. This lock stops two DIFFERENT computers (for example the laptop and
the server) from trading the same paper account in the same database.

How it works:
* One record in the MongoDB collection "active_host" (_id "paper_trader") says
  which machine runs the trader: host name, PID, start time, last heartbeat and
  an expiry time (heartbeat + about 2 minutes).
* At start-up the trader claims the record in ONE atomic MongoDB update. This
  works only if the record is free, expired, or already belongs to this host
  name (a restart on the same machine; the local lock guards that case).
* While running, a background thread renews the heartbeat every 30 seconds.
  If the record was taken over by another machine (for example after a long
  MongoDB outage let it expire), the trader is told to stop: never two at once.
* On a clean stop the record is deleted. After a crash it simply expires.

A second machine that finds the lock taken refuses to start with a clear message
(and a Telegram alert, sent by the runner) and exits with code 3 (no restart).
"""

from __future__ import annotations

import logging
import os
import socket
import threading
from datetime import datetime, timedelta
from typing import Any, Callable

from pymongo.errors import DuplicateKeyError

from autotrade.log_redaction import short_error
from autotrade.timeutils import utc_now

logger = logging.getLogger(__name__)

COLLECTION = "active_host"
LOCK_ID = "paper_trader"
DEFAULT_TTL = timedelta(minutes=2)
DEFAULT_HEARTBEAT_SECONDS = 30.0


class ActiveHostError(RuntimeError):
    """Another machine runs the trader on this database (message is safe to show)."""

    def __init__(self, host: str, pid: Any, heartbeat_at: datetime | None, expires_at: datetime | None) -> None:
        self.host, self.pid, self.heartbeat_at, self.expires_at = host, pid, heartbeat_at, expires_at
        beat = heartbeat_at.strftime("%H:%M:%S UTC") if isinstance(heartbeat_at, datetime) else "unknown"
        until = expires_at.strftime("%H:%M:%S UTC") if isinstance(expires_at, datetime) else "unknown"
        super().__init__(
            f"Another machine is already running the paper trader on this database: host '{host}' "
            f"(PID {pid}), last heartbeat {beat}. Not starting here. Stop it there first; "
            f"if that machine is really off, its lock expires at {until}.")


def this_host() -> str:
    return socket.gethostname() or "unknown-host"


class HostLock:
    def __init__(self, db: Any, host: str | None = None, pid: int | None = None,
                 ttl: timedelta = DEFAULT_TTL, clock: Callable[[], datetime] | None = None) -> None:
        self.collection = db[COLLECTION]
        self.host = host or this_host()
        self.pid = int(pid if pid is not None else os.getpid())
        self.ttl = ttl
        self.clock = clock or (lambda: utc_now())
        self.held = False
        self.lost = False
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # ------------------------------------------------------------ claim / renew / release
    def acquire(self) -> None:
        """Claim the lock or raise ActiveHostError (one atomic MongoDB update)."""
        now = self.clock()
        mine_or_free = {"_id": LOCK_ID, "$or": [{"expires_at": {"$lt": now}}, {"host": self.host}]}
        update = {"$set": {"host": self.host, "pid": self.pid, "started_at": now,
                           "heartbeat_at": now, "expires_at": now + self.ttl}}
        try:
            self.collection.find_one_and_update(mine_or_free, update, upsert=True)
        except DuplicateKeyError:
            # The record exists but did not match: another live host holds it.
            other = self.collection.find_one({"_id": LOCK_ID}) or {}
            raise ActiveHostError(str(other.get("host", "unknown")), other.get("pid", "?"),
                                  other.get("heartbeat_at"), other.get("expires_at")) from None
        self.held, self.lost = True, False

    def heartbeat(self) -> bool:
        """Renew the expiry. False if the lock now belongs to someone else."""
        now = self.clock()
        result = self.collection.update_one({"_id": LOCK_ID, "host": self.host, "pid": self.pid},
                                            {"$set": {"heartbeat_at": now, "expires_at": now + self.ttl}})
        if result.matched_count == 0:
            self.held, self.lost = False, True
        return not self.lost

    def release(self) -> None:
        self.stop_heartbeat()
        if not self.held:
            return
        try:
            self.collection.delete_one({"_id": LOCK_ID, "host": self.host, "pid": self.pid})
        except Exception as exc:  # noqa: BLE001 - it expires by itself anyway
            logger.warning("Could not release the active-host lock (it expires by itself): %s", short_error(exc))
        self.held = False

    # ------------------------------------------------------------ background heartbeat
    def start_heartbeat(self, on_lost: Callable[[str], None],
                        every: float = DEFAULT_HEARTBEAT_SECONDS) -> None:
        def loop() -> None:
            while not self._stop.wait(every):
                try:
                    if not self.heartbeat():
                        reason = "another machine took over the active-host lock"
                        logger.error("Active-host lock lost: %s", reason)
                        on_lost(reason)
                        return
                except Exception as exc:  # noqa: BLE001 - MongoDB down: try again next time
                    logger.warning("Active-host heartbeat failed (will retry): %s", short_error(exc))

        self._stop.clear()
        self._thread = threading.Thread(target=loop, name="active-host-heartbeat", daemon=True)
        self._thread.start()

    def stop_heartbeat(self) -> None:
        self._stop.set()
        thread, self._thread = self._thread, None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5)


def read_active_host(db: Any) -> dict[str, Any] | None:
    """The current lock record (for the panel / healthcheck), or None."""
    return db[COLLECTION].find_one({"_id": LOCK_ID})
