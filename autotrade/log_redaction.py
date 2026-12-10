"""Remove secrets (passwords, API keys, JWT / feed tokens) from ALL log output.

Why: after the first live session, the SmartAPI SDK's own log file
(logs/<date>/app.log) contained the full "Authorization: Bearer <JWT>" header
of a failed request. Anyone with that token can act on the account until it
expires.

How it works:
* `redact_text(text)` replaces
    - every value we know is secret (from .env, plus the session's JWT/feed/
      refresh tokens registered right after login), and
    - anything that LOOKS like a secret: JWTs ("eyJ..."), "Bearer ...",
      passwords inside a MongoDB URI, and values of keys such as
      Authorization, jwtToken, feedToken, refreshToken, password, totp.
* `install_log_redaction()` puts a filter on every log handler (our log file,
  the console) and on the SDK's own logger (logzero), so even messages
  written by other libraries are cleaned before they reach a file or screen.
* `ConsoleFormatter` shows one line per problem on screen; the full
  traceback (also redacted) goes only to the log file.
"""

from __future__ import annotations

import logging
import re
import threading
from typing import Any, Iterable
from urllib.parse import unquote, urlsplit

MASK = "***"
MIN_SECRET_LENGTH = 4  # shorter values would mask normal words

PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # JSON Web Tokens: three base64url parts, the first starting with "eyJ".
    (re.compile(r"eyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]*"), MASK),
    # Telegram bot tokens: "123456789:AAH..." (also inside api.telegram.org/bot<token>/ URLs).
    (re.compile(r"(?<![0-9])\d{6,12}:[A-Za-z0-9_-]{30,}"), MASK),
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+"), r"\1" + MASK),
    # mongodb://user:password@host  ->  mongodb://user:***@host
    (re.compile(r"(mongodb(?:\+srv)?://[^:/@\s]+:)[^@\s]+(@)"), r"\1" + MASK + r"\2"),
    # 'Authorization': '...', "jwtToken": "...", x-privatekey=..., password: ...
    (re.compile(
        r"(?i)(['\"]?\b(?:authorization|jwt_?token|feed_?token|refresh_?token|access_?token|"
        r"x-privatekey|api_?key|password|passwd|pin|totp(?:_secret)?|secret)['\"]?\s*[:=]\s*)"
        r"(['\"]?)([^'\",}\s]+)"),
     r"\1\2" + MASK),
]


class SecretRedactor:
    def __init__(self) -> None:
        self._secrets: set[str] = set()
        self._lock = threading.Lock()

    def add(self, *values: Any) -> None:
        """Remember secret values (SecretStr or plain). Short/empty values are ignored."""
        with self._lock:
            for value in values:
                raw = value.get_secret_value() if hasattr(value, "get_secret_value") else value
                if raw is None:
                    continue
                raw = str(raw).strip()
                if len(raw) >= MIN_SECRET_LENGTH:
                    self._secrets.add(raw)
                    if raw.lower().startswith("bearer "):
                        self._secrets.add(raw[7:].strip())

    def redact(self, text: str) -> str:
        if not text:
            return text
        with self._lock:
            secrets = sorted(self._secrets, key=len, reverse=True)  # longest first
        for secret in secrets:
            if secret in text:
                text = text.replace(secret, MASK)
        for pattern, replacement in PATTERNS:
            text = pattern.sub(replacement, text)
        return text


REDACTOR = SecretRedactor()


def register_secrets(*values: Any) -> None:
    """Add values that must never appear in logs (e.g. the session JWT after login)."""
    REDACTOR.add(*values)


def uri_password(uri: Any) -> list[str]:
    """The password inside a connection string (as written and URL-decoded), so it is
    masked even when it appears on its own, without the rest of the URI."""
    raw = uri.get_secret_value() if hasattr(uri, "get_secret_value") else uri
    if not raw:
        return []
    try:
        password = urlsplit(str(raw).strip()).password
    except ValueError:
        return []
    return [p for p in {password, unquote(password or "")} if p]


