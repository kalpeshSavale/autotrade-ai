"""Telegram alerts for a price feed outage (14 Dec 2026 fix).

* "PROBLEM: Price feed DOWN" when no live price has arrived for 60 s, and
  "PROBLEM (still going on)" every 10 minutes after that. Each one first runs
  the network diagnosis (DNS + TCP test of the feed host) in a background
  thread and includes its verdict, e.g. "network OK / feed host unreachable".
* "Price feed BACK" with the downtime, when prices arrive again.
* "New entries allowed again" after 2 minutes of healthy prices.
* A line when the trader logs in again for a new feed token (10 minutes), and
  when it exits to be restarted (30 minutes).
Nothing here can raise into the trader.
"""

from __future__ import annotations

import logging
import threading
from datetime import datetime
from typing import Any, Callable

from autotrade.broker.feed_diagnostics import FeedDiagnosis, diagnose
from autotrade.engine.feed_health import format_duration
from autotrade.engine.market_hours import ist_clock
from autotrade.log_redaction import redact_text

logger = logging.getLogger(__name__)


class FeedAlerts:
    def __init__(self, alerts: Any, run_diagnosis: Callable[[], FeedDiagnosis] = diagnose,
                 background: bool = True) -> None:
        self.alerts = alerts  # AlertManager
        self.run_diagnosis = run_diagnosis
        self.background = background
        self.diagnoses = 0
        self.last_diagnosis: FeedDiagnosis | None = None
        self._busy = threading.Lock()

    def down(self, now: datetime, since: datetime, outage_seconds: float, first: bool) -> None:
        """Diagnose (in the background) and send the DOWN alert with the verdict."""
        if not self._busy.acquire(blocking=False):
            return  # the previous diagnosis is still running
        args = (now, since, outage_seconds, first)
        if not self.background:
            self._diagnose_and_send(*args)
            return
        threading.Thread(target=self._diagnose_and_send, args=args, name="feed-diagnosis",
                         daemon=True).start()

    def _diagnose_and_send(self, now: datetime, since: datetime, outage_seconds: float, first: bool) -> None:
        try:
            try:
                result: FeedDiagnosis | None = self.run_diagnosis()
                self.diagnoses += 1
                self.last_diagnosis = result
                verdict = result.verdict if result else "unknown"
                details = result.lines()[1:] if result else []
            except Exception as exc:  # noqa: BLE001
                logger.warning("Feed diagnosis failed: %s", exc)
                result, verdict, details = None, f"diagnosis failed ({type(exc).__name__})", []
            title = "PROBLEM: Price feed DOWN" if first else "PROBLEM (still going on): Price feed DOWN"
            self.alerts.send(title, [
                f"No live prices for {format_duration(outage_seconds)} (since {ist_clock(since, seconds=True)} IST).",
                f"Network check: {verdict}",
                *details,
                "NEW ENTRIES BLOCKED on all tracks (FEED_DOWN).",
                "Open paper positions are checked with REST prices every 5 s.",
                "Fresh login + new feed token after 10 min; the trader restarts itself after 30 min."], at=now)
        except Exception as exc:  # noqa: BLE001 - alerts must never disturb trading
            logger.warning("Feed DOWN alert failed: %s", exc)
        finally:
            self._busy.release()

    def back(self, now: datetime, downtime_seconds: float, today_seconds: float) -> None:
        self._send("Price feed BACK", [
            f"Live prices are arriving again after {format_duration(downtime_seconds)} of downtime.",
            f"Feed downtime today: {format_duration(today_seconds)}.",
            "New entries stay blocked until prices have been healthy for 2 minutes."], now)

    def resumed(self, now: datetime) -> None:
        self._send("Price feed healthy: new entries allowed again",
                   ["Live prices have been arriving for 2 minutes."], now)

    def relogin(self, now: datetime, error: str | None) -> None:
        line = ("Fresh login, new feed token and new socket: login OK, connecting."
                if error is None else f"Fresh login FAILED ({redact_text(error)}); new socket with the old token.")
        self._send("Price feed still down after 10 min", [line], now)

    def exiting(self, now: datetime, outage_seconds: float) -> None:
        self._send("Trader EXITING to restart (price feed down)", [
            f"No live prices for {format_duration(outage_seconds)}.",
            "The supervisor starts it again in about a minute; open paper positions are reloaded "
            "from MongoDB and new entries stay blocked until prices are healthy."], now)

    def _send(self, title: str, lines: list[str], now: datetime) -> None:
        try:
            self.alerts.send(title, lines, at=now)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Feed alert failed: %s", exc)
