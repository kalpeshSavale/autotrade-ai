"""Bug fix #6: JWT / feed tokens and other secrets never reach a log file or the screen."""

import io
import logging
from unittest.mock import MagicMock

import logzero
import pytest

from autotrade.broker.session import login
from autotrade.engine.reporter import EventReporter
from autotrade.log_redaction import (ConsoleFormatter, RedactingFilter, install_log_redaction,
                                     redact_text, register_secrets, short_error)
from autotrade.setup_check import redact

JWT = ("eyJhbGciOiJIUzUxMiJ9.eyJ1c2VybmFtZSI6IkMxMjM0NTYiLCJyb2xlcyI6MH0."
       "Qm9ndXNTaWduYXR1cmVGb3JUZXN0aW5nT25seQ")


@pytest.mark.parametrize("text, secret", [
    (f"Headers: {{'Authorization': 'Bearer {JWT}', 'X-ClientLocalIP': '127.0.0.1'}}", JWT),
    (f"token={JWT}", JWT),
    ("Authorization: Bearer abc.def-ghi_123", "abc.def-ghi_123"),
    ("'x-privatekey': 'my-private-api-key'", "my-private-api-key"),
    ('{"jwtToken": "abcdef123456", "feedToken": "feed987654321"}', "feed987654321"),
    ("refreshToken=rt-55556666", "rt-55556666"),
    ("mongodb+srv://trader:S3cr3tPass@cluster0.example.net/db", "S3cr3tPass"),
    ("password: hunter2hunter2", "hunter2hunter2"),
])
def test_pattern_redaction(text, secret) -> None:
    cleaned = redact_text(text)
    assert secret not in cleaned
    assert "***" in cleaned


def test_normal_text_is_untouched() -> None:
    line = "10:35 — 50 candles, 1 signal | cross: 3, above VWAP: 20, RSI ok: 9 (Rs 1,234.50)"
    assert redact_text(line) == line


def test_registered_secrets_are_masked_anywhere() -> None:
    register_secrets("plain-feed-token-777", "Bearer jwt-without-dots-888")
    text = redact_text("ws connect feed plain-feed-token-777 and jwt-without-dots-888 ok")
    assert "plain-feed-token-777" not in text and "jwt-without-dots-888" not in text


def test_setup_check_redact_also_masks_tokens(settings) -> None:
    assert JWT not in redact(f"failed with Bearer {JWT}", settings, limit=500)


def test_log_filter_cleans_message_args_and_traceback() -> None:
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.addFilter(RedactingFilter())
    log = logging.getLogger("test.redaction.filter")
    log.addHandler(handler)
    log.propagate = False
    try:
        log.error("headers %s", {"Authorization": f"Bearer {JWT}"})
        try:
            raise RuntimeError(f"request failed, token {JWT}")
        except RuntimeError:
            log.exception("boom")
    finally:
        log.removeHandler(handler)
    output = stream.getvalue()
    assert JWT not in output
    assert "RuntimeError" in output and "boom" in output


def test_sdk_logzero_logger_is_redacted(tmp_path) -> None:
    """The SmartAPI SDK writes to its own file through logzero (logs/<date>/app.log)."""
    install_log_redaction()
    log_file = tmp_path / "app.log"
    logzero.logfile(str(log_file), loglevel=logging.ERROR)  # what the SDK does
    try:
        logzero.logger.error(f"Error occurred while making a POST request. Headers: "
                             f"{{'Authorization': 'Bearer {JWT}'}}")
    finally:
        logzero.logfile(None)
    content = log_file.read_text(encoding="utf-8")
    assert "Headers" in content and JWT not in content


def test_console_formatter_prints_one_line_without_traceback() -> None:
    log = logging.getLogger("test.console")
    try:
        raise ValueError("deep problem")
    except ValueError as exc:
        record = log.makeRecord("x", logging.ERROR, __file__, 1, "Paper trader crashed", None,
                                (type(exc), exc, exc.__traceback__))
    line = ConsoleFormatter("%(levelname)s %(message)s").format(record)
    assert line == "ERROR Paper trader crashed (details in the log file)"
    # The file formatter still gets the full traceback.
    assert "Traceback" in logging.Formatter().format(record)


def test_reporter_lines_are_redacted() -> None:
    lines: list[str] = []
    EventReporter(None, print_fn=lines.append).warning(f"fetch failed: Bearer {JWT}")
    assert JWT not in lines[0]


def test_short_error_is_one_line_and_redacted() -> None:
    text = short_error(RuntimeError(f"first line {JWT}\nsecond line"))
    assert text == "RuntimeError: first line ***"


def test_login_registers_session_tokens(settings) -> None:
    gateway = MagicMock()
    gateway.login.return_value = {"status": True, "data": {
        "jwtToken": "Bearer session-jwt-token-abc", "feedToken": "session-feed-token-xyz",
        "refreshToken": "session-refresh-token-123"}}
    gateway.get_feed_token.return_value = "session-feed-token-xyz"
    login(settings, gateway_factory=lambda key: gateway, totp_factory=lambda s: "123456")
    text = redact_text("ws session-jwt-token-abc / session-feed-token-xyz / session-refresh-token-123")
    assert "session" not in text
