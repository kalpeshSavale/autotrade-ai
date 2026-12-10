"""Only ONE paper trader may run at a time (10 Dec 2026 fix).

A second copy would trade the same paper account twice, double the Angel One
history requests (rate limit!) and fight over MongoDB records. So the trader
takes an operating-system lock on logs\\paper_trader.lock at start-up:

* the lock is released automatically when the process ends, even after a crash
  or when its window is closed, so a stale file never blocks a new start;
* a second start finds the lock taken, prints
  "The paper trader is already running (PID 1234)." and exits with code 3
  (ALREADY_RUNNING_EXIT_CODE); the daily start script does not restart it then.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path
from typing import IO

ALREADY_RUNNING_EXIT_CODE = 3
DEFAULT_LOCK_FILE = Path("logs") / "paper_trader.lock"
_LOCK_OFFSET = 4096  # we lock a byte far after the PID text, so others can still read the PID


class AlreadyRunningError(RuntimeError):
    def __init__(self, pid: int | None) -> None:
        self.pid = pid
        super().__init__(f"The paper trader is already running (PID {pid if pid else 'unknown'}).")


class SingleInstanceLock:
    def __init__(self, path: Path = DEFAULT_LOCK_FILE) -> None:
        self.path = Path(path)
        self._handle: IO[str] | None = None

    @property
    def held(self) -> bool:
        return self._handle is not None

    def acquire(self, retries: int = 0, wait: float = 0.2) -> None:
        """Take the lock or raise AlreadyRunningError (with the other PID if known).

        retries: try again this many times (`wait` seconds apart) first, so a quick
        "is it running?" look by the control panel can never block a real start."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(self.path, "a+", encoding="ascii")  # noqa: SIM115 - kept open while running
        locked = _try_lock(handle)
        for _ in range(retries):
            if locked:
                break
            time.sleep(wait)
            locked = _try_lock(handle)
        if not locked:
            handle.close()
            raise AlreadyRunningError(read_pid(self.path))
        handle.seek(0)
        handle.truncate()
        handle.write(f"{os.getpid()}\n")
        handle.flush()
        self._handle = handle

    def release(self) -> None:
        handle, self._handle = self._handle, None
        if handle is None:
            return
        try:
            _unlock(handle)
        finally:
            handle.close()

    def __enter__(self) -> "SingleInstanceLock":
        self.acquire()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.release()


def read_pid(path: Path = DEFAULT_LOCK_FILE) -> int | None:
    try:
        text = Path(path).read_text(encoding="ascii", errors="ignore").strip().splitlines()
        return int(text[0]) if text else None
    except (OSError, ValueError, IndexError):
        return None


def is_running(path: Path = DEFAULT_LOCK_FILE) -> int | None:
    """PID of a running trader (lock taken), or None if none is running.

    Only LOOKS: the lock is taken for a moment and released, the PID file is not
    changed (used by the control panel every few seconds)."""
    path = Path(path)
    if not path.exists():
        return None
    try:
        handle = open(path, "a+", encoding="ascii")  # noqa: SIM115
    except OSError:
        return None
    try:
        if not _try_lock(handle):
            return read_pid(path) or -1
        _unlock(handle)
        return None
    finally:
        handle.close()


if sys.platform == "win32":
    import msvcrt

    def _try_lock(handle: IO[str]) -> bool:
        try:
            handle.seek(_LOCK_OFFSET)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False

    def _unlock(handle: IO[str]) -> None:
        try:
            handle.seek(_LOCK_OFFSET)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
else:  # Linux server (systemd) and other POSIX systems
    import fcntl

    def _try_lock(handle: IO[str]) -> bool:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False

    def _unlock(handle: IO[str]) -> None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
