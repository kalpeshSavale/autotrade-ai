"""The ONLY way the rest of the project may talk to Angel One SmartAPI.

Two independent safety layers (both must be broken before a real order could go out):

1. Method allowlist: ReadOnlyGateway only exposes a few read-only actions
   (login, feed token, candles, LTP, market quotes, scrip search, logout).
   Asking it for anything else, e.g. `gateway.placeOrder`, raises
   LiveTradingDisabledError.

2. Route guard: every SmartAPI SDK method sends its HTTP call through the
   SDK's internal `SmartConnect._request(route, ...)`. We wrap that function
   so only allowlisted route names get through. Even if some code got hold of
   the raw SDK client and called `client.placeOrder(...)`, the request is
   stopped before it reaches the network. The guard is installed on the
   SmartConnect class as soon as this module is imported, and again on each
   client instance the gateway uses.

Phase 1 is paper trading only. Do not add order routes to the allowlists.
"""

from __future__ import annotations

import functools
import threading
from typing import Any, Callable

from SmartApi.smartConnect import SmartConnect

from autotrade.broker.api_budget import installed_budget
from autotrade.errors import LiveTradingDisabledError

# --- Layer 1: SDK methods the gateway is allowed to call -------------------
ALLOWED_SDK_METHODS: frozenset[str] = frozenset(
    {
        "generateSession",  # login
        "getfeedToken",  # feed token for the websocket (no HTTP call)
        "getCandleData",
        "ltpData",
        "getMarketData",
        "searchScrip",
        "terminateSession",  # logout
    }
)

# --- Layer 2: SDK route names allowed through SmartConnect._request --------
ALLOWED_ROUTES: frozenset[str] = frozenset(
    {
        "api.login",
        "api.user.profile",  # called internally by generateSession
        "api.logout",
        "api.candle.data",
        "api.ltp.data",
        "api.market.data",
        "api.search.scrip",
    }
)

# Explicit blocklist. These are never allowed, even if someone edits the
# allowlists above by mistake. (Also used by the source-code scanning test.)
BLOCKED_SDK_METHODS: frozenset[str] = frozenset(
    {
        "placeOrder",
        "placeOrderFullResponse",
        "modifyOrder",
        "cancelOrder",
        "convertPosition",
        "gttCreateRule",
        "gttModifyRule",
        "gttCancelRule",
        "verifyDis",
        "generateTPIN",
        "getTranStatus",
        # These two skip _request and call the network directly:
        "individual_order_details",
        "make_authenticated_get_request",
    }
)

BLOCKED_ROUTES: frozenset[str] = frozenset(
    {
        "api.order.place",
        "api.order.placefullresponse",
        "api.order.modify",
        "api.order.cancel",
        "api.convert.position",
        "api.gtt.create",
        "api.gtt.modify",
        "api.gtt.cancel",
        "api.verifyDis",
        "api.generateTPIN",
        "api.getTranStatus",
        "api.individual.order.details",
    }
)

if ALLOWED_SDK_METHODS & BLOCKED_SDK_METHODS or ALLOWED_ROUTES & BLOCKED_ROUTES:
    raise LiveTradingDisabledError("Safety misconfiguration: an allowlist contains a blocked item.")


def check_route(route: str) -> None:
    """Raise LiveTradingDisabledError unless `route` is an allowed read-only route."""
    if route in BLOCKED_ROUTES or route not in ALLOWED_ROUTES:
        raise LiveTradingDisabledError(
            f"SmartAPI route {route!r} is blocked: Phase 1 is paper trading only."
        )


def _blocked_method(name: str) -> Callable[..., Any]:
    def _refuse(*_args: Any, **_kwargs: Any) -> Any:
        raise LiveTradingDisabledError(f"SmartAPI method {name!r} is blocked: paper trading only.")

    return _refuse


def install_class_guard(cls: type = SmartConnect) -> None:
    """Wrap `cls._request` with the route check and disable direct-network helpers.

    Safe to call more than once.
    """
    if getattr(cls, "_autotrade_guarded", False):
        return

    original_request = cls._request

    @functools.wraps(original_request)
    def guarded_request(self: Any, route: str, method: str, parameters: Any = None) -> Any:
        check_route(route)
        return original_request(self, route, method, parameters)

    cls._request = guarded_request
    for name in ("individual_order_details", "make_authenticated_get_request"):
        if hasattr(cls, name):
            setattr(cls, name, _blocked_method(name))
    cls._autotrade_guarded = True


