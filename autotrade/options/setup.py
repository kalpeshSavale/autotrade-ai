"""Builds the options track at start-up (called by run_paper_trader.py).

Everything here runs inside a try/except in the runner: if the options track
can't start (scrip master problem, no futures history, ...), a warning is
printed and the EQUITY track starts as normal. options_c, options_c2 and the
options_c3 EXPERIMENT are built by separate calls with separate try/excepts, so
one of them failing never stops the others.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from typing import Any

import pandas as pd

from autotrade.config import Settings
from autotrade.data.candles import CandleFetcher
from autotrade.data.warmup import LOOKBACK_CALENDAR_DAYS, load_warmup
from autotrade.db.guard import DatabaseUnavailable
from autotrade.db.repositories import Repositories
from autotrade.engine.catch_up import HOLIDAYS_KEY
from autotrade.engine.reporter import EventReporter
from autotrade.options.contracts import Contract, build_universe
from autotrade.options.isolation import IsolatedTrack
from autotrade.options.profiles import OPTIONS_C, OPTIONS_C2, OptionsProfile
from autotrade.options.track import OptionsTrack
from autotrade.options.track_c2 import OptionsC2Track
from autotrade.timeutils import ensure_utc, ist_today

logger = logging.getLogger(__name__)


def _holidays(repos: Repositories) -> set[date]:
    try:
        return {date.fromisoformat(d) for d in (repos.system_state.get(HOLIDAYS_KEY, []) or [])}
    except (DatabaseUnavailable, ValueError, TypeError):
        return set()


def index_ltp_fallback(gateway: Any, index: Contract):
    """Read-only LTP of the NIFTY index (used only if the spot feed is silent)."""
    def fetch() -> float | None:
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
) -> IsolatedTrack:
    """`history`: futures candles already loaded by the other options track (saves a download)."""
    now = ensure_utc(now)
    if profile.off_for_day_on_error:
        _refuse_if_switched_off_today(repos, profile, now)
    reporter = EventReporter(repos.audit_log, event_prefix=profile.event_prefix)
    universe = build_universe(scrip_rows, ist_today(now), settings.options_underlying,
                              settings.options_futures_roll_days, _holidays(repos))
    track_class = OptionsC2Track if profile is OPTIONS_C2 else OptionsTrack
    track = track_class(settings, repos, universe, reporter, feed=feed,
                        spot_fallback=index_ltp_fallback(gateway, universe.index), started_at=now,
                        profile=profile)
    if history is not None and not history.empty:
        track.load_history(history)
        reporter.info(f"{profile.tag} warm-up: {len(track.history)} candles of {universe.future.trading_symbol} "
                      f"(shared with the other options track)")
    else:
        _warm_up(track, repos, fetcher, reporter, now)
    track.start(now)
    track.subscribe()
    return isolate(track, reporter, repos, profile)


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
             reporter: EventReporter, now: datetime) -> None:
    future = track.universe.future.instrument()
    try:
        stored = repos.candles.find_dataframe(future.symbol, now - timedelta(days=LOOKBACK_CALENDAR_DAYS), now)
    except DatabaseUnavailable:
        stored = None
    load = load_warmup(stored if stored is not None else pd.DataFrame(), fetcher, future, now)
    if not load.downloaded.empty:
        repos.candles.upsert_dataframe(future.symbol, load.downloaded)
    track.load_history(load.frame)
    reporter.info(f"{track.tag} warm-up: {len(load.frame)} candles of {future.symbol} "
                  f"({load.from_db} from MongoDB, {len(load.downloaded)} downloaded)")
