"""Price feed health: fail closed when live prices stop (14 Dec 2026 fix).

What happened on 14 Dec 2026: from 12:21 IST the SmartAPI websocket could not
connect for more than 30 minutes (WinError 10060 timeouts, "Connection closed
due to max retry attempts reached"), while the REST history API and Telegram
worked. New entries were still possible and open positions were not checked.

FeedHealth watches the time since the last live price (any websocket message)
during market hours (09:15-15:30 IST). It has three states:

  OK          prices are arriving: new entries allowed.
  DOWN        no live price for more than 60 s (an "outage"). New entries are
              BLOCKED on every track (skip reason FEED_DOWN). Open positions are
              checked with REST prices (engine/rest_exits.py).
  RECOVERING  prices are arriving again ("Price feed BACK" alert with the
              downtime). Entries stay blocked until prices have been healthy
              (no gap longer than 15 s) for 2 minutes.

While DOWN, check() also says what to do next (LiveSession carries it out):
  * DIAGNOSE  at the start of the outage and every 10 minutes: DNS + TCP test.
  * RELOGIN   after 10 minutes (and again at 20): fresh login, new feed token,
              new socket.
  * EXIT      after 30 minutes: stop the process cleanly so the supervisor
              (start_trading_day.ps1 / systemd) starts it again. Restart
              recovery reloads open positions.
The 10/30-minute timers count from the later of "outage start" and "this
process started its feed", so a restarted trader gets its own 30 minutes.
A connected but completely silent feed with no price at all since start looks
like an NSE holiday: then there is no relogin and no exit (only the warning).

Today's downtime is saved in system_state ("feed_downtime") every 30 s during
an outage and when it ends, so a restart (or the daily report) knows it. A
restarted trader that finds an outage still open (saved less than 15 minutes
ago) starts in DOWN state: entries stay blocked until prices are healthy.
Downtime = from the last price before the outage to the first price after it.
"""

from __future__ import annotations

import logging
from collections import Counter
from datetime import date, datetime, timedelta
from typing import Any

from autotrade.engine.market_hours import market_close_at, market_open_at
from autotrade.journal.skip_codes import skip_code
from autotrade.timeutils import ensure_utc, ist_today

logger = logging.getLogger(__name__)

FEED_LOSS_AFTER = timedelta(seconds=60)  # no price for this long = outage, entries blocked
HEALTHY_FOR = timedelta(minutes=2)  # prices must flow this long before entries resume
HEALTHY_GAP = timedelta(seconds=15)  # a longer pause restarts the 2-minute count
RELOGIN_EVERY = timedelta(minutes=10)
EXIT_AFTER = timedelta(minutes=30)
DIAGNOSE_EVERY = timedelta(minutes=10)
SAVE_EVERY = timedelta(seconds=30)
RESTORE_WITHIN = timedelta(minutes=15)  # an open outage saved longer ago is closed, not resumed
FEED_DOWNTIME_KEY = "feed_downtime"

OK, DOWN, RECOVERING = "ok", "down", "recovering"
# Actions returned by check()
DIAGNOSE, RELOGIN, EXIT, BACK, RESUMED, LOST = "diagnose", "relogin", "exit", "back", "resumed", "lost"


def format_duration(seconds: float) -> str:
    """754 -> '12m 34s'; 3725 -> '1h 02m'; 42 -> '42s'."""
    total = int(round(max(seconds, 0)))
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}h {minutes:02d}m"
    return f"{minutes}m {secs:02d}s" if minutes else f"{secs}s"


def read_feed_downtime(system_state: Any, day: date) -> tuple[float, int]:
    """(seconds, outages) of feed downtime saved for `day` (0, 0 if none). An outage
    that was still open when last saved counts up to that save."""
    value = system_state.get(FEED_DOWNTIME_KEY)
    if not isinstance(value, dict) or value.get("trade_date") != day.isoformat():
        return 0.0, 0
    seconds = float(value.get("seconds", 0.0) or 0.0)
    outages = int(value.get("outages", 0) or 0)
    open_since, updated = _parse(value.get("open_since")), _parse(value.get("updated_at"))
    if open_since is not None and updated is not None and updated > open_since:
        seconds += (updated - open_since).total_seconds()
    return seconds, outages


