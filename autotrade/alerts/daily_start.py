"""Alerts for the daily auto-start (scripts\\start_trading_day.ps1).

The PowerShell start-up script cannot (and must not) read .env itself, so it
asks Python to send its Telegram messages:
  * scripts\\check_setup.py --alert   -> "setup checks FAILED" alert
  * scripts\\send_alert.py "text"     -> restart / gave-up alerts
Both use the helpers below. Messages never contain secrets: only check
names, the public IP address of this computer, and plain text.
"""

from __future__ import annotations

import ipaddress
import logging
from typing import Any, Callable, Iterable

import requests

from autotrade.alerts.telegram import TelegramApi, TelegramNotifier, alerts_configured
from autotrade.engine.market_hours import ist_clock
from autotrade.log_redaction import short_error
from autotrade.timeutils import IST, utc_now

logger = logging.getLogger(__name__)

MONGO_CHECK = "MongoDB ping + indexes"
ATLAS_CHECK = "Atlas access list"
ATLAS_ACTION = "Add current IP in Atlas → Network Access"
PUBLIC_IP_URLS = ("https://api.ipify.org", "https://checkip.amazonaws.com")
IP_TIMEOUT = 5.0  # seconds


def public_ip(get: Callable[..., Any] = requests.get, urls: Iterable[str] = PUBLIC_IP_URLS) -> str | None:
    """This computer's public internet IP address (what MongoDB Atlas sees), or None."""
    for url in urls:
        try:
            response = get(url, timeout=IP_TIMEOUT)
            text = str(response.text).strip()
            return str(ipaddress.ip_address(text))  # only accept a real IP address
        except Exception as exc:
            logger.info("Public IP lookup via %s failed: %s", url, short_error(exc))
    return None


def header(now: Any = None) -> str:
    return f"{ist_clock(now or utc_now())} IST | System | PAPER"


def failed_checks_message(results: Iterable[Any], ip_lookup: Callable[[], str | None] = public_ip,
                          now: Any = None) -> str | None:
    """Telegram text for failed setup checks, or None if nothing failed.

    Only check NAMES are listed (details could hold server names or error text).
    If MongoDB failed, add the Atlas hint and this computer's public IP."""
    results = list(results)
    failed = [r.name for r in results if r.status == "FAIL"]
    if not failed:
        return None
    lines = [header(now), "Daily start STOPPED: setup checks failed. The paper trader was NOT started.",
             "Failed checks: " + ", ".join(failed)]
    if MONGO_CHECK in failed:
        ip = ip_lookup()
        lines.append(ATLAS_ACTION)
        lines.append(f"Current public IP: {ip}" if ip else "Current public IP: could not be found")
        atlas = [r for r in results if r.name == ATLAS_CHECK and r.status != "PASS"]
        if atlas:  # why the automatic Atlas update did not fix it (already redacted)
            lines.append(f"Automatic Atlas update: {atlas[0].detail}")
    lines.append("Run scripts\\check_setup.py for details.")
    return "\n".join(lines)


def ip_added_message(ip: str, until: Any, host: str, now: Any = None) -> str:
    """Telegram text: this computer's public IP was added to Atlas automatically."""
    when = until.astimezone(IST).strftime("%d %b %Y %H:%M IST") if until else "in 7 days"
    return "\n".join([header(now), f"MongoDB Atlas: new public IP {ip} of '{host}' was added to "
                      "Network Access automatically.", f"Temporary entry: Atlas deletes it on {when}.",
                      "Nothing to do. (If you did not expect this, check Atlas -> Network Access.)"])


def send_now(settings: Any, text: str, api_factory: Callable[[str], Any] = TelegramApi) -> bool:
    """Send one message and wait for the answer (with retries). Never raises.

    Returns False when Telegram is not configured or the message failed."""
    if not alerts_configured(settings):
        return False
    try:
        token = settings.telegram_bot_token.get_secret_value().strip()
        notifier = TelegramNotifier(api_factory(token), str(settings.telegram_chat_id).strip())
        return notifier.deliver(text)
    except Exception as exc:
        logger.warning("Telegram alert failed: %s", short_error(exc))
        return False
