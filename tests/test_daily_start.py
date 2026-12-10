"""Daily auto-start: alert texts, public IP lookup, check_setup --alert, send_alert.py,
and safety checks on the PowerShell scripts. Nothing touches the network or the real .env."""

import importlib.util
import re
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from autotrade.alerts import daily_start as ds
from autotrade.alerts.telegram import TelegramError
from autotrade.config import Settings
from autotrade.setup_check import CheckResult
from tests.conftest import FAKE_SECRETS

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
NOW = datetime(2026, 12, 9, 3, 25, tzinfo=ds.utc_now().tzinfo)  # 08:55 IST
TOKEN = "123456:FAKE-telegram-token"


def load_script(name: str):
    spec = importlib.util.spec_from_file_location(f"script_{name}", SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def results(*statuses: tuple[str, str]) -> list[CheckResult]:
    return [CheckResult(name=n, status=s, detail="mongodb://user:fake-db-password@host") for n, s in statuses]


def telegram_settings(**extra) -> Settings:
    return Settings(_env_file=None, telegram_bot_token=TOKEN, telegram_chat_id="42", **FAKE_SECRETS, **extra)


# ------------------------------------------------------------ public_ip

def test_public_ip_returns_first_valid_address() -> None:
    calls = []

    def get(url, timeout):
        calls.append(url)
        if url == "a":
            raise OSError("no internet")
        return SimpleNamespace(text=" 203.0.113.7\n")

    assert ds.public_ip(get=get, urls=("a", "b")) == "203.0.113.7"
    assert calls == ["a", "b"]


def test_public_ip_rejects_non_ip_text_and_returns_none() -> None:
    get = lambda url, timeout: SimpleNamespace(text="<html>error</html>")  # noqa: E731
    assert ds.public_ip(get=get, urls=("a", "b")) is None


# ------------------------------------------------------------ alert text

def test_no_message_when_nothing_failed() -> None:
    assert ds.failed_checks_message(results(("x", "PASS"), ("y", "SKIP"))) is None


def test_message_lists_failed_names_only_without_details() -> None:
    text = ds.failed_checks_message(results(("SmartAPI login", "FAIL"), (".env keys", "PASS")),
                                    ip_lookup=lambda: pytest.fail("no IP lookup unless MongoDB failed"),
                                    now=NOW)
    assert text.startswith("08:55 IST | System | PAPER")
    assert "Failed checks: SmartAPI login" in text
    assert ".env keys" not in text
    assert "fake-db-password" not in text and "mongodb://" not in text
    assert "Atlas" not in text


def test_mongo_failure_adds_atlas_hint_and_public_ip() -> None:
    text = ds.failed_checks_message(results((ds.MONGO_CHECK, "FAIL"), ("SmartAPI login", "FAIL")),
                                    ip_lookup=lambda: "203.0.113.7", now=NOW)
    assert "Failed checks: MongoDB ping + indexes, SmartAPI login" in text
    assert "Add current IP in Atlas → Network Access" in text
    assert "Current public IP: 203.0.113.7" in text


def test_mongo_failure_when_ip_unknown() -> None:
    text = ds.failed_checks_message(results((ds.MONGO_CHECK, "FAIL")), ip_lookup=lambda: None)
    assert "could not be found" in text


def test_mongo_skip_is_not_a_failure() -> None:
    assert ds.failed_checks_message(results((ds.MONGO_CHECK, "SKIP"))) is None


# ------------------------------------------------------------ send_now

def test_send_now_is_off_without_telegram_settings(settings) -> None:
    assert ds.send_now(settings, "hi", api_factory=lambda t: pytest.fail("must not create API")) is False


def test_send_now_delivers_once() -> None:
    api = MagicMock()
    assert ds.send_now(telegram_settings(), "hello", api_factory=lambda token: api) is True
    api.call.assert_called_once()
    assert api.call.call_args.kwargs["text"] == "hello"
    assert api.call.call_args.kwargs["chat_id"] == "42"


def test_send_now_never_raises() -> None:
    api = MagicMock()
    api.call.side_effect = TelegramError("Telegram refused the request: Unauthorized", permanent=True)
    assert ds.send_now(telegram_settings(), "hello", api_factory=lambda token: api) is False
    assert ds.send_now(telegram_settings(), "x", api_factory=MagicMock(side_effect=RuntimeError)) is False


# ------------------------------------------------------------ check_setup.py --alert

def test_check_setup_alert_sends_failed_names() -> None:
    script = load_script("check_setup")
    sent = []
    status = script.send_failure_alert(results((ds.MONGO_CHECK, "FAIL")),
                                       settings_loader=telegram_settings,
                                       ip_lookup=lambda: "198.51.100.1",
                                       sender=lambda s, text: sent.append(text) or True)
    assert status == "Telegram alert sent."
    assert len(sent) == 1 and "198.51.100.1" in sent[0] and TOKEN not in sent[0]


def test_check_setup_alert_survives_broken_settings() -> None:
    script = load_script("check_setup")

    def broken():
        raise ValueError("EXECUTION_MODE must be paper")

    status = script.send_failure_alert(results(("Settings load", "FAIL")), settings_loader=broken,
                                       sender=lambda s, t: pytest.fail("nothing to send with"))
    assert "NOT sent" in status


def test_check_setup_main_alerts_only_with_flag(monkeypatch, capsys) -> None:
    script = load_script("check_setup")
    monkeypatch.setattr(script, "run_checks", lambda **kw: results(("SmartAPI login", "FAIL")))
    calls = []
    monkeypatch.setattr(script, "send_failure_alert", lambda r, **kw: calls.append(r) or "Telegram alert sent.")
    assert script.main([]) == 1
    assert calls == []
    assert script.main(["--alert"]) == 1
    assert len(calls) == 1
    assert "Telegram alert sent." in capsys.readouterr().out


def test_check_setup_main_passes_without_alert(monkeypatch, capsys) -> None:
    script = load_script("check_setup")
    monkeypatch.setattr(script, "run_checks", lambda **kw: results(("x", "PASS")))
    monkeypatch.setattr(script, "send_failure_alert", lambda r, **kw: pytest.fail("no alert when all pass"))
    assert script.main(["--alert"]) == 0
    assert "ALL CHECKS PASSED" in capsys.readouterr().out


# ------------------------------------------------------------ send_alert.py

def test_send_alert_script(monkeypatch, capsys) -> None:
    script = load_script("send_alert")
    monkeypatch.setattr(script, "get_settings", telegram_settings)
    sent = []
    assert script.main(["Paper", "trader", "restarted"], sender=lambda s, t: sent.append(t) or True) == 0
    assert sent[0].endswith("\nPaper trader restarted") and "IST | System | PAPER" in sent[0]
    assert script.main(["x"], sender=lambda s, t: False) == 1
    assert script.main([], sender=lambda s, t: pytest.fail("no text")) == 2
    assert TOKEN not in capsys.readouterr().out


# ------------------------------------------------------------ PowerShell scripts

PS_SCRIPTS = ["start_trading_day.ps1", "register_daily_task.ps1", "unregister_daily_task.ps1"]


@pytest.mark.parametrize("name", PS_SCRIPTS)
def test_powershell_scripts_hold_no_credentials_and_never_read_env(name) -> None:
    raw = (SCRIPTS / name).read_bytes()
    assert raw.isascii(), "keep .ps1 files ASCII so Windows PowerShell 5.1 reads them correctly"
    code = "\n".join(line for line in raw.decode().splitlines() if not line.lstrip().startswith("#"))
    assert not re.search(r"\.env\b", code), "the PowerShell scripts must never open .env"
    for word in ("-Password", "Get-Credential", "ConvertTo-SecureString", "TELEGRAM_", "ANGEL_", "MONGODB_"):
        assert word not in code
    for secret in list(FAKE_SECRETS.values()) + [TOKEN]:
        assert secret not in code


def test_start_script_settings() -> None:
    code = (SCRIPTS / "start_trading_day.ps1").read_text()
    assert ".venv\\Scripts\\python.exe" in code
    assert "'scripts\\check_setup.py' '--alert'" in code
    assert "'scripts\\run_paper_trader.py'" in code
    assert "$MaxRestartsPerDay = 5" in code and "$RestartWaitSeconds = 60" in code
    assert "-Hours 15 -Minutes 30" in code and "India Standard Time" in code
    assert "'Saturday'" in code and "'Sunday'" in code


def test_register_script_settings() -> None:
    code = (SCRIPTS / "register_daily_task.ps1").read_text()
    assert "'AutoTrade AI Paper'" in code
    assert "Monday, Tuesday, Wednesday, Thursday, Friday -At '08:55'" in code
    assert "-LogonType Interactive" in code  # only when logged on, no stored password
    assert "-StartWhenAvailable" in code  # run as soon as possible after a missed start
    assert "start_trading_day.ps1" in code
