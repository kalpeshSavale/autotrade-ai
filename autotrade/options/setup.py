"""Builds the options track at start-up (called by run_paper_trader.py).

Everything here runs inside a try/except in the runner: if the options track
can't start (scrip master problem, no futures history, ...), a warning is
printed and the EQUITY track starts as normal.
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
from autotrade.options.track import OptionsTrack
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
) -> IsolatedTrack:
    now = ensure_utc(now)
    reporter = EventReporter(repos.audit_log, event_prefix="options")
    universe = build_universe(scrip_rows, ist_today(now), settings.options_underlying,
                              settings.options_futures_roll_days, _holidays(repos))
    track = OptionsTrack(settings, repos, universe, reporter, feed=feed,
                         spot_fallback=index_ltp_fallback(gateway, universe.index), started_at=now)
    future = universe.future.instrument()
    try:
        stored = repos.candles.find_dataframe(future.symbol, now - timedelta(days=LOOKBACK_CALENDAR_DAYS), now)
    except DatabaseUnavailable:
        stored = None
    load = load_warmup(stored if stored is not None else pd.DataFrame(), fetcher, future, now)
    if not load.downloaded.empty:
        repos.candles.upsert_dataframe(future.symbol, load.downloaded)
    track.load_history(load.frame)
    reporter.info(f"OPTIONS warm-up: {len(load.frame)} candles of {future.symbol} "
                  f"({load.from_db} from MongoDB, {len(load.downloaded)} downloaded)")
    track.start(now)
    track.subscribe()
    return IsolatedTrack(track, reporter)
