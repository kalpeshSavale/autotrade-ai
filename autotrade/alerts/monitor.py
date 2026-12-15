"""Watches the running trader and raises Telegram alerts when something changes.

Two parts:
* `AlertMonitor.check(now)` is called by the main loop (about twice a second).
  It only READS values the trader already keeps in memory (no MongoDB or
  internet calls), so it is instant. It looks at:
    - the price feed (down or silent for more than 2 minutes in market hours),
    - the kill switches (manual, equity daily loss, options daily loss),
    - the options track being switched off for the day (options_c and the
      options_c3 experiment, each separately),
    - symbols whose warm-up still fails after several background retries.
* `LoopWatchdog` (the stall monitor) runs in its own thread. If the main loop
  has not called `beat()` for more than 60 seconds, it writes a thread dump to
  logs\\stall_<timestamp>.log, sends "main loop stuck" with the main thread's
  top frame, and blocks new entries ("resolved" when the loop moves again).
Both catch every error: alerts must never disturb trading.
"""

from __future__ import annotations

import faulthandler
import json
import logging
import os
import sys
import threading
import traceback
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from autotrade.alerts.manager import AlertManager
from autotrade.db.models import EQUITY_TRACK, OPTIONS_C2_TRACK, OPTIONS_C3_TRACK, OPTIONS_C4_TRACK, OPTIONS_TRACK
from autotrade.engine.market_hours import market_close_at, market_open_at
from autotrade.timeutils import IST, ensure_utc, utc_now

logger = logging.getLogger(__name__)

FEED_DOWN_AFTER = timedelta(minutes=2)
FEED_SILENT_AFTER = timedelta(seconds=60)  # no ticks for this long counts as "not OK"
LOOP_STUCK_AFTER = timedelta(seconds=60)
# "Warm-up still failing" is only sent when it matters (11 Dec 2026: too noisy):
# at least this many symbols failing at once, OR one symbol failing for this long.
WARMUP_ALERT_SYMBOLS = 5
WARMUP_ALERT_AFTER = timedelta(minutes=15)


