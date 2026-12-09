"""Keeps the equity track safe from the options track.

The live loop calls IsolatedTrack.on_messages() and .step(). Every exception
from inside the options track is caught here, logged (full details in the
log file, redacted), shown as one warning line on screen at most once a
minute, and NEVER passed on to the equity loop.

* A safety error (LiveTradingDisabledError, which includes an options
  ORDER LOCK violation) switches the options track off for the rest of the
  day at once.
* After `max_errors` errors in a row the options track is also switched off.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from autotrade.engine.reporter import EventReporter
from autotrade.errors import LiveTradingDisabledError
from autotrade.log_redaction import short_error
from autotrade.timeutils import ensure_utc

logger = logging.getLogger(__name__)

WARN_EVERY = timedelta(minutes=1)


class IsolatedTrack:
    def __init__(self, track: Any, reporter: EventReporter, max_errors: int = 20) -> None:
        self.track = track
        self.reporter = reporter
        self.max_errors = max_errors
        self.name = getattr(track, "name", "side_track")
        self.disabled_reason: str | None = None
        self.errors_in_a_row = 0
        self.errors_total = 0
        self._last_warning: datetime | None = None

    def on_messages(self, messages: list[dict[str, Any]], now: datetime) -> None:
        self._run("on_messages", now, messages, now)

    def step(self, now: datetime) -> None:
        self._run("step", now, now)

    def status(self) -> dict[str, Any]:
        info: dict[str, Any] = {"enabled": self.disabled_reason is None, "errors": self.errors_total}
        if self.disabled_reason:
            info["disabled_reason"] = self.disabled_reason
        try:
            info.update(self.track.status())
        except Exception as exc:
            info["status_error"] = short_error(exc)
        return info

    def _run(self, method: str, now: datetime, *args: Any) -> None:
        if self.disabled_reason is not None:
            return
        try:
            getattr(self.track, method)(*args)
            self.errors_in_a_row = 0
        except LiveTradingDisabledError as exc:
            logger.error("%s safety error in %s", self.name, method, exc_info=True)
            self._disable(f"safety error: {short_error(exc)}")
        except Exception as exc:
            self.errors_in_a_row += 1
            self.errors_total += 1
            logger.error("%s error in %s", self.name, method, exc_info=True)
            now = ensure_utc(now)
            if self._last_warning is None or now - self._last_warning >= WARN_EVERY:
                self._last_warning = now
                self._say(f"OPTIONS track error ({short_error(exc)}); equity track continues normally.")
            if self.errors_in_a_row >= self.max_errors:
                self._disable(f"{self.errors_in_a_row} errors in a row")

    def _disable(self, reason: str) -> None:
        self.disabled_reason = reason
        held = None
        try:
            pos = self.track.executor.position
            held = pos.contract.trading_symbol if pos is not None else None
        except Exception:
            pass
        extra = (f" The open options paper position {held} is no longer managed; it is closed "
                 f"automatically on the next start.") if held else ""
        self._say(f"OPTIONS track switched OFF for today: {reason}. Equity track continues.{extra}")

    def _say(self, text: str) -> None:
        try:
            self.reporter.warning(text)
        except Exception:  # pragma: no cover - reporting must never raise either
            logger.error("Could not report: %s", text)
