"""What to tell you on Telegram, and how often.

Every message starts with the time in India, the track it is about and the
word PAPER, for example:

    10:35 IST | Equity (A) | PAPER
    ENTRY LONG TATASTEEL x30 @ 164.50
    stop-loss 163.68 | target 166.15

Problems (MongoDB down, price feed down, main loop stuck, ...) have a key.
The same problem is sent at most once every 10 minutes while it lasts, and a
"RESOLVED" message is sent when it clears. Entry/exit messages can be turned
off with ALERTS_TRADES=false. No secrets are ever put in a message, and the
text is passed through the log redactor once more before sending.

All methods are safe to call from any thread and never raise.
"""

from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta
from typing import Any, Callable

from autotrade.alerts.telegram import DisabledNotifier, Notifier
from autotrade.db.models import EQUITY_TRACK, OPTIONS_C2_TRACK, OPTIONS_C3_TRACK, OPTIONS_C4_TRACK, OPTIONS_TRACK
from autotrade.engine.market_hours import ist_clock
from autotrade.engine.reporter import rupees
from autotrade.risk.loss_precheck import PRECHECK_WORDS
from autotrade.timeutils import ensure_utc, ist_today, utc_now

logger = logging.getLogger(__name__)

PROBLEM_REPEAT = timedelta(minutes=10)
BLOCKED_REPEAT = timedelta(minutes=30)  # "entry blocked by the pre-check": at most this often
SYSTEM = "System"
TRACK_LABELS = {EQUITY_TRACK: "Equity (A)", OPTIONS_TRACK: "Options (C)",
                OPTIONS_C3_TRACK: "Options C3 (EXPERIMENT, no SL)", OPTIONS_C2_TRACK: "Options C2 (ATR stop + trail)",
                OPTIONS_C4_TRACK: "Options C4 (trend continuation)"}
EVENT_TRACKS = {"engine": EQUITY_TRACK, "options": OPTIONS_TRACK, "options_c3": OPTIONS_C3_TRACK,
                "options_c2": OPTIONS_C2_TRACK, "options_c4": OPTIONS_C4_TRACK}
ATLAS_HINT = ("If this keeps happening, check MongoDB Atlas -> Network Access: your current "
              "internet IP address must be on the IP Access List.")


def track_label(track: str) -> str:
    return TRACK_LABELS.get(track, track)


