"""Live prices from Angel One's SmartWebSocketV2 (market data ONLY).

This websocket can only stream prices; it has no way to place orders.
(Angel One's separate order-update websocket is not used anywhere.)

How it works:
* start() opens the websocket in a background thread and subscribes to all
  tokens in QUOTE mode (price + day volume).
* Every message is put on a queue; the main loop calls drain() to take them.
* Other parts (the options track) can add extra subscription GROUPS with
  set_group(): their own mode, exchange segment and tokens. Groups are
  re-subscribed after every reconnect and can be changed while running
  (only the difference is subscribed/unsubscribed).
* The SDK's own reconnect logic is switched off (max_retry_attempt=0) because
  it sleeps inside the network thread. (That is why the SDK logs "Connection
  closed due to max retry attempts reached" on every drop, e.g. 11 Dec 11:05.)
  Instead the main loop sees `alive == False` and calls reconnect(), with
  growing waits between tries, for as long as the market is open.
* reconnect() always builds a NEW websocket. With `refresh_session` (set by the
  trader) it first logs in again for a FRESH feed token (at most once a minute,
  see FeedSessionRefresher); if that login fails, the old tokens are used.
* 11 Dec 2026 fix: the SDK keeps (and later appends to) the token lists we pass
  to subscribe(), so every reconnect made our groups bigger (options_futures:
  1 -> 3 -> 5 -> 7 tokens). We now always pass the SDK a COPY.
* 14 Dec 2026 fix: full_restart() is the escalation after 10 minutes without
  prices (engine/feed_health.py): it ALWAYS logs in again (not limited to once a
  minute), takes a new feed token and opens a new socket, and says if the
  login worked.
"""

from __future__ import annotations

import logging
import queue
import threading
import time
from functools import partial
from typing import Any, Callable

from SmartApi.smartWebSocketV2 import SmartWebSocketV2

from autotrade.broker.session import BrokerSession

logger = logging.getLogger(__name__)

QUOTE_MODE = 2  # SmartWebSocketV2.QUOTE
NSE_CM = 1  # SmartWebSocketV2.NSE_CM (NSE cash market)
CORRELATION_ID = "autotrade1"  # max 10 characters, echoed back in error replies
MAX_QUEUE = 200_000


class FeedSessionRefresher:
    """Fresh feed token for each reconnect: a new login at most every `min_interval`
    seconds; in between, the newest session is reused."""

    def __init__(self, login_again: Callable[[BrokerSession], BrokerSession], session: BrokerSession,
                 min_interval: float = 60.0, clock: Callable[[], float] = time.monotonic) -> None:
        self.login_again = login_again
        self.session = session
        self.min_interval = min_interval
        self.clock = clock
        self.logins = 0
        self._last: float | None = None

    def __call__(self, force: bool = False) -> BrokerSession:
        """force=True: log in again even if the last login was less than a minute ago."""
        now = self.clock()
        if not force and self._last is not None and now - self._last < self.min_interval:
            return self.session
        self._last = now
        self.session = self.login_again(self.session)
        self.logins += 1
        logger.info("Price feed: logged in again for a fresh feed token")
        return self.session


