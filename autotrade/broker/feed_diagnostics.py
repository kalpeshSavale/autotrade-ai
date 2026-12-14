"""Network diagnostics for a price feed outage (14 Dec 2026 fix).

When the websocket cannot connect we want to know WHY: is our internet down,
or only Angel One's feed host? Each diagnosis does, with short time limits:
  1. a DNS lookup of the feed host (smartapisocket.angelone.in),
  2. a TCP connect test to it on port 443,
  3. the same TCP test to Angel One's REST API host (apiconnect.angelone.in) as
     a control: on 14 Dec the REST API worked while the feed did not.
The verdict is one of:
  "network OK / feed host reachable"   (the websocket service itself refuses us)
  "network OK / feed host unreachable" (internet fine, only the feed host fails)
  "network DOWN / feed host unreachable"
These are plain socket connects: nothing is sent, no login, no order route.
Run it in a background thread (DNS can hang longer than any timeout we set).
"""

from __future__ import annotations

import logging
import socket
import time
from typing import Any, Callable
from urllib.parse import urlparse

from pydantic import BaseModel
from SmartApi.smartConnect import SmartConnect
from SmartApi.smartWebSocketV2 import SmartWebSocketV2

logger = logging.getLogger(__name__)

FEED_HOST = urlparse(SmartWebSocketV2.ROOT_URI).hostname or "smartapisocket.angelone.in"
API_HOST = urlparse(SmartConnect._rootUrl).hostname or "apiconnect.angelone.in"  # noqa: SLF001
PORT = 443
TIMEOUT_SECONDS = 5.0

NETWORK_OK_FEED_OK = "network OK / feed host reachable"
NETWORK_OK_FEED_UNREACHABLE = "network OK / feed host unreachable"
NETWORK_DOWN = "network DOWN / feed host unreachable"


def _ms(value: float | None) -> str:
    return f" ({value:.0f} ms)" if value is not None else ""


class HostCheck(BaseModel):
    host: str
    port: int = PORT
    dns_ok: bool = False
    addresses: list[str] = []
    dns_error: str = ""
    dns_ms: float | None = None
    tcp_ok: bool = False
    tcp_error: str = ""
    tcp_ms: float | None = None

    def text(self) -> str:
        dns = (f"DNS {', '.join(self.addresses[:3])}{_ms(self.dns_ms)}" if self.dns_ok
               else f"DNS FAILED ({self.dns_error})")
        if self.tcp_ok:
            tcp = f"TCP {self.port} connected{_ms(self.tcp_ms)}"
        else:
            tcp = f"TCP {self.port} FAILED ({self.tcp_error})" if self.dns_ok else f"TCP {self.port} not tried"
        return f"{self.host}: {dns}; {tcp}"


class FeedDiagnosis(BaseModel):
    feed: HostCheck
    control: HostCheck
    verdict: str

    def lines(self) -> list[str]:
        return [f"Diagnosis: {self.verdict}", f"Feed host {self.feed.text()}",
                f"REST API host {self.control.text()}"]


def _error(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"[:120]


def check_host(host: str, port: int = PORT, timeout: float = TIMEOUT_SECONDS,
               resolve: Callable[..., Any] = socket.getaddrinfo,
               connect: Callable[..., Any] = socket.create_connection,
               clock: Callable[[], float] = time.perf_counter) -> HostCheck:
    """DNS lookup, then a TCP connect (closed at once). Never raises."""
    result = HostCheck(host=host, port=port)
    started = clock()
    try:
        infos = resolve(host, port, type=socket.SOCK_STREAM)
        result.addresses = sorted({str(info[4][0]) for info in infos})
        result.dns_ok = bool(result.addresses)
        if not result.dns_ok:
            result.dns_error = "no addresses"
    except Exception as exc:  # noqa: BLE001 - a diagnosis must never raise
        result.dns_error = _error(exc)
    result.dns_ms = (clock() - started) * 1000
    if not result.dns_ok:
        return result
    started = clock()
    try:
        connection = connect((host, port), timeout=timeout)
        try:
            connection.close()
        except Exception:  # noqa: BLE001
            pass
        result.tcp_ok = True
    except Exception as exc:  # noqa: BLE001 - e.g. TimeoutError / WinError 10060
        result.tcp_error = _error(exc)
    result.tcp_ms = (clock() - started) * 1000
    return result


def verdict(feed: HostCheck, control: HostCheck) -> str:
    if feed.tcp_ok:
        return NETWORK_OK_FEED_OK
    if control.tcp_ok:
        return NETWORK_OK_FEED_UNREACHABLE
    return NETWORK_DOWN


def diagnose(check: Callable[[str], HostCheck] = check_host,
             feed_host: str = FEED_HOST, control_host: str = API_HOST) -> FeedDiagnosis:
    """Run both host checks and log the result. Never raises."""
    feed, control = check(feed_host), check(control_host)
    result = FeedDiagnosis(feed=feed, control=control, verdict=verdict(feed, control))
    logger.warning("Price feed diagnosis: %s | %s | %s", result.verdict, feed.text(), control.text())
    return result
