"""Exit checks with REST prices while the websocket feed is down (14 Dec 2026 fix).

While FeedHealth says an outage is open, every tick-thread cycle:
  1. tells the shared RestLtpPoller which instruments are held right now
     (equity positions on NSE, the held option of each options track on NFO);
  2. hands every NEW REST price to the same exit rules a live tick would use:
       equity  : stop-loss / target (and the 15:15 square-off uses the latest price);
       options : stop-loss / target / time stop / square-off / pending exits.
     These exits are marked "price source: REST fallback".
REST prices are used for EXITS only: they never fill an entry (entries are
blocked anyway while the feed is down). When the outage ends, the poller is
told that nothing is wanted any more, so it stops asking Angel One.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from autotrade.broker.rest_ltp import RestLtpPoller

logger = logging.getLogger(__name__)

OWNER = "open_positions"


class RestExitChecker:
    def __init__(self, poller: RestLtpPoller, engine: Any, by_symbol: dict[str, Any],
                 side_tracks: list[Any] | None = None) -> None:
        self.poller = poller
        self.engine = engine
        self.by_symbol = by_symbol  # equity symbol -> Instrument (exchange, token)
        self.side_tracks = list(side_tracks or [])
        self.active = False
        self.applied = 0  # REST prices handed to the exit rules (shown in tests / logs)
        self._seen: dict[tuple[str, str], datetime] = {}

    def check(self, now: datetime, outage_open: bool) -> None:
        if not outage_open:
            if self.active:
                self.active = False
                self.poller.want(OWNER, [])
                self._seen.clear()
                logger.info("REST price fallback: stopped (live prices are back)")
            return
        if not self.active:
            self.active = True
            logger.warning("REST price fallback: open positions are now checked with REST prices every 5 s")
        equity = self._equity_held()
        options = self._options_held()
        self.poller.want(OWNER, list(equity.values()) + [key for _track, key in options])
        for symbol, key in equity.items():
            price = self._new_price(key)
            if price is not None:
                self.engine.on_rest_price(symbol, price[0], price[1])
                self.applied += 1
        for track, key in options:
            price = self._new_price(key)
            if price is not None:
                track.on_rest_price(key[1], price[0], price[1])
                self.applied += 1

    def _equity_held(self) -> dict[str, tuple[str, str]]:
        held = {}
        for symbol in self.engine.executor.open_positions:
            instrument = self.by_symbol.get(symbol)
            if instrument is None:
                logger.warning("REST price fallback: no instrument for %s", symbol)
                continue
            held[symbol] = (instrument.exchange, instrument.token)
        return held

    def _options_held(self) -> list[tuple[Any, tuple[str, str]]]:
        held = []
        for track in self.side_tracks:
            key = track.held_key() if hasattr(track, "held_key") else None
            if key is not None:
                held.append((track, key))
        return held

    def _new_price(self, key: tuple[str, str]) -> tuple[float, datetime] | None:
        found = self.poller.latest(*key)
        if found is None or self._seen.get(key) == found[1]:
            return None
        self._seen[key] = found[1]
        return found
