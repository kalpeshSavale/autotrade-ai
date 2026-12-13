"""Read-only login to Angel One, returning the tokens the live price feed needs.

The tokens are kept as SecretStr, so they show as '**********' if printed.
Error messages are scrubbed of secret values before they are shown.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

import pyotp
from pydantic import SecretStr

from autotrade.broker.readonly_gateway import ReadOnlyGateway
from autotrade.config import Settings
from autotrade.log_redaction import register_secrets
from autotrade.setup_check import missing_keys, redact


class LoginError(RuntimeError):
    """Login to Angel One failed (message never contains secrets)."""


@dataclass(frozen=True)
class BrokerSession:
    gateway: ReadOnlyGateway
    client_code: str
    jwt_token: SecretStr  # "Bearer ..." — used by the websocket feed
    feed_token: SecretStr

    def logout(self) -> None:
        try:
            self.gateway.logout(self.client_code)
        except Exception:
            pass  # logging out is best-effort


def login(
    settings: Settings,
    gateway_factory: Callable[[str], ReadOnlyGateway] | None = None,
    totp_factory: Callable[[str], str] = lambda secret: pyotp.TOTP(secret).now(),
) -> BrokerSession:
    """Log in through the read-only gateway. Raises LoginError on any problem
    (including no answer within BROKER_TIMEOUT_SECONDS)."""
    if gateway_factory is None:
        timeout = settings.broker_timeout_seconds
        gateway_factory = lambda key: ReadOnlyGateway(api_key=key, timeout_seconds=timeout)  # noqa: E731
    missing = [k for k in missing_keys(settings) if k.startswith("ANGEL_")]
    if missing:
        raise LoginError(f"Missing in .env: {', '.join(missing)}")
    assert settings.angel_api_key and settings.angel_pin and settings.angel_totp_secret
    assert settings.angel_client_code
    try:
        gateway = gateway_factory(settings.angel_api_key.get_secret_value())
        response: Any = gateway.login(
            settings.angel_client_code,
            settings.angel_pin.get_secret_value(),
            totp_factory(settings.angel_totp_secret.get_secret_value()),
        )
    except Exception as exc:
        raise LoginError(redact(f"{type(exc).__name__}: {exc}", settings)) from None

    return session_from_response(settings, gateway, response)


def relogin(settings: Settings, session: BrokerSession,
            totp_factory: Callable[[str], str] = lambda secret: pyotp.TOTP(secret).now()) -> BrokerSession:
    """Log in again on the SAME read-only gateway, for fresh jwt and feed tokens (used
    when the price feed reconnects). Raises LoginError; the caller keeps the old session."""
    assert settings.angel_pin and settings.angel_totp_secret and settings.angel_client_code
    try:
        response: Any = session.gateway.login(
            settings.angel_client_code, settings.angel_pin.get_secret_value(),
            totp_factory(settings.angel_totp_secret.get_secret_value()))
    except Exception as exc:
        raise LoginError(redact(f"{type(exc).__name__}: {exc}", settings)) from None
    return session_from_response(settings, session.gateway, response)


def session_from_response(settings: Settings, gateway: ReadOnlyGateway, response: Any) -> BrokerSession:
    """Check a login answer and build the session from its tokens."""
    if not isinstance(response, dict) or response.get("status") is not True:
        message = response.get("message", "") if isinstance(response, dict) else "unexpected response"
        code = response.get("errorcode", "") if isinstance(response, dict) else ""
        raise LoginError(redact(f"Login refused: {code} {message}".strip(), settings))

    data = response.get("data") or {}
    jwt = data.get("jwtToken")
    feed = gateway.get_feed_token() or data.get("feedToken")
    # From now on these tokens are masked in every log line and console message.
    register_secrets(jwt, feed, data.get("refreshToken"))
    if not jwt or not feed:
        raise LoginError("Login response had no jwtToken/feedToken")
    return BrokerSession(gateway=gateway, client_code=settings.angel_client_code,
                         jwt_token=SecretStr(str(jwt)), feed_token=SecretStr(str(feed)))
