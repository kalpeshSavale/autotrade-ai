"""Everything the Home page shows, collected in one place. Never raises:
a part that can't be read says why (e.g. "MongoDB: timed out")."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from pydantic import BaseModel

from autotrade.alerts.startup_state import TrackState, collect_startup_state
from autotrade.broker.rate_limit_breaker import RateLimitBreaker
from autotrade.db.models import EQUITY_TRACK, OPTIONS_C2_TRACK, OPTIONS_C3_TRACK, OPTIONS_C4_TRACK, OPTIONS_TRACK
from autotrade.engine.live_session import HEARTBEAT_KEY
from autotrade.engine.market_hours import is_weekend, market_close_at, market_open_at
from autotrade.log_redaction import redact_text, short_error
from autotrade.ops.bot_control import BotControl, BotStatus
from autotrade.timeutils import IST, ensure_utc

TRACKS = [EQUITY_TRACK, OPTIONS_TRACK, OPTIONS_C2_TRACK, OPTIONS_C3_TRACK, OPTIONS_C4_TRACK]
LOOP_STATUS_FILE = "loop_status.json"
RATE_LIMIT_FILE = "history_rate_limit.json"
HEARTBEAT_STALE_AFTER = timedelta(seconds=90)  # the trader writes one every 30 s
LOOP_STATUS_STALE_AFTER = timedelta(seconds=30)  # the watchdog writes every 5 s


class HomeStatus(BaseModel):
    now: datetime
    bot: BotStatus
    heartbeat_at: datetime | None = None
    heartbeat_age_seconds: float | None = None
    heartbeat_status: str | None = None
    heartbeat_text: str = "no heartbeat yet"
    loop_text: str = "unknown"
    loop_stalled: bool = False
    mongo_ok: bool = False
    mongo_text: str = "not checked"
    rate_limit_open: bool = False
    rate_limit_text: str = "no pause: history requests allowed"
    market_text: str = ""
    tracks: list[TrackState] = []
    tracks_error: str | None = None
    signals: list[dict[str, Any]] = []
    signals_error: str | None = None


def ist_text(value: datetime | None, fmt: str = "%d %b %H:%M:%S") -> str:
    return ensure_utc(value).astimezone(IST).strftime(fmt) if value else "-"


def age_text(seconds: float | None) -> str:
    if seconds is None:
        return "-"
    seconds = int(seconds)
    if seconds < 120:
        return f"{seconds} s"
    if seconds < 7200:
        return f"{seconds // 60} min"
    return f"{seconds // 3600} h {seconds % 3600 // 60} min"


def market_text(now: datetime) -> str:
    if is_weekend(now):
        return "Market closed (weekend)"
    if now < market_open_at(now):
        return "Before market open (09:15 IST)"
    if now >= market_close_at(now):
        return "Market closed for today (after 15:30 IST)"
    return "Market OPEN"


def in_market_hours(now: datetime) -> bool:
    return not is_weekend(now) and market_open_at(now) <= now < market_close_at(now)


def read_loop_status(log_dir: Path) -> dict[str, Any] | None:
    path = log_dir / LOOP_STATUS_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def loop_text(bot: BotStatus, loop: dict[str, Any] | None, now: datetime) -> tuple[str, bool]:
    """(text, stalled) for the main-loop line."""
    if bot.state != "running" and bot.state != "stopping":
        return "not running", False
    if not loop:
        return "no status yet (the stall monitor starts when the market opens)", False
    try:
        updated = datetime.fromisoformat(str(loop.get("updated_at")))
    except ValueError:
        return "status unreadable", False
    if loop.get("pid") not in (None, bot.pid) and bot.pid and bot.pid > 0:
        return "no status from this run yet", False
    if now - updated > LOOP_STATUS_STALE_AFTER:
        return f"status is old ({age_text((now - updated).total_seconds())}); waiting for the stall monitor", False
    if loop.get("stalled"):
        seconds = loop.get("seconds_since_progress") or 0
        where = redact_text(str(loop.get("top_frame") or "unknown"))
        return (f"STALLED for {age_text(seconds)} at {where}. New entries are blocked; exits keep "
                f"running.", True)
    return f"running (last progress {age_text(loop.get('seconds_since_progress'))} ago)", False


def signal_rows(signals: list[Any]) -> list[dict[str, Any]]:
    return [{
        "time (IST)": ist_text(s.timestamp, "%d %b %H:%M"),
        "track": s.track,
        "symbol": s.symbol,
        "side": s.side,
        "outcome": s.outcome or "-",
        "skip code": s.skip_code or "",
        "skip reason": redact_text(s.skip_reason or ""),
        "entered": s.entered_symbol or "",
    } for s in signals]


def collect_home(bot: BotControl, repos: Any, settings: Any, log_dir: Path, now: datetime,
                 ping: Callable[[], bool] | None = None, db_error: str | None = None) -> HomeStatus:
    now = ensure_utc(now)
    try:
        bot_status = bot.status()
    except Exception as exc:  # noqa: BLE001
        bot_status = BotStatus(backend=getattr(bot, "name", "?"), state="unknown", detail=short_error(exc))
    status = HomeStatus(now=now, bot=bot_status, market_text=market_text(now))

    # MongoDB
    if repos is None:
        status.mongo_text = f"not connected: {db_error or 'unknown error'}"
    else:
        try:
            status.mongo_ok = bool(ping()) if ping is not None else True
            status.mongo_text = "connected" if status.mongo_ok else "not reachable"
        except Exception as exc:  # noqa: BLE001
            status.mongo_text = f"not reachable: {short_error(exc)}"

    # Heartbeat (written by the trader every 30 s)
    if status.mongo_ok:
        try:
            beat = repos.system_state.get(HEARTBEAT_KEY)
            if isinstance(beat, dict) and beat.get("at"):
                at = ensure_utc(beat["at"])
                status.heartbeat_at, status.heartbeat_status = at, str(beat.get("status") or "")
                status.heartbeat_age_seconds = (now - at).total_seconds()
                stale = now - at > HEARTBEAT_STALE_AFTER
                status.heartbeat_text = (f"{age_text(status.heartbeat_age_seconds)} ago "
                                         f"({status.heartbeat_status or '?'})" + (" — OLD" if stale else ""))
        except Exception as exc:  # noqa: BLE001
            status.heartbeat_text = f"unreadable: {short_error(exc)}"

    status.loop_text, status.loop_stalled = loop_text(bot_status, read_loop_status(log_dir), now)

    # Angel One rate-limit pause (shared state file of the trader and check_setup)
    try:
        breaker = RateLimitBreaker(state_file=log_dir / RATE_LIMIT_FILE)
        if breaker.is_open():
            status.rate_limit_open = True
            status.rate_limit_text = (f"PAUSED: Angel One rate limit, history requests resume in "
                                      f"{age_text(breaker.seconds_left())}")
    except Exception as exc:  # noqa: BLE001
        status.rate_limit_text = f"unknown: {short_error(exc)}"

    if status.mongo_ok:
        try:
            status.tracks = collect_startup_state(repos, settings, TRACKS, now)
        except Exception as exc:  # noqa: BLE001
            status.tracks_error = short_error(exc)
        try:
            status.signals = signal_rows(repos.signals.recent(20))
        except Exception as exc:  # noqa: BLE001
            status.signals_error = short_error(exc)
    else:
        status.tracks_error = status.signals_error = "MongoDB not reachable"
    return status
