"""Graceful stop for the paper trader: a "stop flag" file (and SIGTERM).

The control panel (or anyone) asks the bot to stop by creating
logs/stop_requested.flag. The trader looks for it every few seconds; when it
appears the trader stops CLEANLY: it leaves the main loop, saves its run
record, prints/sends the final report and exits with code 0 (so neither the
daily start script nor systemd restarts it). Open paper positions stay in
MongoDB and are picked up again at the next start the same day.

`systemctl stop autotrade-bot` sends SIGTERM; the trader treats that exactly
like the stop flag (install_stop_signals).

A new start clears an OLD flag (older than STALE_AFTER) first, so yesterday's
stop never blocks today; a fresh one (Stop pressed while the bot was still
starting) is respected. The trader removes the flag when it has stopped.
"""

from __future__ import annotations

import json
import signal
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Iterator

from autotrade.timeutils import utc_now

STOP_FLAG_NAME = "stop_requested.flag"
DEFAULT_CHECK_EVERY = 2.0  # seconds between two looks at the flag file
STALE_AFTER = timedelta(minutes=15)  # an older stop request is ignored at start-up


class StopRequested(Exception):
    """Raised inside the trader's start-up phases when a stop was requested."""


class StopFlag:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def request(self, by: str = "control panel", reason: str = "") -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps({"requested_at": utc_now().isoformat(), "by": by,
                                         "reason": reason}), encoding="utf-8")

    def clear(self) -> None:
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass

    def clear_if_stale(self, now: datetime | None = None, stale_after: timedelta = STALE_AFTER) -> bool:
        """Remove the flag if it is older than `stale_after` (or unreadable). True if removed."""
        info = self.info()
        if info is None:
            return False
        try:
            requested = datetime.fromisoformat(str(info["requested_at"]))
            fresh = (now or utc_now()) - requested < stale_after
        except (KeyError, TypeError, ValueError):
            fresh = False
        if fresh:
            return False
        self.clear()
        return True

    def is_requested(self) -> bool:
        return self.path.exists()

    def info(self) -> dict[str, Any] | None:
        if not self.path.exists():
            return None
        try:
            data = json.loads(self.path.read_text(encoding="utf-8") or "{}")
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}


class StopWatcher:
    """should_stop() for the trader's loops: True once the flag exists or SIGTERM came.

    The file is looked at no more than every `check_every` seconds (cheap)."""

    def __init__(self, flag: StopFlag, check_every: float = DEFAULT_CHECK_EVERY,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.flag = flag
        self.check_every = check_every
        self.clock = clock
        self.event = threading.Event()
        self.reason = ""
        self._next_check = 0.0

    def request(self, reason: str) -> None:
        self.reason = self.reason or reason
        self.event.set()

    def should_stop(self) -> bool:
        if self.event.is_set():
            return True
        now = self.clock()
        if now >= self._next_check:
            self._next_check = now + self.check_every
            if self.flag.is_requested():
                info = self.flag.info() or {}
                self.request(f"stop requested ({info.get('by') or 'stop flag'})")
        return self.event.is_set()

    def raise_if_stopped(self) -> None:
        if self.should_stop():
            raise StopRequested(self.reason or "stop requested")


@contextmanager
def install_stop_signals(watcher: StopWatcher) -> Iterator[None]:
    """SIGTERM (systemctl stop) -> graceful stop. The old handler is restored afterwards.
    Does nothing outside the main thread (Python only allows handlers there)."""
    if threading.current_thread() is not threading.main_thread() or not hasattr(signal, "SIGTERM"):
        yield
        return
    previous = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGTERM, lambda *_: watcher.request("stop requested (SIGTERM / systemctl stop)"))
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)
