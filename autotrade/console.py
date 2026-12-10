"""Console output that can never freeze the trader (10 Dec 2026 fix).

The problem: in a Windows console window, a mouse click (or a key while text is
selected) switches on "QuickEdit / selection mode". While it is on, Windows
stops the program the next time it writes to the window: print() simply does
not return. Every thread that prints or logs a warning to the screen then hangs,
including the main loop, until someone presses Esc or Enter in that window.

Two fixes, both installed at start-up by install_nonblocking_console():

1. disable_quickedit(): switch QuickEdit mode OFF for this console window
   (Windows only; elsewhere it does nothing). Selecting text with the mouse
   no longer pauses the trader. (Right-click > Mark still works if you need it.)
2. NonBlockingStream: sys.stdout and sys.stderr are replaced by a small queue.
   print() only puts the text in the queue and returns at once; a background
   thread writes it to the window. If the window is blocked anyway, the queue
   fills up and new lines are DROPPED (counted) instead of blocking trading.
   The log file is written separately and is never affected.
"""

from __future__ import annotations

import ctypes
import logging
import queue
import sys
import threading
from typing import Any, TextIO

logger = logging.getLogger(__name__)

QUEUE_LINES = 5_000
STD_INPUT_HANDLE = -10
ENABLE_QUICK_EDIT_MODE = 0x0040
ENABLE_EXTENDED_FLAGS = 0x0080


class NonBlockingStream:
    """A text stream whose write() never blocks (queue + writer thread)."""

    def __init__(self, target: TextIO, max_items: int = QUEUE_LINES, name: str = "console-writer") -> None:
        self.target = target
        self._queue: queue.Queue[str | None] = queue.Queue(maxsize=max_items)
        self.dropped = 0
        self.encoding = getattr(target, "encoding", "utf-8") or "utf-8"
        self.errors = getattr(target, "errors", "replace")
        self._thread = threading.Thread(target=self._run, name=name, daemon=True)
        self._thread.start()

    # ---- the TextIO bits print() and logging use
    def write(self, text: str) -> int:
        if not text:
            return 0
        try:
            self._queue.put_nowait(text)
        except queue.Full:
            self.dropped += 1
        return len(text)

    def flush(self) -> None:  # never waits for the window
        return None

    def isatty(self) -> bool:
        try:
            return bool(self.target.isatty())
        except Exception:  # noqa: BLE001
            return False

    def fileno(self) -> int:
        return self.target.fileno()

    def reconfigure(self, **kwargs: Any) -> None:
        reconfigure = getattr(self.target, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(**kwargs)

    @property
    def pending(self) -> int:
        return self._queue.qsize()

    def drain(self, timeout: float = 2.0) -> bool:
        """Wait (at most `timeout` s) until queued text was written. True if all written."""
        done = threading.Event()
        self._marker = done  # set by the writer thread when it reaches the marker below
        try:
            self._queue.put(None, timeout=timeout)
        except queue.Full:
            return False
        return done.wait(timeout)

    # ---- writer thread
    def _run(self) -> None:
        while True:
            text = self._queue.get()
            if text is None:
                marker = getattr(self, "_marker", None)
                if marker is not None:
                    marker.set()
                continue
            try:
                self.target.write(text)
                if text.endswith("\n") or self._queue.empty():
                    self.target.flush()
            except Exception:  # noqa: BLE001 - a broken window must never stop trading
                self.dropped += 1


def disable_quickedit(kernel32: Any = None) -> bool:
    """Turn off QuickEdit mode of this program's console window (Windows only).
    Returns True if it was changed. Never raises. (`kernel32`: tests pass a fake.)"""
    if sys.platform != "win32":
        return False
    try:
        kernel32 = kernel32 or ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.GetStdHandle(STD_INPUT_HANDLE)
        mode = ctypes.c_uint32()
        if not handle or not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False  # no console (e.g. output redirected, or run by a service)
        new_mode = (mode.value & ~ENABLE_QUICK_EDIT_MODE) | ENABLE_EXTENDED_FLAGS
        if new_mode == mode.value:
            return False
        return bool(kernel32.SetConsoleMode(handle, new_mode))
    except Exception as exc:  # noqa: BLE001
        logger.debug("Could not change the console mode: %s", exc)
        return False


def install_nonblocking_console() -> tuple[bool, NonBlockingStream | None, NonBlockingStream | None]:
    """QuickEdit off + non-blocking stdout/stderr. Call BEFORE logging is set up,
    so the logging screen handler writes to the non-blocking stream too.
    Returns (quickedit_disabled, stdout, stderr)."""
    quickedit_off = disable_quickedit()
    out = err = None
    if not isinstance(sys.stdout, NonBlockingStream) and sys.stdout is not None:
        out = NonBlockingStream(sys.stdout, name="console-stdout")
        sys.stdout = out  # type: ignore[assignment]
    if not isinstance(sys.stderr, NonBlockingStream) and sys.stderr is not None:
        err = NonBlockingStream(sys.stderr, name="console-stderr")
        sys.stderr = err  # type: ignore[assignment]
    return quickedit_off, out, err


def restore_console(out: NonBlockingStream | None, err: NonBlockingStream | None,
                    timeout: float = 3.0) -> None:
    """Write what is still queued (at most `timeout` s each) and put the original
    streams back (used when the trader stops, and by tests)."""
    for stream, name in ((out, "stdout"), (err, "stderr")):
        if stream is None:
            continue
        stream.drain(timeout)
        if getattr(sys, name) is stream:
            setattr(sys, name, stream.target)
