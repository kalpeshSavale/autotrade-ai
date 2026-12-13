"""Send alert messages to your phone through a Telegram bot.

Settings (in .env):
    TELEGRAM_BOT_TOKEN  the token @BotFather gave you (a SECRET)
    TELEGRAM_CHAT_ID    your chat id (scripts\\telegram_setup.py prints it)
If either is missing, alerts are simply OFF: one warning is logged and the
trader runs exactly as before.

Why this can never slow down or crash trading:
* `send()` only puts the text in a queue and returns at once (it never waits
  for the internet). If the queue is full, the message is dropped.
* A background thread does the sending, with a short timeout (5 s) and a few
  retries. Every error is caught and logged; nothing is raised to the caller.
* The bot token is part of Telegram's web address, so it is registered as a
  secret: it is masked in every log line, error text and message.
"""

from __future__ import annotations

import logging
import queue
import threading
import time
from typing import Any, Callable, Protocol

import requests

from autotrade.log_redaction import redact_text, register_secrets, short_error

logger = logging.getLogger(__name__)

API_BASE = "https://api.telegram.org"
MAX_MESSAGE_LENGTH = 4000  # Telegram's limit is 4096 characters
REQUEST_TIMEOUT = 5.0  # seconds per attempt
RETRY_WAITS = (1.0, 3.0)  # waits between the 3 attempts
MAX_RETRY_AFTER = 30.0  # never wait longer than this when Telegram says "slow down"
QUEUE_SIZE = 200
WARN_EVERY = 300.0  # seconds between "Telegram is not reachable" log warnings


class TelegramError(RuntimeError):
    """A Telegram request failed. The message never contains the bot token."""

    def __init__(self, message: str, retry_after: float | None = None, permanent: bool = False) -> None:
        super().__init__(redact_text(message))
        self.retry_after = retry_after
        self.permanent = permanent  # e.g. wrong token or chat id: retrying won't help


class TelegramApi:
    """Tiny wrapper around the Telegram Bot API (HTTPS POST + JSON)."""

    def __init__(self, token: str, http: Any = None, timeout: float = REQUEST_TIMEOUT) -> None:
        register_secrets(token)  # mask it in every log line from now on
        self._token = token
        self._http = http or requests.Session()
        self.timeout = timeout

    def call(self, method: str, **params: Any) -> Any:
        """Call a Bot API method and return its "result". Raises TelegramError."""
        url = f"{API_BASE}/bot{self._token}/{method}"
        try:
            response = self._http.post(url, json=params, timeout=self.timeout)
        except Exception as exc:  # timeouts, no internet, DNS ... (the URL holds the token)
            raise TelegramError(f"could not reach Telegram ({short_error(exc)})") from None
        try:
            body = response.json()
        except Exception:
            body = {}
        if response.status_code == 200 and body.get("ok"):
            return body.get("result")
        description = body.get("description") or f"HTTP {response.status_code}"
        retry_after = (body.get("parameters") or {}).get("retry_after")
        permanent = response.status_code in (400, 401, 403, 404)
        raise TelegramError(f"Telegram refused the request: {description}",
                            retry_after=float(retry_after) if retry_after else None,
                            permanent=permanent)


class Notifier(Protocol):
    enabled: bool

    def send(self, text: str) -> bool: ...
    def close(self, timeout: float = 10.0) -> None: ...


class DisabledNotifier:
    """Used when Telegram is not configured: every message is quietly ignored."""

    enabled = False

    def send(self, text: str) -> bool:
        return False

    def close(self, timeout: float = 10.0) -> None:
        return None


