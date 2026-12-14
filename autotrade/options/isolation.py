"""Keeps the equity track safe from the options track.

The live loop calls IsolatedTrack.on_messages() and .step(). Every exception
from inside the options track is caught here, logged (full details in the
log file, redacted), shown as one warning line on screen at most once a
minute, and NEVER passed on to the equity loop.

* A safety error (LiveTradingDisabledError, which includes an options
  ORDER LOCK violation) switches the options track off for the rest of the
  day at once.
* After `max_errors` errors in a row the options track is also switched off.
  The options_c3 EXPERIMENT uses max_errors=1: ANY error switches it off for
  the day (remembered in system_state, so a restart today keeps it off). Each
  options track has its OWN IsolatedTrack, so options_c3 going off never
  affects options_c or equity.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from autotrade.engine.reporter import EventReporter
from autotrade.errors import LiveTradingDisabledError
from autotrade.log_redaction import short_error
from autotrade.timeutils import ensure_utc, ist_today, utc_now

logger = logging.getLogger(__name__)

WARN_EVERY = timedelta(minutes=1)


class IsolatedTrack:
    def __init__(self, track: Any, reporter: EventReporter, max_errors: int = 20,
                 label: str = "OPTIONS", system_state: Any = None, disabled_key: str | None = None,
                 close_on_disable: bool = False) -> None:
        self.track = track
        self.reporter = reporter
        self.max_errors = max_errors
        self.label = label  # shown in warnings, e.g. "OPTIONS-C3"
        self.system_state = system_state  # where "switched off today" is remembered (optional)
        self.disabled_key = disabled_key
        # options_c3: when switched off, close its open paper position at the last known price
        # (otherwise it would stay open, unmanaged, because it stays off for the rest of the day).
        self.close_on_disable = close_on_disable
        self.name = getattr(track, "name", "side_track")
        self.disabled_reason: str | None = None
        self.errors_in_a_row = 0
        self.errors_total = 0
        self._last_warning: datetime | None = None

    def on_messages(self, messages: list[dict[str, Any]], now: datetime) -> None:
        self._run("on_messages", now, messages, now)

    def step(self, now: datetime) -> None:
        self._run("step", now, now)

    def exit_step(self, now: datetime) -> None:
        """Exit checks only (called by the tick thread)."""
        if hasattr(self.track, "exit_step"):
            self._run("exit_step", now, now)

    def held_key(self) -> tuple[str, str] | None:
        """(exchange, token) of the held option (REST fallback), None if none or switched off."""
        if self.disabled_reason is not None:
            return None
        try:
            return self.track.held_key()
        except Exception:  # noqa: BLE001 - asking must never raise into the tick thread
            return None

    def on_rest_price(self, token: str, price: float, at: datetime) -> None:
        """A REST price of the held option while the websocket is down (errors isolated)."""
        self._run("on_rest_price", at, token, price, at)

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
            self._disable(f"safety error: {short_error(exc)}", now)
        except Exception as exc:
            self.errors_in_a_row += 1
            self.errors_total += 1
            logger.error("%s error in %s", self.name, method, exc_info=True)
            now = ensure_utc(now)
            if self._last_warning is None or now - self._last_warning >= WARN_EVERY:
                self._last_warning = now
                self._say(f"{self.label} track error ({short_error(exc)}); equity track continues normally.")
            if self.errors_in_a_row >= self.max_errors:
                self._disable(f"{self.errors_in_a_row} error{'s' if self.errors_in_a_row > 1 else ''} "
                              f"in a row", now)

    def _disable(self, reason: str, now: datetime | None = None) -> None:
        self.disabled_reason = reason
        if self.system_state is not None and self.disabled_key:
            try:
                self.system_state.set(self.disabled_key, {
                    "trade_date": ist_today(now).isoformat(), "reason": reason})
            except Exception:  # remembering it is a bonus; never raise from here
                logger.warning("%s: could not save the switched-off state", self.label)
        held = None
        try:
            pos = self.track.executor.position
            held = pos.contract.trading_symbol if pos is not None else None
        except Exception:
            pass
        extra = (f" The open options paper position {held} is no longer managed; it is closed "
                 f"automatically on the next start.") if held else ""
        if held and self.close_on_disable:
            try:
                self.track.close_now(ensure_utc(now) if now else utc_now(), "TRACK_DISABLED")
                extra = f" Its open paper position {held} was closed at the last known price."
            except Exception:
                logger.error("%s: could not close %s after switching off", self.label, held, exc_info=True)
        others = "Equity track continues." if self.label == "OPTIONS" else \
            "Equity and the other options track continue."
        self._say(f"{self.label} track switched OFF for today: {reason}. {others}{extra}")

    def _say(self, text: str) -> None:
        try:
            self.reporter.warning(text)
        except Exception:  # pragma: no cover - reporting must never raise either
            logger.error("Could not report: %s", text)
