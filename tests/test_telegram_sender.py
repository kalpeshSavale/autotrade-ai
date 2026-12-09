"""Telegram sender: background queue, retries, timeouts, token redaction, optional setup."""

import logging
import threading
import time

import pytest
import requests

from autotrade.alerts.telegram import (DisabledNotifier, TelegramApi, TelegramError, TelegramNotifier,
                                       alerts_configured, create_notifier)
from autotrade.config import Settings
from autotrade.log_redaction import redact_text
from tests.conftest import FAKE_SECRETS

TOKEN = "123456789:AAHfakeFAKEfakeFAKEfakeFAKEfake_tok-en"
CHAT = "987654321"


class FakeResponse:
    def __init__(self, status: int, body: dict) -> None:
        self.status_code = status
        self._body = body

    def json(self) -> dict:
        return self._body


class FakeHttp:
    """Stands in for requests.Session. `script` is a list of responses or exceptions."""

    def __init__(self, script=None, delay: float = 0.0) -> None:
        self.script = list(script or [])
        self.delay = delay
        self.calls: list[tuple[str, dict, float]] = []

    def post(self, url: str, json: dict, timeout: float):
        self.calls.append((url, json, timeout))
        if self.delay:
            time.sleep(self.delay)
        item = self.script.pop(0) if self.script else FakeResponse(200, {"ok": True, "result": {}})
        if isinstance(item, Exception):
            raise item
        return item


def notifier(http: FakeHttp, **kwargs) -> TelegramNotifier:
    kwargs.setdefault("retry_waits", (0.0, 0.0))
    return TelegramNotifier(TelegramApi(TOKEN, http=http), CHAT, **kwargs)


def wait_for(condition, seconds: float = 3.0) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if condition():
            return True
        time.sleep(0.01)
    return condition()


def test_message_is_sent_to_the_chat_with_a_short_timeout() -> None:
    http = FakeHttp()
    n = notifier(http)
    assert n.send("hello") is True
    assert wait_for(lambda: n.sent == 1)
    url, body, timeout = http.calls[0]
    assert url.endswith("/sendMessage") and "api.telegram.org/bot" in url
    assert body["chat_id"] == CHAT and body["text"] == "hello"
    assert timeout <= 5
    n.close()


def test_send_never_waits_for_telegram() -> None:
    http = FakeHttp(delay=1.0)  # Telegram answers very slowly
    n = notifier(http)
    started = time.perf_counter()
    for i in range(5):
        n.send(f"message {i}")
    assert time.perf_counter() - started < 0.2
    n.close(timeout=0.1)


def test_temporary_errors_are_retried() -> None:
    http = FakeHttp([requests.ConnectionError("no internet"), FakeResponse(502, {"ok": False})])
    n = notifier(http)
    assert n.deliver("x") is True
    assert len(http.calls) == 3 and n.sent == 1


def test_gives_up_after_three_attempts_without_raising(caplog) -> None:
    http = FakeHttp([requests.Timeout("slow")] * 3)
    n = notifier(http)
    with caplog.at_level(logging.WARNING):
        assert n.deliver("x") is False
    assert len(http.calls) == 3 and n.failed == 1
    assert "trading is not affected" in caplog.text


def test_wrong_chat_id_is_not_retried() -> None:
    http = FakeHttp([FakeResponse(400, {"ok": False, "description": "Bad Request: chat not found"})])
    n = notifier(http)
    assert n.deliver("x") is False
    assert len(http.calls) == 1


def test_telegram_flood_limit_waits_as_asked() -> None:
    waits: list[float] = []
    http = FakeHttp([FakeResponse(429, {"ok": False, "description": "Too Many Requests",
                                        "parameters": {"retry_after": 7}})])
    n = notifier(http, sleep=waits.append)
    assert n.deliver("x") is True
    assert waits == [7.0]


def test_bot_token_never_appears_in_errors_or_logs(caplog) -> None:
    # requests puts the full URL (which contains the token) in its error text.
    http = FakeHttp([requests.ConnectionError(f"Max retries exceeded with url: /bot{TOKEN}/sendMessage")] * 3)
    n = notifier(http)
    with caplog.at_level(logging.INFO):
        n.deliver("x")
    assert TOKEN not in caplog.text
    with pytest.raises(TelegramError) as info:
        TelegramApi(TOKEN, http=FakeHttp([requests.ConnectionError(f"url /bot{TOKEN}/getMe")])).call("getMe")
    assert TOKEN not in str(info.value) and info.value.__cause__ is None


def test_token_pattern_is_redacted_even_if_never_registered() -> None:
    other = "5550001234:BBHanotherFAKEtokenFAKEtokenFAKE12"
    assert other not in redact_text(f"https://api.telegram.org/bot{other}/sendMessage")


def test_full_queue_drops_messages_instead_of_blocking() -> None:
    gate = threading.Event()

    class Blocked(FakeHttp):
        def post(self, url, json, timeout):
            gate.wait(2)
            return super().post(url, json, timeout)

    n = notifier(Blocked(), queue_size=2)
    results = [n.send(f"m{i}") for i in range(10)]
    assert results.count(False) >= 7 and n.dropped >= 7
    gate.set()
    n.close(timeout=2)


def test_close_delivers_what_is_queued() -> None:
    http = FakeHttp()
    n = notifier(http)
    for i in range(3):
        n.send(f"m{i}")
    n.close(timeout=3)
    assert [c[1]["text"] for c in http.calls] == ["m0", "m1", "m2"]


def test_alerts_are_off_without_token_or_chat_id(caplog) -> None:
    for extra in ({}, {"telegram_bot_token": TOKEN}, {"telegram_chat_id": CHAT},
                  {"telegram_bot_token": "", "telegram_chat_id": ""}):
        settings = Settings(_env_file=None, **FAKE_SECRETS, **extra)
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            n = create_notifier(settings)
        assert isinstance(n, DisabledNotifier) and n.send("x") is False
        assert len([r for r in caplog.records if "Telegram alerts are OFF" in r.getMessage()]) == 1


def test_alerts_on_when_both_are_set() -> None:
    settings = Settings(_env_file=None, **FAKE_SECRETS, telegram_bot_token=TOKEN, telegram_chat_id=CHAT)
    assert alerts_configured(settings)
    made: list[str] = []

    def factory(token: str) -> TelegramApi:
        made.append(token)
        return TelegramApi(token, http=FakeHttp())

    n = create_notifier(settings, api_factory=factory)
    assert isinstance(n, TelegramNotifier) and made == [TOKEN] and n.chat_id == CHAT
    assert "**" in repr(settings.telegram_bot_token)  # SecretStr: hidden when printed