def _parse(text: Any) -> datetime | None:
    if not isinstance(text, str) or not text:
        return None
    try:
        return ensure_utc(datetime.fromisoformat(text))
    except ValueError:
        return None


class FeedHealth:
    def __init__(self, system_state: Any = None, feed_loss_after: timedelta = FEED_LOSS_AFTER,
                 healthy_for: timedelta = HEALTHY_FOR, exit_after: timedelta | None = EXIT_AFTER) -> None:
        self.system_state = system_state
        self.feed_loss_after = feed_loss_after
        self.healthy_for = healthy_for
        self.exit_after = exit_after
        self.state = OK
        self.started_at: datetime | None = None  # this process started its feed
        self.last_message_at: datetime | None = None
        self.outage_since: datetime | None = None  # last price before the current outage
        self.healthy_since: datetime | None = None  # RECOVERING: start of the healthy run
        self.day: date | None = None
        self.closed_seconds = 0.0  # today's finished outages
        self.outages = 0
        self.last_downtime = 0.0  # length of the outage that ended last
        self.skips: Counter[str] = Counter()  # FEED_DOWN skips by event prefix (engine, options, ...)
        self._next_diagnose: datetime | None = None
        self._next_relogin: datetime | None = None
        self._saved_at: datetime | None = None

    # ------------------------------------------------------------ what the rest of the trader asks

    @property
    def available(self) -> bool:
        """True = new entries allowed (risk manager / options tracks ask this)."""
        return self.state == OK

    @property
    def outage_open(self) -> bool:
        """True while no live price is arriving (REST prices are used for exits)."""
        return self.state == DOWN

    def downtime_today(self, now: datetime) -> float:
        """Seconds of feed downtime today, including an outage that is still going on."""
        seconds = self.closed_seconds
        if self.state == DOWN and self.outage_since is not None:
            now = ensure_utc(now)
            seconds += max((min(now, market_close_at(now)) - self.outage_since).total_seconds(), 0.0)
        return seconds

    def outage_seconds(self, now: datetime) -> float:
        if self.state != DOWN or self.outage_since is None:
            return 0.0
        return max((ensure_utc(now) - self.outage_since).total_seconds(), 0.0)

    # ------------------------------------------------------------ inputs

    def start(self, now: datetime) -> None:
        """The feed was started (also reloads today's saved downtime)."""
        now = ensure_utc(now)
        self.started_at = now
        self._roll_day(now)
        self.load(now)

    def on_messages(self, now: datetime) -> list[str]:
        """Live prices arrived. Returns [BACK] when this ends an outage."""
        now = ensure_utc(now)
        self._roll_day(now)
        previous, self.last_message_at = self.last_message_at, now
        if self.state == DOWN:
            assert self.outage_since is not None
            self.last_downtime = max((now - self.outage_since).total_seconds(), 0.0)
            self.closed_seconds += self.last_downtime
            self.state, self.outage_since, self.healthy_since = RECOVERING, None, now
            self._next_diagnose = self._next_relogin = None
            self.save(now)
            logger.warning("Price feed BACK after %s; entries resume after %s of healthy prices",
                           format_duration(self.last_downtime), format_duration(self.healthy_for.total_seconds()))
            return [BACK]
        if self.state == RECOVERING and (previous is None or now - previous > HEALTHY_GAP):
            self.healthy_since = now  # a pause: the 2-minute healthy count starts again
        return []

    def on_report(self, prefix: str, kind: str, line: str, details: dict[str, Any]) -> None:
        """EventReporter listener: counts FEED_DOWN skips (for the summary when MongoDB is down)."""
        if kind == "skipped" and skip_code(details.get("reason")) == "FEED_DOWN":
            self.skips[prefix] += 1

    def check(self, now: datetime, feed_alive: bool, holiday_like: bool = False) -> list[str]:
        """Called by the main loop about twice a second. Returns the actions to take."""
        now = ensure_utc(now)
        self._roll_day(now)
        market_open, market_close = market_open_at(now), market_close_at(now)
        if not market_open <= now < market_close:
            return []
        actions: list[str] = []
        last = max(self.last_message_at or self.started_at or now, market_open)
        if self.state != DOWN and now - last > self.feed_loss_after:
            self._open_outage(last, now)
            actions += [LOST, DIAGNOSE]
        elif self.state == RECOVERING:
            assert self.healthy_since is not None
            if now - last <= HEALTHY_GAP and now - self.healthy_since >= self.healthy_for:
                self.state, self.healthy_since = OK, None
                logger.info("Price feed healthy for %s: new entries allowed again",
                            format_duration(self.healthy_for.total_seconds()))
                actions.append(RESUMED)
        if self.state == DOWN:
            actions += self._escalation(now, holiday_like)
            if self._saved_at is None or now - self._saved_at >= SAVE_EVERY:
                self.save(now)
        return actions

    # ------------------------------------------------------------ internals

    def _open_outage(self, since: datetime, now: datetime) -> None:
        self.state, self.outage_since, self.healthy_since = DOWN, since, None
        self.outages += 1
        self._next_diagnose = now + DIAGNOSE_EVERY
        self._next_relogin = None
        self.save(now)
        logger.warning("Price feed DOWN: no live price since %s; NEW ENTRIES BLOCKED", since.isoformat())

    def _escalation(self, now: datetime, holiday_like: bool) -> list[str]:
        actions = []
        assert self.outage_since is not None
        if self._next_diagnose is not None and now >= self._next_diagnose:
            actions.append(DIAGNOSE)
            self._next_diagnose = now + DIAGNOSE_EVERY
        if holiday_like:
            return actions  # connected, never a price since start: probably an NSE holiday
        failing_since = max(self.outage_since, self.started_at or self.outage_since)
        if self._next_relogin is None:
            self._next_relogin = failing_since + RELOGIN_EVERY
        if self.exit_after is not None and now - failing_since >= self.exit_after:
            actions.append(EXIT)
        elif now >= self._next_relogin:
            actions.append(RELOGIN)
            self._next_relogin = now + RELOGIN_EVERY
        return actions

    def _roll_day(self, now: datetime) -> None:
        today = ist_today(now)
        if self.day is None:
            self.day = today
        elif today != self.day:
            self.day, self.closed_seconds, self.outages, self.skips = today, 0.0, 0, Counter()

    # ------------------------------------------------------------ saving (system_state)

    def save(self, now: datetime) -> None:
        """Save today's downtime. Never raises (MongoDB down: the guard queues it)."""
        now = ensure_utc(now)
        self._saved_at = now
        if self.system_state is None:
            return
        try:
            self.system_state.set(FEED_DOWNTIME_KEY, {
                "trade_date": ist_today(now).isoformat(), "seconds": round(self.closed_seconds, 1),
                "outages": self.outages,
                "open_since": self.outage_since.isoformat() if self.state == DOWN and self.outage_since else None,
                "updated_at": now.isoformat()})
        except Exception as exc:  # the record is a report detail; trading goes on
            logger.warning("Could not save the feed downtime: %s", exc)

    def load(self, now: datetime) -> None:
        """Restart: take over today's downtime, and an outage that was still open."""
        if self.system_state is None:
            return
        try:
            value = self.system_state.get(FEED_DOWNTIME_KEY)
        except Exception as exc:
            logger.warning("Could not read the saved feed downtime: %s", exc)
            return
        if not isinstance(value, dict) or value.get("trade_date") != ist_today(now).isoformat():
            return
        self.closed_seconds = float(value.get("seconds", 0.0) or 0.0)
        self.outages = int(value.get("outages", 0) or 0)
        open_since, updated = _parse(value.get("open_since")), _parse(value.get("updated_at"))
        if open_since is None or updated is None:
            return
        if now - updated <= RESTORE_WITHIN:
            self.state, self.outage_since = DOWN, open_since
            self._next_diagnose = now  # diagnose again soon after the restart
            logger.warning("Restart during a price feed outage (since %s): new entries stay blocked "
                           "until live prices are healthy", open_since.isoformat())
        else:  # an old open outage (e.g. a crash): count it up to its last save, then close it
            self.closed_seconds += max((updated - open_since).total_seconds(), 0.0)
            self.save(now)