def _duration(delta: timedelta) -> str:
    minutes = int(delta.total_seconds() // 60)
    return f"{minutes // 60}h {minutes % 60}m" if minutes >= 60 else f"{minutes}m"


class AlertManager:
    def __init__(
        self,
        notifier: Notifier | None = None,
        trades: bool = True,
        clock: Callable[[], datetime] = utc_now,
        repeat_every: timedelta = PROBLEM_REPEAT,
    ) -> None:
        self.notifier = notifier or DisabledNotifier()
        self.trades = trades
        self.clock = clock
        self.repeat_every = repeat_every
        self._lock = threading.Lock()
        # key -> (title, first seen, last sent)
        self._problems: dict[str, tuple[str, datetime, datetime]] = {}
        # (track, day) -> (entries blocked by the pre-check, last alert time)
        self._blocked: dict[tuple[str, Any], tuple[int, datetime]] = {}
        # kill-switch alerts already sent: (kind, track, day). Stops the start-up alert
        # and the monitor from reporting the same kill switch twice.
        self._kill_sent: set[tuple[str, str, Any]] = set()

    @classmethod
    def from_settings(cls, settings: Any, notifier: Notifier, **kwargs: Any) -> "AlertManager":
        return cls(notifier, trades=bool(getattr(settings, "alerts_trades", True)), **kwargs)

    @property
    def enabled(self) -> bool:
        return bool(getattr(self.notifier, "enabled", False))

    # ------------------------------------------------------------ core

    def send(self, title: str, lines: list[str] | tuple[str, ...] = (), track: str = SYSTEM,
             at: datetime | None = None) -> str | None:
        """Format and queue one message. Returns the text (None if it could not be built)."""
        try:
            at = ensure_utc(at or self.clock())
            text = "\n".join([f"{ist_clock(at)} IST | {track_label(track)} | PAPER", title,
                              *[line for line in lines if line]])
            self.notifier.send(text)
            return text
        except Exception as exc:  # alerts must never disturb trading
            logger.warning("Could not prepare a Telegram alert: %s", exc)
            return None

    def problem(self, key: str, title: str, lines: list[str] | tuple[str, ...] = (),
                track: str = SYSTEM) -> bool:
        """Report a problem; repeated reports of the same key are sent at most every 10 minutes."""
        now = ensure_utc(self.clock())
        with self._lock:
            known = self._problems.get(key)
            if known is not None and now - known[2] < self.repeat_every:
                return False
            first_seen = known[1] if known else now
            self._problems[key] = (title, first_seen, now)
        prefix = "PROBLEM (still going on)" if known else "PROBLEM"
        self.send(f"{prefix}: {title}", lines, track, now)
        return True

    def resolved(self, key: str, lines: list[str] | tuple[str, ...] = (), track: str = SYSTEM) -> bool:
        """Send "RESOLVED" if this problem was reported; otherwise do nothing."""
        now = ensure_utc(self.clock())
        with self._lock:
            known = self._problems.pop(key, None)
        if known is None:
            return False
        title, first_seen, _ = known
        self.send(f"RESOLVED: {title}", [f"Lasted about {_duration(now - first_seen)}.", *lines],
                  track, now)
        return True

    def is_active(self, key: str) -> bool:
        with self._lock:
            return key in self._problems

    # ------------------------------------------------------------ start / stop

    def started(self, settings: Any, tracks: list[str], states: list[Any] | None = None) -> None:
        """"Bot STARTED". `states` (alerts/startup_state.py): per track, today's P&L after
        charges, trades, kill switch and open positions, as reloaded from MongoDB."""
        s = settings
        lines = [f"Mode: {s.execution_mode.upper()} (simulation only, no real orders)",
                 f"Equity capital: {rupees(s.paper_capital)}"]
        if OPTIONS_TRACK in tracks:
            lines.append(f"Options capital: {rupees(s.options_capital)}")
        if OPTIONS_C2_TRACK in tracks:
            lines.append(f"Options C2 capital: {rupees(s.options_c2_capital)} "
                         f"(automatic ATR stop + trailing target, paper only)")
        if OPTIONS_C3_TRACK in tracks:
            lines.append(f"Options C3 capital: {rupees(s.options_c3_capital)} "
                         f"(EXPERIMENT: no stop-loss, no daily limit, paper only)")
        if OPTIONS_C4_TRACK in tracks:
            lines.append(f"Options C4 capital: {rupees(s.options_c4_capital)} "
                         f"(trend continuation, stop and trailing like C2, paper only)")
        lines.append("Tracks: " + ", ".join(track_label(t) for t in tracks))
        lines.append(f"Trade alerts: {'ON' if self.trades else 'OFF'}")
        for state in states or []:
            lines.extend(["", *state.lines()])
        self.send("Bot STARTED", lines)

    def startup_kill_switches(self, states: list[Any]) -> int:
        """Right after start-up: a kill switch that is ALREADY on is reported at once.
        Returns how many alerts were sent."""
        sent = 0
        for state in states:
            if state.kill_switch and self.kill_switch(
                    state.kill_kind, state.kill_track, {state.track: state.net_pnl},
                    f"Already ON at start-up: {state.kill_switch}. No new entries for this track today."):
                sent += 1
        return sent

    def stopped(self, reason: str, error: bool, pnl: dict[str, float] | None = None) -> None:
        lines = [f"Reason: {reason}"]
        for track, value in (pnl or {}).items():
            lines.append(f"{track_label(track)} P&L today: {rupees(value, True)} after charges")
        self.send(f"Bot STOPPED ({'ERROR' if error else 'normal'})", lines)

    # ------------------------------------------------------------ problems

    def database_event(self, event: str, info: dict[str, Any]) -> None:
        """DbGuard listener: MongoDB went down / is still down / came back."""
        if event in ("down", "still_down"):
            self.problem("mongodb", "MongoDB unavailable", [
                f"Error: {info.get('error', 'no answer')}" if info.get("error") else "",
                "NEW ENTRIES BLOCKED. Open paper positions are still managed in memory.",
                ATLAS_HINT])
        elif event == "restored":
            self.resolved("mongodb", [f"MongoDB reconnected; {info.get('saved', 0)} queued write(s) "
                                      f"saved. New entries allowed again."])

    def login_failed(self, error: str) -> None:
        self.problem("login", "Angel One login FAILED", [
            f"Error: {error}",
            "Check the ANGEL_* values in .env (or run scripts\\check_setup.py), then start again."])

    def kill_switch(self, kind: str, track: str, pnl: dict[str, float], detail: str = "") -> bool:
        """kind: 'manual' or 'daily loss limit'. Sent once per kind, track and day."""
        key = (kind, track, ist_today(ensure_utc(self.clock())))
        with self._lock:
            if key in self._kill_sent:
                return False
            self._kill_sent.add(key)
        lines = [detail] + [f"{track_label(t)} P&L today: {rupees(v, True)} after charges"
                            for t, v in pnl.items()]
        self.send(f"KILL SWITCH ON ({kind})", lines, track)
        return True

    def entry_blocked(self, track: str, reason: str) -> bool:
        """A new entry was SKIPPED by the pre-entry worst-case daily loss check.
        Deduplicated: the first block of the day per track is sent at once; more blocks
        are only counted, with a reminder at most every 30 minutes."""
        now = ensure_utc(self.clock())
        key = (track, ist_today(now))
        with self._lock:
            count, last = self._blocked.get(key, (0, None))
            count += 1
            send = last is None or now - last >= BLOCKED_REPEAT
            self._blocked[key] = (count, now if send else last)  # type: ignore[assignment]
        if not send:
            return False
        title = "New entry BLOCKED by the daily loss pre-check"
        if count > 1:
            title += f" ({count} entries blocked today)"
        self.send(title, [reason, "Open positions are not affected. The track stays on; only "
                                  "entries that could break the daily max loss are skipped."], track, now)
        return True

    def kill_switch_off(self) -> None:
        with self._lock:
            self._kill_sent = {k for k in self._kill_sent if k[0] != "manual"}
        self.send("Manual kill switch is OFF again", ["New entries are allowed again (within the "
                                                     "normal limits)."])

    def options_disabled(self, reason: str, track: str = OPTIONS_TRACK) -> None:
        title = "Options track switched OFF for today" if track == OPTIONS_TRACK else \
            f"{track_label(track)} switched OFF for today"
        self.send(title, [f"Reason: {reason}", "The equity track continues normally."], track)

    # ------------------------------------------------------------ trades

    def on_report(self, prefix: str, kind: str, line: str, details: dict[str, Any]) -> None:
        """EventReporter listener: turns ENTRY/EXIT console events into messages, and
        reports entries blocked by the pre-entry worst-case check (always, even with
        ALERTS_TRADES=false: it is a risk message)."""
        track = EVENT_TRACKS.get(prefix)
        if track is None:
            return
        if kind == "skipped" and PRECHECK_WORDS in str(details.get("reason", "")):
            self.entry_blocked(track, str(details["reason"]))
            return
        if not self.trades or kind not in ("entry", "exit"):
            return
        try:
            if kind == "entry":
                self.trade_entry(track, details)
            else:
                self.trade_exit(track, details)
        except Exception as exc:
            logger.warning("Could not prepare a trade alert: %s", exc)

    def trade_entry(self, track: str, d: dict[str, Any]) -> None:
        side = d.get("direction") or "BUY"
        if d.get("stops_text"):  # options_c2 / options_c4: automatic stop + trailing target
            stops = str(d["stops_text"])
        elif d.get("stop_loss") is None and d.get("target") is None and track == OPTIONS_C3_TRACK:
            stops = "NO stop-loss, NO target (experiment)"
        else:
            stops = f"Stop-loss {d.get('stop_loss') or 0:.2f} | target {d.get('target') or 0:.2f}"
        lines = [f"Qty {d.get('quantity')} @ {d.get('price', 0):.2f}", stops]
        if d.get("note"):
            lines.append(str(d["note"]))
        self.send(f"ENTRY {side} {d.get('symbol')}", lines, track, d.get("at"))

    def trade_exit(self, track: str, d: dict[str, Any]) -> None:
        lines = [f"Qty {d.get('quantity')} @ {d.get('price', 0):.2f}",
                 f"Gross {rupees(d.get('gross_pnl', 0), True)} | charges {rupees(d.get('charges', 0))}",
                 f"NET {rupees(d.get('net_pnl', 0), True)}"]
        self.send(f"EXIT {d.get('symbol')} — {d.get('reason')}", lines, track, d.get("at"))

    # ------------------------------------------------------------ end of day

    def daily_summary(self, track: str, trades: int, winners: int, gross: float, charges: float,
                      net: float, note: str = "", extra: list[str] | tuple[str, ...] = ()) -> None:
        """`extra`: more lines, e.g. today's price feed downtime and FEED_DOWN skips."""
        self.send("End-of-day summary", [
            f"Trades: {trades} (winners {winners}, losers {trades - winners})",
            f"Gross: {rupees(gross, True)}", f"Charges: {rupees(charges)}",
            f"NET: {rupees(net, True)}", *extra, note], track)