def register_settings_secrets(settings: Any) -> None:
    """Every secret-looking field of Settings (SecretStr), the Angel client code,
    the Telegram chat id and the password inside the MongoDB URI."""
    if settings is None:
        return
    values = [getattr(settings, name, None) for name in type(settings).model_fields]
    REDACTOR.add(*(v for v in values if hasattr(v, "get_secret_value")))
    REDACTOR.add(getattr(settings, "angel_client_code", None), getattr(settings, "telegram_chat_id", None))
    REDACTOR.add(*uri_password(getattr(settings, "mongodb_uri", None)))


def redact_text(text: str) -> str:
    return REDACTOR.redact(str(text))


class RedactingFilter(logging.Filter):
    """Cleans a log record's message and traceback in place before it is written."""

    def filter(self, record: logging.LogRecord) -> bool:
        if getattr(record, "_autotrade_redacted", False):
            return True
        try:
            record.msg = redact_text(record.getMessage())
            record.args = None
            if record.exc_info and not record.exc_text:
                record.exc_text = logging.Formatter().formatException(record.exc_info)
            if record.exc_text:
                record.exc_text = redact_text(record.exc_text)
            if record.stack_info:
                record.stack_info = redact_text(record.stack_info)
        except Exception:  # a broken message must never stop the program
            record.msg, record.args = "<log message could not be redacted>", None
        record._autotrade_redacted = True
        return True


class ConsoleFormatter(logging.Formatter):
    """One line on screen; the traceback only goes to the log file."""

    def format(self, record: logging.LogRecord) -> str:
        copy = logging.makeLogRecord(record.__dict__)
        had_traceback = bool(copy.exc_info or copy.exc_text)
        copy.exc_info, copy.exc_text, copy.stack_info = None, None, None
        line = super().format(copy)
        line = line.splitlines()[0] if line else line
        return f"{line} (details in the log file)" if had_traceback else line


_FILTER = RedactingFilter()


def _add_filter(target: logging.Logger | logging.Handler) -> None:
    if not any(isinstance(f, RedactingFilter) for f in target.filters):
        target.addFilter(_FILTER)


def install_log_redaction(settings: Any = None, extra_loggers: Iterable[logging.Logger] = ()) -> None:
    """Call once at start-up, AFTER adding log handlers. Safe to call again."""
    register_settings_secrets(settings)
    root = logging.getLogger()
    for handler in root.handlers:
        _add_filter(handler)
    loggers = list(extra_loggers)
    try:  # the SmartAPI SDK logs through logzero to its own file (logs/<date>/app.log)
        import logzero

        loggers.append(logzero.logger)
    except ImportError:  # pragma: no cover
        pass
    for logger in loggers:
        # A logger-level filter also covers handlers the SDK adds later.
        _add_filter(logger)
        for handler in logger.handlers:
            _add_filter(handler)
    _install_thread_hook()


def _install_thread_hook() -> None:
    """Errors in background threads (pymongo, websocket) go through logging
    (redacted, short on screen) instead of a raw traceback on stderr."""
    if getattr(threading.excepthook, "_autotrade", False):
        return

    def hook(args: threading.ExceptHookArgs) -> None:
        if args.exc_type is SystemExit:
            return
        name = args.thread.name if args.thread else "unknown"
        logging.getLogger("autotrade.thread").error(
            "Background thread %s stopped: %s", name, args.exc_value,
            exc_info=(args.exc_type, args.exc_value, args.exc_traceback))  # type: ignore[arg-type]

    hook._autotrade = True  # type: ignore[attr-defined]
    threading.excepthook = hook


def short_error(exc: BaseException, limit: int = 200) -> str:
    """'ErrorType: message', redacted and shortened, for console lines."""
    text = redact_text(f"{type(exc).__name__}: {exc}")
    text = text.splitlines()[0] if text else text
    return text if len(text) <= limit else text[: limit - 3] + "..."


__all__ = [
    "ConsoleFormatter", "RedactingFilter", "SecretRedactor", "install_log_redaction",
    "redact_text", "register_secrets", "register_settings_secrets", "short_error",
]