class TelegramNotifier:
    """Queues messages and sends them from a background thread."""

    enabled = True

    def __init__(
        self,
        api: TelegramApi,
        chat_id: str,
        queue_size: int = QUEUE_SIZE,
        retry_waits: tuple[float, ...] = RETRY_WAITS,
        sleep: Callable[[float], Any] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.api = api
        self.chat_id = str(chat_id)
        self.retry_waits = retry_waits
        self._queue: queue.Queue[str] = queue.Queue(maxsize=queue_size)
        self._stop = threading.Event()
        self._sleep = sleep or self._stop.wait  # waits end early when stopping
        self._clock = clock
        self._thread: threading.Thread | None = None
        self._last_warning: float | None = None
        self.sent = 0
        self.failed = 0
        self.dropped = 0

    # ------------------------------------------------------------ trading side

    def send(self, text: str) -> bool:
        """Queue a message. Returns at once; never raises."""
        try:
            text = redact_text(str(text))
            if len(text) > MAX_MESSAGE_LENGTH:
                text = text[: MAX_MESSAGE_LENGTH - 3] + "..."
            self._queue.put_nowait(text)
            self.start()
            return True
        except queue.Full:
            self.dropped += 1
            self._warn(f"Telegram queue full; alert dropped ({self.dropped} dropped so far)")
        except Exception as exc:  # pragma: no cover - defensive
            self._warn(f"Telegram alert could not be queued: {short_error(exc)}")
        return False

    def start(self) -> "TelegramNotifier":
        if self._thread is None and not self._stop.is_set():
            self._thread = threading.Thread(target=self._loop, name="telegram-alerts", daemon=True)
            self._thread.start()
        return self

    def close(self, timeout: float = 10.0) -> None:
        """At shutdown: give queued messages up to `timeout` seconds, then stop."""
        if self._thread is not None:
            deadline = time.monotonic() + timeout
            while not self._queue.empty() and time.monotonic() < deadline and self._thread.is_alive():
                time.sleep(0.05)
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=max(1.0, REQUEST_TIMEOUT))

    # ------------------------------------------------------------ background side

    def _loop(self) -> None:
        while not self._stop.is_set() or not self._queue.empty():
            try:
                text = self._queue.get(timeout=0.2)
            except queue.Empty:
                if self._stop.is_set():
                    return
                continue
            try:
                self.deliver(text)
            except Exception as exc:  # the thread must never die
                self.failed += 1
                self._warn(f"Telegram alert failed: {short_error(exc)}")

    def deliver(self, text: str) -> bool:
        """Send one message now, with retries. Returns True if Telegram accepted it."""
        attempts = len(self.retry_waits) + 1
        for attempt in range(attempts):
            try:
                self.api.call("sendMessage", chat_id=self.chat_id, text=text,
                              disable_web_page_preview=True)
                self.sent += 1
                # Logged so the log shows WHICH alerts really went out (11 Dec 2026: it
                # could not be proven afterwards that "MongoDB unavailable" was delivered).
                lines = text.splitlines()
                logger.info("Telegram alert delivered: %s", " | ".join(lines[:2])[:160])
                return True
            except TelegramError as exc:
                if exc.permanent or attempt == attempts - 1 or self._stop.is_set():
                    self.failed += 1
                    self._warn(f"Telegram alert not delivered: {exc}")
                    return False
                wait = self.retry_waits[attempt]
                if exc.retry_after:
                    wait = min(exc.retry_after, MAX_RETRY_AFTER)
                self._sleep(wait)
        return False  # pragma: no cover

    def _warn(self, text: str) -> None:
        """Log at most one warning every few minutes (details always at INFO)."""
        now = self._clock()
        if self._last_warning is None or now - self._last_warning >= WARN_EVERY:
            self._last_warning = now
            logger.warning("%s (trading is not affected)", text)
        else:
            logger.info("%s", text)


def alerts_configured(settings: Any) -> bool:
    """True if Telegram is set up AND not switched off (ALERTS_ENABLED / control panel)."""
    if not getattr(settings, "alerts_enabled", True):
        return False
    token = getattr(settings, "telegram_bot_token", None)
    token = token.get_secret_value().strip() if token is not None else ""
    chat = str(getattr(settings, "telegram_chat_id", None) or "").strip()
    return bool(token and chat)


def create_notifier(settings: Any, api_factory: Callable[[str], TelegramApi] = TelegramApi) -> Notifier:
    """A working notifier, or a DisabledNotifier (with one warning) if not configured."""
    if not getattr(settings, "alerts_enabled", True):
        logger.warning("Telegram alerts are switched OFF (alerts_enabled = false in the settings).")
        return DisabledNotifier()
    if not alerts_configured(settings):
        logger.warning("Telegram alerts are OFF: set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in .env "
                       "(run scripts\\telegram_setup.py). Trading is not affected.")
        return DisabledNotifier()
    token = settings.telegram_bot_token.get_secret_value().strip()
    return TelegramNotifier(api_factory(token), str(settings.telegram_chat_id).strip())