class MarketFeed:
    def __init__(
        self,
        session: BrokerSession,
        api_key: str,
        tokens: list[str],
        ws_factory: Callable[..., Any] = SmartWebSocketV2,
        refresh_session: Callable[[], BrokerSession] | None = None,
    ) -> None:
        if not tokens:
            raise ValueError("No tokens to subscribe to")
        self._session = session
        self._api_key = api_key
        self.tokens = list(tokens)
        self._ws_factory = ws_factory
        self.refresh_session = refresh_session
        self.session_refreshes = 0
        self._queue: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=MAX_QUEUE)
        self._ws: Any = None
        self._thread: threading.Thread | None = None
        self.connected = False
        self.connects = 0
        self.dropped = 0
        self.last_error: str = ""
        # name -> (mode, exchange_type, tokens)
        self.groups: dict[str, tuple[int, int, list[str]]] = {}

    # ------------------------------------------------------------ control

    def start(self) -> None:
        ws = self._ws_factory(
            self._session.jwt_token.get_secret_value(), self._api_key,
            self._session.client_code, self._session.feed_token.get_secret_value(),
            max_retry_attempt=0,
        )
        ws.input_request_dict = {}  # the SDK shares this dict between instances; give each its own
        # Each callback knows which websocket it belongs to, so a late message
        # from an old (replaced) connection can't confuse the new one.
        ws.on_open = partial(self._on_open, ws)
        ws.on_data = self._on_data
        ws.on_error = partial(self._on_error, ws)
        ws.on_close = partial(self._on_close, ws)
        # SDK bug: websocket-client calls _on_close(wsapp, code, reason) but the SDK's
        # method only accepts (wsapp), which printed an "error from callback" at 15:30.
        ws._on_close = lambda wsapp, *_args: ws.on_close(wsapp)
        self._ws = ws
        self.connects += 1
        self._thread = threading.Thread(target=self._run, args=(ws,), name="market-feed", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self.connected = False
        ws, self._ws = self._ws, None
        if ws is not None:
            try:
                ws.close_connection()
            except Exception as exc:
                logger.debug("close_connection failed: %s", exc)

    def reconnect(self) -> None:
        """Close the old websocket and open a NEW one (with fresh tokens when possible)."""
        self.stop()
        if self.refresh_session is not None:
            try:
                self._session = self.refresh_session()
                self.session_refreshes += 1
            except Exception as exc:  # keep the old tokens; the next reconnect tries again
                logger.warning("Fresh feed token not available (%s); reconnecting with the old one", exc)
        self.start()

    def full_restart(self) -> str | None:
        """Escalation (feed down 10 minutes): close the socket, FRESH login + new feed token
        (always, not rate-limited), new socket. Returns None if the login worked, else the
        error text (the new socket then uses the old tokens)."""
        self.stop()
        error: str | None = "no login function"
        if self.refresh_session is not None:
            try:
                if isinstance(self.refresh_session, FeedSessionRefresher):
                    self._session = self.refresh_session(force=True)
                else:
                    self._session = self.refresh_session()
                self.session_refreshes += 1
                error = None
            except Exception as exc:
                error = f"{type(exc).__name__}: {exc}"[:200]
                logger.warning("Price feed full restart: fresh login failed (%s)", error)
        self.start()
        return error

    def set_group(self, name: str, mode: int, exchange_type: int, tokens: list[str]) -> None:
        """Add or change an extra subscription group (e.g. the options strikes).
        Several groups may list the same token (options_c and options_c3 watch the
        same strikes): a token is only unsubscribed when NO group needs it any more."""
        old_mode, old_exchange, old_tokens = self.groups.get(name, (mode, exchange_type, []))
        new_tokens = sorted(set(tokens))
        self.groups[name] = (mode, exchange_type, new_tokens)
        ws = self._ws
        if ws is None or not self.connected:
            return  # subscribed in _on_open
        same = (old_mode, old_exchange) == (mode, exchange_type)
        removed = sorted(set(old_tokens) - set(new_tokens)) if same else list(old_tokens)
        removed = sorted(set(removed) - self._tokens_of_others(name, old_mode, old_exchange))
        added = sorted(set(new_tokens) - set(old_tokens)) if same else new_tokens
        if removed:
            ws.unsubscribe(CORRELATION_ID, old_mode, [{"exchangeType": old_exchange, "tokens": list(removed)}])
        if added:
            ws.subscribe(CORRELATION_ID, mode, [{"exchangeType": exchange_type, "tokens": list(added)}])

    def _tokens_of_others(self, name: str, mode: int, exchange_type: int) -> set[str]:
        """Tokens that OTHER groups (same mode and segment) still need."""
        return {t for other, (m, e, tokens) in self.groups.items()
                if other != name and (m, e) == (mode, exchange_type) for t in tokens}

    @property
    def alive(self) -> bool:
        return self.connected and self._thread is not None and self._thread.is_alive()

    def drain(self, timeout: float = 0.5, limit: int = 20_000) -> list[dict[str, Any]]:
        """Wait up to `timeout` seconds for the first message, then take what's queued."""
        try:
            items = [self._queue.get(timeout=timeout)]
        except queue.Empty:
            return []
        while len(items) < limit:
            try:
                items.append(self._queue.get_nowait())
            except queue.Empty:
                break
        return items

    # ------------------------------------------------------------ SDK callbacks (network thread)

    def _run(self, ws: Any) -> None:
        try:
            ws.connect()  # blocks until the connection closes
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"[:200]
            logger.warning("Market feed stopped: %s", self.last_error)
        finally:
            if ws is self._ws:
                self.connected = False

    def _on_open(self, ws: Any, *_args: Any) -> None:
        if ws is not self._ws:
            return
        self.connected = True
        self.last_error = ""
        # Copies: the SDK keeps these lists and appends other groups' tokens to them.
        ws.subscribe(CORRELATION_ID, QUOTE_MODE, [{"exchangeType": NSE_CM, "tokens": list(self.tokens)}])
        for name, (mode, exchange_type, tokens) in self.groups.items():
            if not tokens:
                continue
            try:  # a problem with an extra group must never affect the equity subscription
                ws.subscribe(CORRELATION_ID, mode, [{"exchangeType": exchange_type, "tokens": list(tokens)}])
                logger.info("Market feed group %s: %d tokens", name, len(tokens))
            except Exception as exc:
                logger.warning("Market feed group %s could not subscribe: %s", name, exc)
        logger.info("Market feed connected, subscribed to %d tokens", len(self.tokens))

    def _on_data(self, wsapp: Any, message: Any) -> None:
        try:
            self._queue.put_nowait(message)
        except queue.Full:
            self.dropped += 1

    def _on_error(self, ws: Any, *args: Any) -> None:
        if ws is not self._ws:
            return
        self.connected = False
        self.last_error = " ".join(str(a) for a in args)[:200]
        logger.warning("Market feed error: %s", self.last_error)

    def _on_close(self, ws: Any, *_args: Any) -> None:
        if ws is not self._ws:
            return
        self.connected = False
        logger.info("Market feed closed")
