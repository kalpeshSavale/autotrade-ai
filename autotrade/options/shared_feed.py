"""Things the options tracks (options_c, options_c2, options_c3, options_c4) SHARE.

What happened on 11 Dec 2026 (13:15:15-13:15:17, and again later): NIFTY spot
sat right between two strikes (e.g. 25925, between 25900 and 25950). Each
track worked out the "ATM" strike on every index tick, so the ATM flipped
25900 <-> 25950 several times a second, and each flip re-subscribed the
websocket - three times over, because every track had its own strike group.

SharedStrikes (ONE strike set and ONE websocket group "options_strikes"):
* Hysteresis: the subscribed ATM only moves when spot is at least
  HYSTERESIS_POINTS (10) past the midpoint between the current strike and the
  next one. Spot 25930 keeps ATM 25900; spot 25935 moves it to 25950.
* The ATM moves at most once every 60 seconds.
* Contracts a track MUST see (its held option, the option of an entry that is
  being filled) are added at once, without waiting: exits are never delayed.
* Exception: options_c4 with C4_EXPIRY_DAY_MODE=same uses another expiry than the other
  tracks on an expiry day. Only then it gets its own strike set and its own group.
* This only decides which strikes are SUBSCRIBED. Which option a track BUYS is
  unchanged (the strike nearest to spot at the fill); that strike is always in
  the set, because the set is ATM +/- N strikes and the shared ATM is at most
  one strike away from the true nearest one.

SharedLtpPoller: the read-only index LTP that is used when the spot feed is
silent. Before, every track asked Angel One on every try; now ONE poller serves
all tracks and asks at most once every 5 seconds.
"""

from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta
from typing import Any, Callable, Iterable

from autotrade.options.contracts import OptionsUniverse
from autotrade.timeutils import ensure_utc, utc_now

logger = logging.getLogger(__name__)

HYSTERESIS_POINTS = 10.0
MIN_ATM_CHANGE = timedelta(seconds=60)
LTP_MIN_INTERVAL = timedelta(seconds=5)
LTP_MAX_AGE = timedelta(seconds=60)
NSE_CM, NSE_FO = 1, 2
QUOTE_MODE, SNAP_QUOTE_MODE = 2, 3
STRIKES_GROUP = "options_strikes"
FUTURES_GROUP = "options_futures"
INDEX_GROUP = "options_index"


def hysteresis_atm(strikes: list[float], spot: float, current: float | None,
                   margin: float = HYSTERESIS_POINTS) -> float:
    """The ATM strike to SUBSCRIBE around: the nearest strike, but a change away from
    `current` only once spot is `margin` points past the midpoint toward the new one."""
    if spot <= 0:
        raise ValueError("spot must be positive")
    nearest = min(strikes, key=lambda k: (abs(k - spot), k))
    if current is None or nearest == current or current not in strikes:
        return nearest
    ordered = sorted(strikes)
    i = ordered.index(current)
    if spot > current:
        if i + 1 >= len(ordered):
            return current
        midpoint = (current + ordered[i + 1]) / 2
        return nearest if spot >= midpoint + margin else current
    if i == 0:
        return current
    midpoint = (current + ordered[i - 1]) / 2
    return nearest if spot <= midpoint - margin else current


