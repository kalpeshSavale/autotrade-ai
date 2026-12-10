"""What each track looks like at start-up (for the "Bot STARTED" Telegram message).

After a restart in the middle of the day you want to know at once, per track:
today's realised P&L after charges, how many trades were closed, whether a kill
switch is already ON, and which paper positions are still open. All of it is
read from MongoDB (the same numbers the daily report uses). Never raises: if
MongoDB can't be read, the track says "state unknown".
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field

from autotrade.alerts.manager import SYSTEM, track_label
from autotrade.db.models import EQUITY_TRACK, OPTIONS_C3_TRACK, OPTIONS_TRACK
from autotrade.engine.reporter import rupees
from autotrade.log_redaction import short_error
from autotrade.options.profiles import PROFILES
from autotrade.reports.daily_report import build_daily_report
from autotrade.risk.risk_manager import DAILY_LOSS_KILL_SWITCH_KEY, RiskManager
from autotrade.timeutils import ensure_utc, ist_today

logger = logging.getLogger(__name__)


class TrackState(BaseModel):
    track: str
    net_pnl: float = 0.0  # realised today, after charges
    trades: int = 0  # closed trades today
    open_positions: list[str] = Field(default_factory=list)
    kill_switch: str | None = None  # why it is ON, or None
    kill_kind: str = "daily loss limit"  # "manual", "daily loss limit" or "switched off"
    kill_track: str = SYSTEM  # the track the kill-switch alert is about (SYSTEM for manual)
    error: str | None = None  # MongoDB could not be read

    def lines(self) -> list[str]:
        head = f"{track_label(self.track)}:"
        if self.error:
            return [head, f"  state unknown (MongoDB: {self.error})"]
        return [
            head,
            f"  P&L today: {rupees(self.net_pnl, True)} after charges ({self.trades} closed trade"
            f"{'' if self.trades == 1 else 's'})",
            f"  Kill switch: {'ON — ' + self.kill_switch if self.kill_switch else 'off'}",
            f"  Open positions: {', '.join(self.open_positions) if self.open_positions else 'none'}",
        ]


def _today_state(system_state: Any, key: str, today: str) -> dict[str, Any] | None:
    value = system_state.get(key)
    return value if isinstance(value, dict) and value.get("trade_date") == today else None


def collect_startup_state(repos: Any, settings: Any, tracks: list[str], now: datetime) -> list[TrackState]:
    """One TrackState per track, read from MongoDB."""
    now = ensure_utc(now)
    day = ist_today(now)
    today = day.isoformat()
    states: list[TrackState] = []
    try:
        manual = RiskManager(settings, repos.system_state).manual_kill_switch_active()
    except Exception as exc:  # noqa: BLE001 - start-up must go on
        manual = False
        logger.warning("Start-up state: kill switch could not be read: %s", short_error(exc))
    for track in tracks:
        try:
            report = build_daily_report(repos, day, track)
            state = TrackState(track=track, net_pnl=round(report.net_pnl, 2), trades=len(report.trades),
                               open_positions=sorted(p.symbol for p in repos.positions.find_open(track=track)))
            _set_kill_switch(state, repos, settings, manual, today)
        except Exception as exc:  # noqa: BLE001
            state = TrackState(track=track, error=short_error(exc))
        states.append(state)
    return states


def _set_kill_switch(state: TrackState, repos: Any, settings: Any, manual: bool, today: str) -> None:
    if manual:
        state.kill_switch, state.kill_kind, state.kill_track = "manual kill switch", "manual", SYSTEM
        return
    track, pnl = state.track, state.net_pnl
    if track == EQUITY_TRACK:
        limit = RiskManager(settings, repos.system_state).daily_loss_limit()
        if _today_state(repos.system_state, DAILY_LOSS_KILL_SWITCH_KEY, today) or pnl <= -limit:
            state.kill_switch = f"daily loss limit {rupees(limit)} reached"
            state.kill_kind, state.kill_track = "daily loss limit", track
        return
    profile = PROFILES.get(track)
    if profile is None:
        return
    disabled = _today_state(repos.system_state, profile.disabled_key, today)
    limit = profile.daily_max_loss(settings)  # None for options_c3 (no daily limit)
    if limit is not None and (_today_state(repos.system_state, profile.daily_stop_key, today)
                              or pnl <= -limit):
        state.kill_switch = f"daily max loss {rupees(limit)} reached"
        state.kill_kind, state.kill_track = "daily loss limit", track
    elif disabled:
        state.kill_switch = f"track switched off today ({disabled.get('reason', 'error')})"
        state.kill_kind, state.kill_track = "switched off", track


__all__ = ["TrackState", "collect_startup_state", "EQUITY_TRACK", "OPTIONS_TRACK", "OPTIONS_C3_TRACK"]
