"""Builds the options track at start-up (called by run_paper_trader.py).

Everything here runs inside a try/except in the runner: if the options track
can't start (scrip master problem, no futures history, ...), a warning is
printed and the EQUITY track starts as normal. options_c, options_c2, options_c4 and
the options_c3 EXPERIMENT are built by separate calls with separate try/excepts, so
one of them failing never stops the others.

Angel One's history rate limit is NOT a reason to give up (11 Dec 2026 fix):
* MongoDB already has enough futures candles -> the track starts at once and
  the missing candles are downloaded in the background (no new entries until
  they are in);
* otherwise the download is retried after the rate-limit pause, for at most
  10 minutes (RateLimitWait); after that the track still starts and keeps
  filling in the background. Only a REAL error stops a track from starting.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from typing import Any

import pandas as pd

from autotrade.broker.api_budget import calling_as
from autotrade.config import Settings
from autotrade.data.candles import CandleFetcher
from autotrade.data.warmup import (LOOKBACK_CALENDAR_DAYS, MIN_CANDLES_FULL_DAY, load_warmup, missing_from,
                                   select_warmup)
from autotrade.db.guard import DatabaseUnavailable
from autotrade.db.repositories import Repositories
from autotrade.engine.catch_up import HOLIDAYS_KEY
from autotrade.engine.market_hours import market_close_at
from autotrade.engine.reporter import EventReporter
from autotrade.options.contracts import Contract, build_universe
from autotrade.options.isolation import IsolatedTrack
from autotrade.options.profiles import OPTIONS_C, OPTIONS_C2, OPTIONS_C4, OptionsProfile
from autotrade.options.shared_feed import STRIKES_GROUP, OptionsShared, SharedLtpPoller, SharedStrikes
from autotrade.options.track import OptionsTrack
from autotrade.options.startup_wait import BackgroundGapFill, RateLimitTimeout, RateLimitWait, gap_load
from autotrade.options.track_c2 import OptionsC2Track
from autotrade.options.track_c4 import OptionsC4Track
from autotrade.timeutils import IST, ensure_utc, ist_today, utc_now

logger = logging.getLogger(__name__)

TRACK_CLASSES: dict[str, type[OptionsTrack]] = {OPTIONS_C2.track: OptionsC2Track, OPTIONS_C4.track: OptionsC4Track}


def _holidays(repos: Repositories) -> set[date]:
    try:
        return {date.fromisoformat(d) for d in (repos.system_state.get(HOLIDAYS_KEY, []) or [])}
    except (DatabaseUnavailable, ValueError, TypeError):
        return set()


def index_ltp_fallback(gateway: Any, index: Contract):
    """Read-only LTP of the NIFTY index (used only if the spot feed is silent)."""
    def fetch() -> float | None:
        with calling_as("options_ltp_fallback"):
            response = gateway.ltp_data(index.exchange, index.trading_symbol, index.token)
        ltp = float(response["data"]["ltp"])
        return ltp if ltp > 0 else None

    return fetch


def build_options_track(
    settings: Settings,
    repos: Repositories,
    scrip_rows: list[dict[str, Any]],
    fetcher: CandleFetcher,
    gateway: Any,
    feed: Any,
    now: datetime,
    profile: OptionsProfile = OPTIONS_C,
    history: pd.DataFrame | None = None,
    waiter: RateLimitWait | None = None,
    clock: Any = None,
    shared: OptionsShared | None = None,
) -> IsolatedTrack:
    """`history`: futures candles already loaded by the other options track (saves a download).
    `waiter`: shared by all options tracks of one start (one Telegram message).
    `shared`: ONE strike subscription and ONE index-LTP poller for all options tracks."""
    now = ensure_utc(now)
    clock = clock or utc_now
    waiter = waiter or RateLimitWait()
    if profile.off_for_day_on_error:
        _refuse_if_switched_off_today(repos, profile, now)
    reporter = EventReporter(repos.audit_log, event_prefix=profile.event_prefix)
    holidays = _holidays(repos)
    universe = build_universe(scrip_rows, ist_today(now), settings.options_underlying,
                              settings.options_futures_roll_days, holidays,
                              same_day_expiry=profile is OPTIONS_C4 and settings.c4_expiry_day_mode == "same")
    strikes, ltp = shared_parts(shared, settings, universe, gateway, feed, profile.track)
    track_class = TRACK_CLASSES.get(profile.track, OptionsTrack)
    track = track_class(settings, repos, universe, reporter, feed=feed, spot_fallback=ltp,
                        started_at=now, profile=profile, strikes=strikes)
    if history is not None and not history.empty:
        track.load_history(history)
        reporter.info(f"{profile.tag} warm-up: {len(track.history)} candles of {universe.future.trading_symbol} "
                      f"(shared with the other options track)")
        gap_from = missing_from(track.history, now, holidays=holidays)
    else:
        gap_from = _warm_up(track, repos, fetcher, reporter, now, holidays, waiter, clock)
    track.start(now)
    if gap_from is not None:
        start_gap_fill(track, fetcher, gap_from, now, clock)
    track.subscribe()
    return isolate(track, reporter, repos, profile)


def shared_parts(shared: OptionsShared | None, settings: Settings, universe: Any, gateway: Any,
                 feed: Any, track: str = "") -> tuple[SharedStrikes, SharedLtpPoller]:
    """The shared strike set and LTP poller (made by the first options track).
    A track with another expiry (options_c4 in "same" mode on an expiry day) gets its own
    strike set with its own websocket group, so it never replaces the shared strikes."""
    shared = shared or OptionsShared()
    if shared.strikes is None or not shared.strikes.same_universe(universe):
        if shared.strikes is not None:
            logger.warning("%s uses other option contracts (expiry %s); its strikes are NOT shared",
                           track or "An options track", universe.expiry)
            same_index = universe.index.token == shared.strikes.universe.index.token
            return (SharedStrikes(universe, feed, settings.options_strikes_each_side,
                                  group=f"{STRIKES_GROUP}_{track or 'other'}"),
                    shared.ltp if same_index and shared.ltp is not None else SharedLtpPoller(index_ltp_fallback(gateway, universe.index)))
        shared.strikes = SharedStrikes(universe, feed, settings.options_strikes_each_side)
        shared.ltp = SharedLtpPoller(index_ltp_fallback(gateway, universe.index))
    assert shared.ltp is not None
    return shared.strikes, shared.ltp


def _seconds_left(fetcher: CandleFetcher):
    breaker = getattr(fetcher, "breaker", None)
    return breaker.seconds_left if breaker is not None else (lambda: 0.0)


def start_gap_fill(track: OptionsTrack, fetcher: CandleFetcher, gap_from: datetime, now: datetime,
                   clock: Any = utc_now) -> None:
    """Fill the futures history from `gap_from` in the background (no entries until done)."""
    future = track.universe.future.instrument()
    filler = BackgroundGapFill(gap_load(fetcher, future, gap_from), gap_from, stop_at=market_close_at(now),
                               seconds_left=_seconds_left(fetcher), clock=clock)
    track.fill_gap_in_background(filler)
    track.reporter.info(f"{track.tag}: futures candles from {gap_from.astimezone(IST):%d %b %H:%M} IST are "
                        f"downloaded in the background; no new entries until they are in")


def isolate(track: OptionsTrack, reporter: EventReporter, repos: Repositories,
            profile: OptionsProfile) -> IsolatedTrack:
    """Wrap a track so its errors never reach the other tracks."""
    if profile.off_for_day_on_error:  # ANY error switches this track (only) off for the day
        return IsolatedTrack(track, reporter, max_errors=1, label=profile.tag,
                             system_state=repos.system_state, disabled_key=profile.disabled_key,
                             close_on_disable=True)
    return IsolatedTrack(track, reporter, label=profile.tag)


def _refuse_if_switched_off_today(repos: Repositories, profile: OptionsProfile, now: datetime) -> None:
    try:
        state = repos.system_state.get(profile.disabled_key)
    except DatabaseUnavailable:
        return
    if isinstance(state, dict) and state.get("trade_date") == ist_today(now).isoformat():
        raise RuntimeError(f"{profile.tag} was switched off earlier today after an error "
                           f"({state.get('reason', '')}); it starts again tomorrow")


def _warm_up(track: OptionsTrack, repos: Repositories, fetcher: CandleFetcher,
             reporter: EventReporter, now: datetime, holidays: set[date],
             waiter: RateLimitWait, clock: Any) -> datetime | None:
    """Load the futures history. Returns the time from which candles must still be
    filled in the background (None = complete)."""
    future = track.universe.future.instrument()
    try:
        stored = repos.candles.find_dataframe(future.symbol, now - timedelta(days=LOOKBACK_CALENDAR_DAYS), now)
    except DatabaseUnavailable:
        stored = None
    stored = stored if stored is not None else pd.DataFrame()
    gap_from = missing_from(stored, now, holidays=holidays) if not stored.empty else None
    usable = select_warmup(stored, now) if not stored.empty else stored
    enough = max(track.strategy.config.required_bars, MIN_CANDLES_FULL_DAY)
    if not stored.empty and (gap_from is None or len(usable) >= enough):
        # MongoDB has enough: start NOW, any gap is filled in the background.
        track.load_history(usable)
        reporter.info(f"{track.tag} warm-up: {len(usable)} candles of {future.symbol} from MongoDB"
                      + (" (the rest follows in the background)" if gap_from is not None else ""))
        return gap_from
    try:
        load = waiter.run(lambda: load_warmup(stored, fetcher, future, now, holidays=holidays),
                          track.tag, _seconds_left(fetcher))
    except RateLimitTimeout as exc:
        # Still rate-limited after 10 minutes: start anyway with what MongoDB has; the
        # rest comes in the background. The track is NOT switched off.
        track.load_history(usable)
        reporter.warning(f"{track.tag} warm-up: {exc}. Starting with {len(usable)} candles from MongoDB; "
                         f"the rest is downloaded in the background (no new entries until then)")
        return gap_from or ensure_utc(now) - timedelta(days=LOOKBACK_CALENDAR_DAYS)
    if not load.downloaded.empty:
        repos.candles.upsert_dataframe(future.symbol, load.downloaded)
    track.load_history(load.frame)
    reporter.info(f"{track.tag} warm-up: {len(load.frame)} candles of {future.symbol} "
                  f"({load.from_db} from MongoDB, {len(load.downloaded)} downloaded)")
    if waiter.waits:  # we waited: candles that closed meanwhile come in the background
        later = ensure_utc(clock())
        if ist_today(later) == ist_today(now):
            return missing_from(track.history, later, holidays=holidays)
    return None