class SharedStrikes:
    """One strike subscription for every options track (see the module text)."""

    def __init__(
        self,
        universe: OptionsUniverse,
        feed: Any,
        each_side: int,
        clock: Callable[[], datetime] = utc_now,
        margin: float = HYSTERESIS_POINTS,
        min_change: timedelta = MIN_ATM_CHANGE,
        group: str = STRIKES_GROUP,  # websocket group; two strike sets must never share one
    ) -> None:
        self.group = group
        self.universe = universe
        self.feed = feed
        self.each_side = each_side
        self.clock = clock
        self.margin = margin
        self.min_change = min_change
        self.atm: float | None = None
        self.tokens: list[str] = []
        self.changes = 0  # how often the ATM moved (shown in tests / logs)
        self._changed_at: datetime | None = None
        self._required: dict[str, set[str]] = {}
        self._lock = threading.RLock()

    def same_universe(self, universe: OptionsUniverse) -> bool:
        return (universe.expiry == self.universe.expiry and universe.index.token == self.universe.index.token
                and universe.future.token == self.universe.future.token)

    def subscribe_base(self) -> None:
        """Futures and index prices (QUOTE mode). Same group names for every track."""
        if self.feed is None:
            return
        self.feed.set_group(FUTURES_GROUP, QUOTE_MODE, NSE_FO, [self.universe.future.token])
        self.feed.set_group(INDEX_GROUP, QUOTE_MODE, NSE_CM, [self.universe.index.token])

    def require(self, owner: str, tokens: Iterable[str]) -> None:
        """Tokens `owner` must see (held option, option being bought). Added at once."""
        with self._lock:
            wanted = {t for t in tokens if t}
            if self._required.get(owner, set()) == wanted:
                return
            self._required[owner] = wanted
            if self.atm is not None and not wanted.issubset(self.tokens):
                self._apply(self.atm)

    def update(self, spot: float | None, now: datetime | None = None, force: bool = False) -> bool:
        """Spot moved: maybe move the ATM. Returns True if the subscription changed."""
        if spot is None or spot <= 0:
            return False
        now = ensure_utc(now or self.clock())
        with self._lock:
            target = hysteresis_atm(self.universe.strikes, spot, self.atm, self.margin)
            if self.atm is None or force:
                return self._apply(target, now)
            if target != self.atm and (self._changed_at is None or now - self._changed_at >= self.min_change):
                return self._apply(target, now)
            return False

    def _apply(self, atm: float, now: datetime | None = None) -> bool:
        tokens = {o.token for o in self.universe.strikes_around(atm, self.each_side)}
        for wanted in self._required.values():
            tokens |= wanted
        new_tokens = sorted(tokens)
        if atm == self.atm and new_tokens == self.tokens:
            return False
        if atm != self.atm and self.atm is not None:  # the first subscription is not a "move"
            self.changes += 1
            self._changed_at = ensure_utc(now or self.clock())
        self.atm, self.tokens = atm, new_tokens
        if self.feed is not None:
            self.feed.set_group(self.group, SNAP_QUOTE_MODE, NSE_FO, self.tokens)
        logger.info("OPTIONS strikes (shared by all options tracks): ATM %g, %d tokens", atm, len(new_tokens))
        return True


class SharedLtpPoller:
    """Read-only index LTP for all options tracks: at most one request every 5 seconds."""

    def __init__(
        self,
        fetch: Callable[[], float | None],
        min_interval: timedelta = LTP_MIN_INTERVAL,
        max_age: timedelta = LTP_MAX_AGE,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        if min_interval < timedelta(seconds=5):
            raise ValueError("the LTP fallback may ask at most once every 5 seconds")
        self.fetch = fetch
        self.min_interval = min_interval
        self.max_age = max_age
        self.clock = clock
        self.requests = 0
        self.value: float | None = None
        self.value_at: datetime | None = None
        self._asked_at: datetime | None = None
        self._lock = threading.Lock()

    def __call__(self) -> float | None:
        return self.get()

    def get(self) -> float | None:
        now = ensure_utc(self.clock())
        with self._lock:
            if self._asked_at is not None and now - self._asked_at < self.min_interval:
                return self._fresh(now)
            self._asked_at = now
            self.requests += 1
            try:
                value = self.fetch()
            except Exception as exc:
                logger.warning("Options: index LTP fallback failed: %s", exc)
                return self._fresh(now)
            if value is not None and value > 0:
                self.value, self.value_at = float(value), now
            return self._fresh(now)

    def _fresh(self, now: datetime) -> float | None:
        if self.value is None or self.value_at is None or now - self.value_at > self.max_age:
            return None
        return self.value


class OptionsShared:
    """Created once per trader start and handed to every options track."""

    def __init__(self) -> None:
        self.strikes: SharedStrikes | None = None
        self.ltp: SharedLtpPoller | None = None
