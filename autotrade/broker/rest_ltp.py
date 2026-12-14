"""ONE read-only REST price poller for the whole trader (14 Dec 2026 fix).

While the websocket price feed is down, open paper positions (equity and
options) are still checked for stop-loss / target / time stop with prices
from Angel One's REST API. To stay inside the shared request budget
(broker/api_budget.py), ALL wanted prices come from ONE background thread:
  * at most one request every 5 seconds (getMarketData in LTP mode, which
    returns every wanted instrument in a single call; read-only, allowlisted);
  * only while somebody wants prices (want(owner, keys)); otherwise it is idle;
  * a request is never made by the trading threads themselves, so a slow
    answer (up to the gateway's 15 s time limit) can never delay an exit
    check: they only read the latest prices (latest()).
A price older than 30 seconds is not returned.
"""

from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta
from typing import Any, Callable, Iterable

from autotrade.broker.api_budget import calling_as
from autotrade.log_redaction import short_error
from autotrade.timeutils import ensure_utc, utc_now

logger = logging.getLogger(__name__)

MIN_INTERVAL_SECONDS = 5.0
MAX_AGE = timedelta(seconds=30)
REST_SOURCE = "REST fallback"  # shown on exits: "price source: REST fallback"

Key = tuple[str, str]  # (exchange, token), e.g. ("NSE", "3045") or ("NFO", "43123")
Fetch = Callable[[dict[str, list[str]]], dict[Key, float]]


def market_data_ltp(gateway: Any) -> Fetch:
    """Fetch function: ONE getMarketData("LTP", {"NSE": [...], "NFO": [...]}) call."""
    def fetch(groups: dict[str, list[str]]) -> dict[Key, float]:
        with calling_as("rest_ltp_fallback"):
            response = gateway.get_market_data("LTP", groups)
        data = (response or {}).get("data") or {}
        prices: dict[Key, float] = {}
        for row in data.get("fetched") or []:
            try:
                ltp = float(row["ltp"])
                key = (str(row["exchange"]), str(row["symbolToken"]))
            except (KeyError, TypeError, ValueError):
                continue
            if ltp > 0:
                prices[key] = ltp
        return prices

    return fetch


class RestLtpPoller:
    def __init__(self, fetch: Fetch, interval_seconds: float = MIN_INTERVAL_SECONDS,
                 max_age: timedelta = MAX_AGE, clock: Callable[[], datetime] = utc_now) -> None:
        if interval_seconds < MIN_INTERVAL_SECONDS:
            raise ValueError("the REST price fallback may ask at most once every 5 seconds")
        self.fetch = fetch
        self.interval = interval_seconds
        self.max_age = max_age
        self.clock = clock
        self.requests = 0
        self.failures = 0
        self._wanted: dict[str, set[Key]] = {}
        self._prices: dict[Key, tuple[float, datetime]] = {}
        self._asked_at: datetime | None = None
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def want(self, owner: str, keys: Iterable[Key]) -> None:
        """Set the instruments `owner` needs prices for (empty: none any more)."""
        wanted = {(str(e), str(t)) for e, t in keys if t}
        with self._lock:
            if wanted:
                self._wanted[owner] = wanted
            else:
                self._wanted.pop(owner, None)

    @property
    def active(self) -> bool:
        with self._lock:
            return bool(self._wanted)

    def latest(self, exchange: str, token: str) -> tuple[float, datetime] | None:
        """(price, fetched at) if fetched within max_age, else None. Never makes a request."""
        with self._lock:
            found = self._prices.get((str(exchange), str(token)))
        if found is None or ensure_utc(self.clock()) - found[1] > self.max_age:
            return None
        return found

    def poll_once(self) -> int:
        """One request for every wanted instrument (if 5 s have passed). Returns prices received."""
        now = ensure_utc(self.clock())
        with self._lock:
            keys = set().union(*self._wanted.values()) if self._wanted else set()
            if not keys or (self._asked_at is not None
                            and (now - self._asked_at).total_seconds() < self.interval):
                return 0
            self._asked_at = now
        groups: dict[str, list[str]] = {}
        for exchange, token in sorted(keys):
            groups.setdefault(exchange, []).append(token)
        self.requests += 1
        try:
            prices = self.fetch(groups)
        except Exception as exc:  # budget full, timeout, network: try again in 5 s
            self.failures += 1
            logger.warning("REST price fallback failed: %s", short_error(exc))
            return 0
        at = ensure_utc(self.clock())
        with self._lock:
            for key, price in prices.items():
                self._prices[key] = (price, at)
        return len(prices)

    # ------------------------------------------------------------ background thread

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, name="rest-ltp", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)

    def _loop(self) -> None:
        while not self._stop.wait(1.0):
            try:
                self.poll_once()
            except Exception as exc:  # pragma: no cover - never let the thread die
                logger.warning("REST price poller error: %s", exc)