class AlertMonitor:
    def __init__(
        self,
        alerts: AlertManager,
        live: Any,
        options: Any = None,
        watchdog: "LoopWatchdog | None" = None,
        options_c3: Any = None,
        options_c2: Any = None,
        options_c4: Any = None,
    ) -> None:
        self.alerts = alerts
        self.live = live  # LiveSession
        self.options = options  # IsolatedTrack (or None)
        self.options_c3 = options_c3  # IsolatedTrack of the no-stop-loss experiment (or None)
        self._c3_disabled_seen = False
        self.options_c2 = options_c2  # IsolatedTrack of options_c2 (ATR stop + trailing target) or None
        self.options_c4 = options_c4  # IsolatedTrack of options_c4 (trend continuation) or None
        self._stop_seen: set[str] = set()  # options_c2 / options_c4: already reported today
        self._disabled_seen: set[str] = set()
        self.watchdog = watchdog
        self._feed_bad_since: datetime | None = None
        self._manual_on = False
        self._equity_loss_on = False
        self._options_stop_seen = False
        self._options_disabled_seen = False

    def __call__(self, now: datetime) -> None:
        self.check(now)

    def check(self, now: datetime) -> None:
        now = ensure_utc(now)
        if self.watchdog is not None:
            self.watchdog.beat(now)
        for part in (self._check_feed, self._check_kill_switches, self._check_options,
                     self._check_warmup):
            try:
                part(now)
            except Exception as exc:  # one broken check must not stop the others
                logger.warning("Alert check %s failed: %s", part.__name__, exc)

    # ------------------------------------------------------------ checks

    def pnl_today(self) -> dict[str, float]:
        pnl = {EQUITY_TRACK: float(self.live.engine.executor.realised_pnl_today)}
        track = getattr(self.options, "track", None)
        if track is not None:
            pnl[OPTIONS_TRACK] = float(track.executor.realised_pnl_today)
        c3 = getattr(self.options_c3, "track", None)
        if c3 is not None:
            pnl[OPTIONS_C3_TRACK] = float(c3.executor.realised_pnl_today)
        c2 = getattr(self.options_c2, "track", None)
        if c2 is not None:
            pnl[OPTIONS_C2_TRACK] = float(c2.executor.realised_pnl_today)
        c4 = getattr(self.options_c4, "track", None)
        if c4 is not None:
            pnl[OPTIONS_C4_TRACK] = float(c4.executor.realised_pnl_today)
        return pnl

    def executors(self) -> dict[str, Any]:
        """track -> its paper executor (in-memory trades for the summary when MongoDB is down)."""
        found: dict[str, Any] = {EQUITY_TRACK: self.live.engine.executor}
        for track, side in ((OPTIONS_TRACK, self.options), (OPTIONS_C2_TRACK, self.options_c2),
                            (OPTIONS_C3_TRACK, self.options_c3), (OPTIONS_C4_TRACK, self.options_c4)):
            inner = getattr(side, "track", None)
            if inner is not None:
                found[track] = inner.executor
        return found

    def _check_feed(self, now: datetime) -> None:
        if getattr(self.live, "feed_health", None) is not None:
            return  # FeedHealth + FeedAlerts send the feed alerts (with a network diagnosis)
        market_open, market_close = market_open_at(now), market_close_at(now)
        if not (market_open <= now < market_close):
            self._feed_bad_since = None
            return
        feed = self.live.feed
        last = self.live.last_message_at
        ok = bool(feed.alive) and last is not None and now - ensure_utc(last) <= FEED_SILENT_AFTER
        if ok:
            self._feed_bad_since = None
            self.alerts.resolved("feed", ["Live prices are arriving again."])
            return
        if self._feed_bad_since is None:
            # Counted from the last tick (or the open) so a silent start is caught too.
            start = ensure_utc(last) if last is not None else now
            self._feed_bad_since = max(start, market_open)
        down_for = now - self._feed_bad_since
        if down_for >= FEED_DOWN_AFTER:
            state = "disconnected" if not feed.alive else "connected but silent"
            self.alerts.problem("feed", "Price feed DOWN", [
                f"No live prices for {int(down_for.total_seconds() // 60)} minutes (feed {state}).",
                "The trader keeps reconnecting by itself. Open paper positions cannot be "
                "checked against live prices while this lasts."])

    def _check_kill_switches(self, now: datetime) -> None:
        manual, equity_loss = self.live.engine.executor.risk.kill_switch_flags(now)
        if manual and not self._manual_on:
            self.alerts.kill_switch("manual", "System", self.pnl_today(),
                                    "Both tracks: no new entries; open paper positions are closed.")
        elif not manual and self._manual_on:
            self.alerts.kill_switch_off()
        self._manual_on = manual
        if equity_loss and not self._equity_loss_on:
            self.alerts.kill_switch("daily loss limit", EQUITY_TRACK,
                                    {EQUITY_TRACK: self.pnl_today()[EQUITY_TRACK]},
                                    "Equity track stopped for the rest of the day.")
        self._equity_loss_on = equity_loss

    def _check_options(self, now: datetime) -> None:
        self._check_auto_stop_track(OPTIONS_C2_TRACK, "Options C2", self.options_c2)
        self._check_auto_stop_track(OPTIONS_C4_TRACK, "Options C4", self.options_c4)
        c3_disabled = getattr(self.options_c3, "disabled_reason", None)
        if c3_disabled and not self._c3_disabled_seen:  # options_c3 has no daily limit to watch
            self._c3_disabled_seen = True
            self.alerts.options_disabled(c3_disabled, OPTIONS_C3_TRACK)
        if self.options is None:
            return
        track = getattr(self.options, "track", None)
        stopped = getattr(track, "stopped_reason", None)
        if stopped and not self._options_stop_seen:
            self._options_stop_seen = True
            self.alerts.kill_switch("daily loss limit", OPTIONS_TRACK,
                                    {OPTIONS_TRACK: self.pnl_today().get(OPTIONS_TRACK, 0.0)},
                                    f"Options track stopped for the rest of the day ({stopped}).")
        disabled = getattr(self.options, "disabled_reason", None)
        if disabled and not self._options_disabled_seen:
            self._options_disabled_seen = True
            self.alerts.options_disabled(disabled)

    def _check_auto_stop_track(self, name: str, title: str, side: Any) -> None:
        """options_c2 / options_c4: own daily max loss, and "switched off for today" after an error."""
        if side is None:
            return
        stopped = getattr(getattr(side, "track", None), "stopped_reason", None)
        if stopped and name not in self._stop_seen:
            self._stop_seen.add(name)
            self.alerts.kill_switch("daily loss limit", name, {name: self.pnl_today().get(name, 0.0)},
                                    f"{title} stopped for the rest of the day ({stopped}).")
        disabled = getattr(side, "disabled_reason", None)
        if disabled and name not in self._disabled_seen:
            self._disabled_seen.add(name)
            self.alerts.options_disabled(disabled, name)

    def _check_warmup(self, now: datetime) -> None:
        retrier = getattr(self.live, "warmup_retrier", None)
        if retrier is None:
            return
        since = retrier.failing_since()
        failing = sorted(since)
        long_failing = sorted(s for s, t in since.items() if now - ensure_utc(t) > WARMUP_ALERT_AFTER)
        if len(failing) >= WARMUP_ALERT_SYMBOLS or long_failing:
            shown = ", ".join(failing[:10]) + (f" and {len(failing) - 10} more" if len(failing) > 10 else "")
            minutes = int(WARMUP_ALERT_AFTER.total_seconds() // 60)
            self.alerts.problem("warmup", "Warm-up still failing for some symbols", [
                f"{len(failing)} symbol(s) failing: {shown}",
                f"Failing for more than {minutes} minutes: {', '.join(long_failing)}" if long_failing else "",
                "These symbols are not traded until their history loads. Retries continue."],
                track=EQUITY_TRACK)
        elif failing:
            return  # a few short failures: no message (not even "resolved")
        else:
            self.alerts.resolved("warmup", ["All symbols are warmed up now (or retries ended)."],
                                 track=EQUITY_TRACK)


PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _is_project_file(filename: str) -> bool:
    path = str(Path(filename).resolve())
    return (path.startswith(str(PROJECT_ROOT)) and "site-packages" not in path
            and ".venv" not in path)


def _frame_text(frame: traceback.FrameSummary) -> str:
    return f"{Path(frame.filename).name}:{frame.lineno} in {frame.name}"


class LoopWatchdog:
    """Stall monitor (background thread) for the main loop.

    The main loop calls beat() about twice a second. If it has not done so for
    `stuck_after` (STALL_ALERT_SECONDS, 60 s):
      * every thread's stack is written to logs\\stall_<timestamp>.log (faulthandler),
      * a Telegram alert says where the main thread is stuck (its top frame),
      * `available` turns False: the risk manager then blocks NEW ENTRIES. Exits keep
        running on the tick thread.
    When the loop moves again: "RESOLVED" and entries are allowed again.
    If the stall lasts `exit_after` (STALL_EXIT_MINUTES, 10 min), `on_exit` is called
    (the trader saves what it can and exits with an error, so the daily start script
    restarts it; open paper positions are reloaded from MongoDB)."""

    def __init__(
        self,
        alerts: AlertManager,
        clock: Callable[[], datetime] = utc_now,
        stuck_after: timedelta = LOOP_STUCK_AFTER,
        check_every: float = 5.0,
        dump_dir: Path | None = None,
        main_thread_id: int | None = None,
        exit_after: timedelta | None = None,
        on_exit: Callable[[str], Any] | None = None,
        status_file: Path | None = None,
    ) -> None:
        self.alerts = alerts
        # logs/loop_status.json, read by the control panel (main-loop / stall state).
        self.status_file = status_file
        self.clock = clock
        self.stuck_after = stuck_after
        self.check_every = check_every
        self.dump_dir = dump_dir
        self.main_thread_id = main_thread_id if main_thread_id is not None else threading.main_thread().ident
        self.exit_after = exit_after
        self.on_exit = on_exit
        self.last_beat: datetime | None = None
        self.stalled = False
        self.last_dump: Path | None = None
        self.last_top_frame: str = ""
        self._exit_called = False
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def beat(self, now: datetime | None = None) -> None:
        self.last_beat = ensure_utc(now or self.clock())

    @property
    def available(self) -> bool:
        """False while the main loop is stalled (new entries blocked)."""
        last = self.last_beat
        return last is None or ensure_utc(self.clock()) - last <= self.stuck_after

    def check(self, now: datetime | None = None) -> None:
        last = self.last_beat
        if last is None:
            return
        now = ensure_utc(now or self.clock())
        quiet = now - last
        if quiet > self.stuck_after:
            if not self.stalled:
                self.stalled = True
                self.last_top_frame = self.main_top_frame()
                self.last_dump = self.dump_threads(now)
            seconds = int(quiet.total_seconds())
            self.alerts.problem("main_loop", "Main loop STUCK (no progress)", [
                f"No progress for {seconds // 60}m {seconds % 60}s.",
                f"Main thread is at: {self.last_top_frame or 'unknown'}",
                f"Thread dump: {self.last_dump}" if self.last_dump else "",
                "NEW ENTRIES BLOCKED. Stop-loss/target/time-stop exits keep running on the tick thread."])
            if (self.exit_after is not None and self.on_exit is not None and not self._exit_called
                    and quiet >= self.exit_after):
                self._exit_called = True
                self.on_exit(f"main loop stalled for {seconds // 60} minutes at {self.last_top_frame}")
        else:
            if self.stalled:
                self.stalled = False
            self.alerts.resolved("main_loop", ["The main loop is running again; new entries allowed."])
        self.write_status(now)

    def status(self, now: datetime | None = None, state: str | None = None) -> dict[str, Any]:
        now = ensure_utc(now or self.clock())
        last = self.last_beat
        return {
            "updated_at": now.isoformat(),
            "pid": os.getpid(),
            "state": state or ("stalled" if self.stalled else "running"),
            "last_progress_at": last.isoformat() if last else None,
            "seconds_since_progress": int((now - last).total_seconds()) if last else None,
            "stalled": self.stalled,
            "top_frame": self.last_top_frame if self.stalled else "",
            "dump": str(self.last_dump) if self.stalled and self.last_dump else None,
        }

    def write_status(self, now: datetime | None = None, state: str | None = None) -> None:
        """Write logs/loop_status.json (atomically). Never raises."""
        if self.status_file is None:
            return
        try:
            self.status_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.status_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.status(now, state)), encoding="utf-8")
            os.replace(tmp, self.status_file)
        except Exception as exc:  # noqa: BLE001 - the panel's view must never disturb trading
            logger.debug("Could not write the loop status file: %s", exc)

    def main_top_frame(self) -> str:
        """'file.py:123 in function' of the main thread's innermost frame, plus the
        innermost frame in OUR code if the top is inside Python or a library."""
        frame = sys._current_frames().get(self.main_thread_id)  # noqa: SLF001
        if frame is None:
            return "unknown"
        stack = traceback.extract_stack(frame)
        top = stack[-1]
        text = _frame_text(top)
        ours = next((f for f in reversed(stack) if _is_project_file(f.filename)), None)
        if ours is not None and ours is not top:
            text += f" (in our code: {_frame_text(ours)})"
        return text

    def dump_threads(self, now: datetime) -> Path | None:
        """Write every thread's stack to logs\\stall_<timestamp>.log. Never raises."""
        if self.dump_dir is None:
            return None
        try:
            self.dump_dir.mkdir(parents=True, exist_ok=True)
            path = self.dump_dir / f"stall_{ensure_utc(now).astimezone(IST):%Y%m%d_%H%M%S}.log"
            with path.open("w", encoding="utf-8") as handle:
                handle.write(f"Main loop stalled; last progress at {self.last_beat}; dump at {now}.\n"
                             f"Main thread top frame: {self.last_top_frame}\n\n")
                handle.flush()
                faulthandler.dump_traceback(file=handle, all_threads=True)
            return path
        except Exception as exc:  # noqa: BLE001 - diagnostics must never disturb trading
            logger.warning("Could not write the stall thread dump: %s", exc)
            return None

    def start(self) -> None:
        if self._thread is None:
            self.beat()
            self._thread = threading.Thread(target=self._loop, name="loop-watchdog", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
        self.write_status(state="stopped")

    def _loop(self) -> None:
        while not self._stop.wait(self.check_every):
            try:
                self.check()
            except Exception as exc:  # pragma: no cover - never let the thread die
                logger.warning("Loop watchdog error: %s", exc)