def install_instance_guard(client: Any) -> None:
    """Wrap one client object's `_request` too (covers mocks and subclasses)."""
    original_request = client._request

    def guarded_request(route: str, method: str, parameters: Any = None) -> Any:
        check_route(route)
        return original_request(route, method, parameters)

    client._request = guarded_request


# Guard the real SDK class as soon as this module is imported.
install_class_guard(SmartConnect)


DEFAULT_TIMEOUT_SECONDS = 15.0


class BrokerTimeoutError(TimeoutError):
    """An Angel One call did not answer within the time limit (it is abandoned)."""


def call_with_timeout(fn: Callable[..., Any], timeout: float, name: str, *args: Any, **kwargs: Any) -> Any:
    """Run fn(*args) but give up after `timeout` seconds (BrokerTimeoutError).

    The call runs in a short-lived background thread, so even a call that hangs
    forever (a dead connection the HTTP timeout does not notice) can never block
    the caller for longer than `timeout`. The abandoned thread ends on its own."""
    result: dict[str, Any] = {}
    done = threading.Event()

    def run() -> None:
        try:
            result["value"] = fn(*args, **kwargs)
        except BaseException as exc:  # handed back to the caller below
            result["error"] = exc
        finally:
            done.set()

    worker = threading.Thread(target=run, name=f"broker-{name}", daemon=True)
    worker.start()
    if not done.wait(timeout):
        raise BrokerTimeoutError(f"Angel One call {name} gave no answer within {timeout:g}s")
    if "error" in result:
        raise result["error"]
    return result.get("value")


class ReadOnlyGateway:
    """Read-only access to SmartAPI. Anything not listed here is refused.

    Every call has a time limit (`timeout_seconds`): the SDK's HTTP timeout is set
    to it, AND the call is abandoned with BrokerTimeoutError if it takes longer."""

    def __init__(self, api_key: str | None = None, client: Any | None = None,
                 timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS) -> None:
        """Use `client` if given (tests pass a mock), otherwise build a SmartConnect."""
        if client is None:
            client = SmartConnect(api_key=api_key, timeout=timeout_seconds)
        install_instance_guard(client)
        self._client = client
        self.timeout_seconds = timeout_seconds

    def _call(self, sdk_method: str, *args: Any, **kwargs: Any) -> Any:
        if sdk_method in BLOCKED_SDK_METHODS or sdk_method not in ALLOWED_SDK_METHODS:
            raise LiveTradingDisabledError(f"SmartAPI method {sdk_method!r} is blocked.")
        method = getattr(self._client, sdk_method)
        if sdk_method == "getfeedToken":  # no network call
            return method(*args, **kwargs)
        budget = installed_budget()  # ONE request budget for the whole program (api_budget.py)
        if budget is not None:
            budget.acquire(sdk_method)
        return call_with_timeout(method, self.timeout_seconds, sdk_method, *args, **kwargs)

    # ---- allowed read-only actions ----
    def login(self, client_code: str, pin: str, totp: str) -> Any:
        return self._call("generateSession", client_code, pin, totp)

    def get_feed_token(self) -> Any:
        return self._call("getfeedToken")

    def get_candle_data(self, params: dict[str, Any]) -> Any:
        return self._call("getCandleData", params)

    def ltp_data(self, exchange: str, trading_symbol: str, symbol_token: str) -> Any:
        return self._call("ltpData", exchange, trading_symbol, symbol_token)

    def get_market_data(self, mode: str, exchange_tokens: dict[str, list[str]]) -> Any:
        return self._call("getMarketData", mode, exchange_tokens)

    def search_scrip(self, exchange: str, search_text: str) -> Any:
        return self._call("searchScrip", exchange, search_text)

    def logout(self, client_code: str) -> Any:
        return self._call("terminateSession", client_code)

    # ---- everything else is refused ----
    def __getattr__(self, name: str) -> Any:
        """Called only for names not defined above, e.g. gateway.placeOrder."""
        if name.startswith("__"):
            raise AttributeError(name)
        raise LiveTradingDisabledError(
            f"ReadOnlyGateway has no {name!r}: only read-only market data is allowed."
        )
