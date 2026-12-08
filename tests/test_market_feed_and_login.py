"""Read-only login session and the websocket price feed, with fake SDK objects."""

import threading
from unittest.mock import MagicMock

import pytest
from pydantic import SecretStr

from autotrade.broker.market_feed import CORRELATION_ID, NSE_CM, QUOTE_MODE, MarketFeed
from autotrade.broker.readonly_gateway import ReadOnlyGateway
from autotrade.broker.session import BrokerSession, LoginError, login
from autotrade.config import Settings
from autotrade.errors import LiveTradingDisabledError
from tests.conftest import FAKE_SECRETS

GOOD_LOGIN = {"status": True, "data": {"jwtToken": "Bearer fake-jwt", "feedToken": "fake-feed"}}


def gateway_with(response) -> ReadOnlyGateway:
    client = MagicMock()
    client.generateSession.return_value = response
    client.getfeedToken.return_value = "fake-feed"
    return ReadOnlyGateway(client=client)


# ---------- login ----------

def test_login_returns_hidden_tokens(settings) -> None:
    gateway = gateway_with(GOOD_LOGIN)
    session = login(settings, gateway_factory=lambda key: gateway, totp_factory=lambda s: "123456")
    assert session.jwt_token.get_secret_value() == "Bearer fake-jwt"
    assert session.feed_token.get_secret_value() == "fake-feed"
    assert "fake-jwt" not in repr(session) and "fake-feed" not in repr(session)
    assert session.client_code == FAKE_SECRETS["angel_client_code"]


def test_login_refused_raises_without_secrets(settings) -> None:
    gateway = gateway_with({"status": False, "errorcode": "AB1050",
                            "message": f"bad pin {FAKE_SECRETS['angel_pin']}"})
    with pytest.raises(LoginError) as err:
        login(settings, gateway_factory=lambda key: gateway, totp_factory=lambda s: "1")
    assert "AB1050" in str(err.value) and FAKE_SECRETS["angel_pin"] not in str(err.value)


def test_login_network_error_is_redacted(settings) -> None:
    def explode(key):
        raise ConnectionError(f"failed for key {key}")
    with pytest.raises(LoginError) as err:
        login(settings, gateway_factory=explode)
    assert FAKE_SECRETS["angel_api_key"] not in str(err.value)


def test_login_needs_angel_keys() -> None:
    with pytest.raises(LoginError, match="ANGEL_API_KEY"):
        login(Settings(_env_file=None))


def test_session_gateway_still_blocks_orders(settings) -> None:
    session = login(settings, gateway_factory=lambda key: gateway_with(GOOD_LOGIN),
                    totp_factory=lambda s: "1")
    with pytest.raises(LiveTradingDisabledError):
        session.gateway.placeOrder({})  # noqa: the gateway must refuse this


# ---------- market feed ----------

class FakeSocket:
    """Behaves like SmartWebSocketV2: connect() blocks until close_connection()."""

    instances: list["FakeSocket"] = []

    def __init__(self, auth_token, api_key, client_code, feed_token, max_retry_attempt=1):
        self.args = (auth_token, api_key, client_code, feed_token)
        self.max_retry_attempt = max_retry_attempt
        self.subscribed = []
        self.closed = threading.Event()
        self.opened = threading.Event()
        FakeSocket.instances.append(self)

    def connect(self):
        self.on_open("wsapp")
        self.opened.set()
        self.closed.wait(5)

    def subscribe(self, correlation_id, mode, token_list):
        self.subscribed.append((correlation_id, mode, token_list))

    def close_connection(self):
        self.closed.set()


@pytest.fixture
def feed():
    FakeSocket.instances = []
    session = BrokerSession(gateway=MagicMock(), client_code="C1",
                            jwt_token=SecretStr("Bearer j"), feed_token=SecretStr("f"))
    f = MarketFeed(session, "api", ["3045", "1594"], ws_factory=FakeSocket)
    yield f
    f.stop()


def test_feed_connects_and_subscribes_in_quote_mode(feed) -> None:
    feed.start()
    ws = FakeSocket.instances[0]
    assert ws.opened.wait(2)
    assert ws.args == ("Bearer j", "api", "C1", "f") and ws.max_retry_attempt == 0
    assert ws.subscribed == [(CORRELATION_ID, QUOTE_MODE, [{"exchangeType": NSE_CM, "tokens": ["3045", "1594"]}])]
    assert feed.alive and feed.connects == 1


def test_feed_queues_messages_and_drains_them(feed) -> None:
    feed.start()
    FakeSocket.instances[0].opened.wait(2)
    for n in range(3):
        FakeSocket.instances[0].on_data("wsapp", {"n": n})
    assert [m["n"] for m in feed.drain(timeout=0.1)] == [0, 1, 2]
    assert feed.drain(timeout=0.01) == []


def test_feed_error_marks_it_dead_and_reconnect_makes_a_new_socket(feed) -> None:
    feed.start()
    old = FakeSocket.instances[0]
    old.opened.wait(2)
    old.on_error("Max retry attempt reached", "Connection closed")
    assert not feed.alive and "Connection closed" in feed.last_error
    feed.reconnect()
    new = FakeSocket.instances[1]
    assert new.opened.wait(2) and feed.alive and feed.connects == 2
    assert old.closed.is_set()
    old.on_close("wsapp")  # a late callback from the OLD socket must not kill the new one
    assert feed.alive


def test_feed_stop_closes_socket(feed) -> None:
    feed.start()
    FakeSocket.instances[0].opened.wait(2)
    feed.stop()
    assert FakeSocket.instances[0].closed.is_set() and not feed.alive


def test_feed_needs_tokens() -> None:
    with pytest.raises(ValueError):
        MarketFeed(MagicMock(), "api", [])
