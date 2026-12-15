"""Clear today's "switched off after an error" state of one options track.

Used by scripts/reenable_track.py and the control panel button
"Re-enable track for today". It ONLY removes the error state
(system_state <track>_disabled). It REFUSES when:

* the manual kill switch is ON, or the track's own daily loss limit fired
  today (those are risk stops, never undone here);
* the track was switched off by a SAFETY error (e.g. the options ORDER LOCK):
  that needs a human review, not a button;
* the track is not switched off today (nothing to clear).

The running bot does NOT pick this up by itself: restart the bot afterwards.
Every successful re-enable is written to the audit log.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from autotrade.alerts.startup_state import collect_startup_state
from autotrade.options.profiles import PROFILES, OptionsProfile
from autotrade.timeutils import ensure_utc, ist_today

TRACKS = tuple(sorted(PROFILES))  # options_c, options_c2, options_c3, options_c4
AUDIT_EVENT = "track_reenabled"


class ReenableError(Exception):
    """Re-enable refused (the message says why)."""


def _profile(track: str) -> OptionsProfile:
    if track not in PROFILES:
        raise ReenableError(f"unknown track {track!r} (choose one of {', '.join(TRACKS)})")
    return PROFILES[track]


def switched_off_today(repos: Any, track: str, now: datetime) -> dict[str, Any] | None:
    """Today's switched-off state of the track, or None."""
    state = repos.system_state.get(_profile(track).disabled_key)
    today = ist_today(ensure_utc(now)).isoformat()
    return state if isinstance(state, dict) and state.get("trade_date") == today else None


def refusal(repos: Any, settings: Any, track: str, now: datetime) -> str | None:
    """Why this track must NOT be re-enabled now (None = allowed)."""
    _profile(track)
    state = collect_startup_state(repos, settings, [track], now)[0]
    if state.error:
        raise ReenableError(f"could not read the state of {track}: {state.error}")
    if state.kill_kind == "manual" and state.kill_switch:
        return "the manual kill switch is ON"
    if state.kill_kind == "daily loss limit" and state.kill_switch:
        return f"the {track} {state.kill_switch} today"
    off = switched_off_today(repos, track, now)
    if off is None:
        return f"{track} is not switched off today: nothing to clear (if it is not running, restart the bot)"
    if str(off.get("reason", "")).lower().startswith("safety error"):
        return f"{track} was switched off by a SAFETY error ({off.get('reason')}); that needs a review"
    return None


def reenable_track(repos: Any, settings: Any, track: str, actor: str, now: datetime) -> str:
    """Clear today's error state. Raises ReenableError if refused. Returns a short message."""
    now = ensure_utc(now)
    why_not = refusal(repos, settings, track, now)
    if why_not is not None:
        raise ReenableError(why_not)
    off = switched_off_today(repos, track, now) or {}
    reason = str(off.get("reason", ""))
    # No "trade_date" any more: start-up and the status report treat the track as ON.
    repos.system_state.set(_profile(track).disabled_key, {
        "cleared_trade_date": ist_today(now).isoformat(), "previous_reason": reason,
        "cleared_by": actor, "cleared_at": now.isoformat()})
    repos.audit_log.log(AUDIT_EVENT, actor=actor, track=track, previous_reason=reason)
    return (f"{track} re-enabled for today (it was switched off: {reason or 'error'}). "
            f"Restart the bot so the track starts again.")
