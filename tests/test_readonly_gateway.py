"""The gateway and the route guard must block every order/GTT/EDIS call.

No test here touches the network: the SDK's HTTP function is replaced with
one that fails the test if it is ever reached.
"""

from typing import Any
from unittest.mock import MagicMock

import pytest
import SmartApi.smartConnect as sdk_module
from SmartApi.smartConnect import SmartConnect

from autotrade.broker import readonly_gateway as gw
from autotrade.errors import LiveTradingDisabledError

ORDER_METHOD_CALLS: dict[str, tuple[Any, ...]] = {
    "placeOrder": ({"tradingsymbol": "SBIN-EQ", "quantity": "1"},),
    "placeOrderFullResponse": ({"tradingsymbol": "SBIN-EQ", "quantity": "1"},),
    "modifyOrder": ({"orderid": "1", "variety": "NORMAL"},),
    "cancelOrder": ("1", "NORMAL"),
    "convertPosition": ({"symboltoken": "3045"},),
    "gttCreateRule": ({"tradingsymbol": "SBIN-EQ"},),
    "gttModifyRule": ({"id": "1"},),
    "gttCancelRule": ({"id": "1"},),
    "verifyDis": ({},),
    "generateTPIN": ({},),
    "getTranStatus": ({},),
    "individual_order_details": ("abc",),
    "make_authenticated_get_request": ("https://example.invalid", "token"),
}


@pytest.fixture
def no_network(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """Make any real HTTP attempt by the SDK fail loudly."""
    explode = MagicMock(side_effect=AssertionError("network call attempted"))
    monkeypatch.setattr(sdk_module.requests, "request", explode)
    monkeypatch.setattr(sdk_module.requests, "get", explode)
    monkeypatch.setattr(sdk_module, "get", explode, raising=False)
    return explode


@pytest.fixture
def real_client(tmp_path, monkeypatch: pytest.MonkeyPatch, no_network: MagicMock) -> SmartConnect:
    """A real SmartConnect object (no network). Its constructor creates a logs/
    folder in the current directory, so run it inside a temp folder."""
    monkeypatch.chdir(tmp_path)
    return SmartConnect(api_key="test-key")


# ---------- Layer 1: the gateway's method allowlist ----------

@pytest.mark.parametrize("name", ["placeOrder", "modifyOrder", "cancelOrder", "placeOrderFullResponse",
                                  "convertPosition", "gttCreateRule", "orderBook", "anything_else"])
def test_gateway_refuses_non_allowlisted_attributes(name: str) -> None:
    client = MagicMock()
    gateway = gw.ReadOnlyGateway(client=client)
    with pytest.raises(LiveTradingDisabledError):
        getattr(gateway, name)
    getattr(client, name).assert_not_called()


def test_gateway_call_helper_refuses_blocked_methods() -> None:
    client = MagicMock()
    gateway = gw.ReadOnlyGateway(client=client)
    for name in ("placeOrder", "modifyOrder", "cancelOrder"):
        with pytest.raises(LiveTradingDisabledError):
            gateway._call(name, {})
        getattr(client, name).assert_not_called()


def test_gateway_allowed_methods_pass_through_to_mock() -> None:
    client = MagicMock()
    client.ltpData.return_value = {"status": True, "data": {"ltp": 812.5}}
    gateway = gw.ReadOnlyGateway(client=client)

    assert gateway.ltp_data("NSE", "SBIN-EQ", "3045")["data"]["ltp"] == 812.5
    client.ltpData.assert_called_once_with("NSE", "SBIN-EQ", "3045")

    gateway.login("C1", "pin", "123456")
    gateway.get_feed_token()
    gateway.get_candle_data({"exchange": "NSE"})
    gateway.get_market_data("LTP", {"NSE": ["3045"]})
    gateway.search_scrip("NSE", "SBIN")
    gateway.logout("C1")
    client.generateSession.assert_called_once()
    client.terminateSession.assert_called_once_with("C1")


def test_instance_guard_blocks_order_routes_on_mock_client() -> None:
    client = MagicMock()
    inner_request = client._request
    gateway = gw.ReadOnlyGateway(client=client)
    with pytest.raises(LiveTradingDisabledError):
        gateway._client._request("api.order.place", "POST", {})
    inner_request.assert_not_called()
    gateway._client._request("api.ltp.data", "POST", {})
    inner_request.assert_called_once_with("api.ltp.data", "POST", {})


# ---------- Layer 2: the route guard on the real SDK class ----------

def test_class_guard_is_installed_on_import() -> None:
    assert getattr(SmartConnect, "_autotrade_guarded", False) is True


@pytest.mark.parametrize("method_name", sorted(ORDER_METHOD_CALLS))
def test_raw_sdk_order_methods_are_blocked_by_route_guard(
    method_name: str, real_client: SmartConnect, no_network: MagicMock
) -> None:
    """Even calling the raw SDK object directly cannot send an order."""
    with pytest.raises(LiveTradingDisabledError):
        getattr(real_client, method_name)(*ORDER_METHOD_CALLS[method_name])
    no_network.assert_not_called()


def test_gateway_wrapping_real_client_still_blocks(real_client: SmartConnect, no_network: MagicMock) -> None:
    gateway = gw.ReadOnlyGateway(client=real_client)
    with pytest.raises(LiveTradingDisabledError):
        gateway.placeOrder({})
    with pytest.raises(LiveTradingDisabledError):
        gateway._client.placeOrder({"tradingsymbol": "SBIN-EQ"})
    with pytest.raises(LiveTradingDisabledError):
        gateway._client.modifyOrder({"orderid": "1"})
    with pytest.raises(LiveTradingDisabledError):
        gateway._client.cancelOrder("1", "NORMAL")
    no_network.assert_not_called()


def test_every_sdk_route_outside_allowlist_is_blocked(real_client: SmartConnect, no_network: MagicMock) -> None:
    """Any route in the SDK (including ones added in future SDK versions) that
    is not on our allowlist is refused."""
    blocked = set(SmartConnect._routes) - gw.ALLOWED_ROUTES
    assert gw.BLOCKED_ROUTES <= set(SmartConnect._routes) | gw.BLOCKED_ROUTES
    assert {"api.order.place", "api.order.modify", "api.order.cancel"} <= blocked
    for route in blocked:
        with pytest.raises(LiveTradingDisabledError):
            real_client._request(route, "POST", {})
    no_network.assert_not_called()


def test_allowed_route_reaches_http_layer(real_client: SmartConnect, no_network: MagicMock) -> None:
    """Sanity check: an allowed read-only route passes the guard (and then hits
    our fake network, proving the guard isn't simply blocking everything)."""
    with pytest.raises(AssertionError, match="network call attempted"):
        real_client.ltpData("NSE", "SBIN-EQ", "3045")
    assert no_network.call_count == 1


def test_allowlists_and_blocklists_do_not_overlap() -> None:
    assert not gw.ALLOWED_SDK_METHODS & gw.BLOCKED_SDK_METHODS
    assert not gw.ALLOWED_ROUTES & gw.BLOCKED_ROUTES


def test_install_class_guard_is_idempotent() -> None:
    before = SmartConnect._request
    gw.install_class_guard(SmartConnect)
    assert SmartConnect._request is before
